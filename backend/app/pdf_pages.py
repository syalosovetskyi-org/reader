"""Подготовка страниц PDF в фоне. Каталог целиком публикуется одним rename."""
from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import pdf_previews

log = logging.getLogger(__name__)
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-pages")
_LOCK = threading.Lock()
_RUNNING: set[Path] = set()
_RETRY: dict[Path, float] = {}


def directory(sha1: str) -> Path:
    from .config import DATA_DIR

    return DATA_DIR / "pdf-pages" / f"v1-{sha1}"


def _qpdf(path: Path, *args: str) -> bytes:
    result = subprocess.run(["/usr/bin/qpdf", str(path), *args], capture_output=True, timeout=300)
    if result.returncode:
        detail = result.stderr.decode(errors="replace")[-2000:]
        # Код 3 означает предупреждения при успешном завершении операции.
        if result.returncode != 3:
            raise RuntimeError(f"qpdf {args[0]} ({result.returncode}): {detail}")
        log.warning("qpdf %s %s: %s", args[0], path, detail)
    return result.stdout


def _metadata(path: Path, sha1: str) -> dict:
    data = json.loads(_qpdf(path, "--json", "--json-key=pages", "--json-key=outlines",
                           "--json-key=qpdf", "--json-stream-data=none"))
    objects = data["qpdf"][1]
    indices = {page["object"]: i for i, page in enumerate(data["pages"])}

    def resolve(value):
        if isinstance(value, str) and value.endswith(" R"):
            return objects["obj:" + value]["value"]
        return value

    def rect(value):
        x1, y1, x2, y2 = map(resolve, resolve(value))
        return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)

    def page_info(page):
        # MediaBox, CropBox и Rotate могут наследоваться независимо.
        attrs = {}
        node = page
        seen = set()
        while node:
            if id(node) in seen:
                raise ValueError("Цикл в дереве страниц")
            seen.add(id(node))
            for key in ("/MediaBox", "/CropBox", "/Rotate"):
                if key in node:
                    attrs.setdefault(key, node[key])
            node = resolve(node.get("/Parent"))
        left, bottom, right, top = rect(attrs["/MediaBox"])
        width, height = right - left, top - bottom
        if "/CropBox" in attrs:
            x1, y1, x2, y2 = rect(attrs["/CropBox"])
            w, h = min(right, x2) - max(left, x1), min(top, y2) - max(bottom, y1)
            if w > 0 and h > 0:
                width, height = w, h
        if resolve(attrs.get("/Rotate", 0)) % 180 == 90:
            width, height = height, width
        unit = resolve(page.get("/UserUnit", 1))
        if not all(math.isfinite(x) and x > 0 for x in (width, height, unit)):
            raise ValueError("Некорректный размер страницы")
        info = {"width": width * unit, "height": height * unit}
        # После --split-pages ссылка на объект другой страницы становится null.
        # Сохраняем адрес по прямоугольнику ссылки в исходных координатах PDF.
        links = []
        for ref in resolve(page.get("/Annots")) or []:
            annot = resolve(ref)
            if not isinstance(annot, dict) or annot.get("/Subtype") != "/Link":
                continue
            action = resolve(annot.get("/A")) or {}
            dest = resolve(action.get("/D") if action.get("/S") == "/GoTo" else annot.get("/Dest"))
            if isinstance(dest, list) and dest and dest[0] in indices and annot.get("/Rect"):
                links.append({"rect": rect(annot["/Rect"]), "index": indices[dest[0]]})
        if links:
            info["links"] = links
        return info

    pages = [page_info(resolve(p["object"])) for p in data["pages"]]
    if not pages:
        raise ValueError("PDF без страниц")

    def outline(items):
        toc = []
        for item in items:
            kids = outline(item["kids"])
            pos = item.get("destpageposfrom1")
            if pos and 1 <= pos <= len(pages):
                toc.append({"label": item["title"], "index": pos - 1, "subitems": kids})
            else:
                toc.extend(kids)
        return toc

    return {"status": "ready", "sha1": sha1, "count": len(pages),
            "pages": pages, "toc": outline(data["outlines"])}


def build(path: Path, sha1: str, dest: Path) -> dict:
    before = path.stat()
    result = _metadata(path, sha1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp)
        _qpdf(path, "--split-pages", str(folder / "%d.pdf"))
        count = result["count"]
        digits = len(str(count))
        for n in range(1, count + 1):
            page = folder / f"{n:0{digits}d}.pdf"
            if not page.stat().st_size:
                raise ValueError(f"qpdf вернул пустую страницу {n}")
            page.rename(folder / f"{n}.pdf")
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns, before.st_size) != (after.st_ino, after.st_mtime_ns, after.st_size):
            raise ValueError("PDF изменился во время нарезки")
        (folder / "pages.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        folder.rename(dest)
    return result


def _prepare(path: Path, sha1: str, dest: Path, ratio: float):
    try:
        result = build(path, sha1, dest)
        pdf_previews.schedule(dest, result["pages"], ratio)
    except Exception:
        log.warning("Не удалось нарезать PDF %s sha1=%s", path, sha1, exc_info=True)
        with _LOCK:
            _RETRY[dest] = time.monotonic() + 300
    finally:
        with _LOCK:
            _RUNNING.discard(dest)


def ensure(path: Path, sha1: str, ratio: float = 0) -> dict:
    dest = directory(sha1)
    with _LOCK:
        if dest.exists():
            result = json.loads((dest / "pages.json").read_text(encoding="utf-8"))
            pdf_previews.schedule(dest, result["pages"], ratio)
            return result
        if time.monotonic() < _RETRY.get(dest, 0):
            return {"status": "error", "sha1": sha1}
        if dest not in _RUNNING:
            _RETRY.pop(dest, None)
            _RUNNING.add(dest)
            _POOL.submit(_prepare, path, sha1, dest, ratio)
    return {"status": "pending", "sha1": sha1}
