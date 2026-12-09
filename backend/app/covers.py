"""Извлечение обложки из EPUB (OPF) и FB2 (<coverpage>/<binary>). Кладёт в COVERS_DIR."""

from __future__ import annotations

import logging
import base64
import hashlib
import posixpath
import re
import zipfile
from pathlib import Path

from .config import COVERS_DIR

log = logging.getLogger("reader.covers")

# ---------------- чёрный список дженерик-«обложек» ----------------
# Некоторые источники на страницу фика БЕЗ своей обложки отдают одну и ту же
# заглушку-баннер сайта (og:image). Такую картинку НЕ считаем обложкой — иначе
# все безобложечные фики выглядят одинаково («Мир фанфикшена…») и не получают
# ИИ-генерацию. Матчим по md5 точного файла (заглушки байт-в-байт идентичны).
# Пополняемо: добавляй md5 новой заглушки, если всплывёт другой источник.
_GENERIC_COVER_MD5 = {
    "fe79f62359104fd5d03da79e4b8c9774",  # ficbook.net дженерик-баннер, 69618 б
    "9173cbd4f0e3c7757e27fa5ec5a982dd",  # Calibre «нет обложки», 19501 б (282×400)
}

# Порог формы кадра: og:image соцсетей — альбомный баннер (~1200×630, ratio 1.90),
# а обложка книги обычно портретная. Но «обычно» — не «всегда»: у техкниг и
# разборов обложка бывает альбомной, и порог 1.15 резал их вместе с баннерами.
#
# Замер по живой библиотеке (1454 книги, serg/tasks#997): среди забракованных
# только по форме кадра две группы с чистым разрывом между ними —
#   баннеры  122×41 (2.98), 160×83 (1.93), 1200×630 (1.90), 1404×517 (2.72);
#   обложки  1305×921 (1.42), 1650×1115 (1.48), 1200×750 (1.60), 737×500 (1.47).
# Порог стоит в этом разрыве. Двигать его — только по живым данным: он общий для
# ЗАПИСИ обложки (services._is_placeholder_cover) и её ПОКАЗА
# (reader._usable_cover), и расхождение этих двух суждений уже оставляло книгу
# без картинки без единой ошибки (serg/tasks#984).
_BANNER_MIN_ASPECT = 1.75


def is_generic_cover(data: bytes | None, *, check_aspect: bool = False) -> bool:
    """True, если байты — не настоящая обложка книги, а заглушка-баннер источника.

    Два сигнала:
    • точный md5 известной заглушки (байт-в-байт идентичны у одного источника);
    • ``check_aspect`` — форма кадра: дженерик og:image соцсетей альбомный
      (~1200×630), а обложка книги всегда портретная. Явно альбомную картинку
      из веб-источника обложкой не считаем. Для встроенных в EPUB не включаем
      (там кадр гарантированно обложечный, лишний риск ложняка не нужен).
    """
    if not data:
        return False
    if hashlib.md5(data, usedforsecurity=False).hexdigest() in _GENERIC_COVER_MD5:
        return True
    if check_aspect:
        size = _img_size(data)
        if size:
            w, h = size
            if w > h * _BANNER_MIN_ASPECT:  # заметно шире, чем выше → баннер
                return True
    return False


def _img_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) для JPEG/PNG/GIF/WebP без внешних зависимостей. None, если
    формат не распознан или заголовок битый."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":  # IHDR сразу за сигнатурой
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return (w, h) if w and h else None
        if data[:3] == b"GIF":
            w = int.from_bytes(data[6:8], "little")
            h = int.from_bytes(data[8:10], "little")
            return (w, h) if w and h else None
        if data[:2] == b"\xff\xd8":  # JPEG — идём по сегментам до SOF-маркера
            i, n = 2, len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h = int.from_bytes(data[i + 5 : i + 7], "big")
                    w = int.from_bytes(data[i + 7 : i + 9], "big")
                    return (w, h) if w and h else None
                seg = int.from_bytes(data[i + 2 : i + 4], "big")
                if seg <= 0:
                    break
                i += 2 + seg
            return None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            fmt = data[12:16]
            if fmt == b"VP8 ":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return (w, h) if w and h else None
            if fmt == b"VP8L":
                b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                w = ((b1 & 0x3F) << 8 | b0) + 1
                h = ((b3 & 0x0F) << 10 | b2 << 2 | (b1 & 0xC0) >> 6) + 1
                return (w, h)
            if fmt == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return (w, h)
    except Exception:  # noqa: BLE001 — размер не критичен, просто не фильтруем
        return None
    return None


def extract_cover(file_path: str | Path, fmt: str, sha1: str) -> Path | None:
    """Вытащить обложку и сохранить как COVERS_DIR/<sha1>.<ext>. None, если нет."""
    try:
        data = _epub_cover(file_path) if fmt == "epub" else _fb2_cover(file_path)
    except Exception:  # noqa: BLE001 — обложка не критична
        data = None
    if not data or is_generic_cover(data):
        return None
    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    out = _out_path(sha1, _img_ext(data))
    out.write_bytes(data)
    return out


def cover_key(work) -> str:
    """Имя файла обложки конкретной книги: `<sha1>-w<work_id>` (serg/tasks#3615).

    Раньше обложка лежала в общем `<sha1>.<ext>`: у двух людей с одной и той же
    книгой (один sha1) скачанная или сгенерированная обложка одного затирала
    обложку другого. Старые файлы `<sha1>.<ext>` не трогаем — на них по-прежнему
    ссылаются книги владельца."""
    base = work.sha1 or (f"cal{work.calibre_id}" if getattr(work, "calibre_id", None) else "")
    if work.id:
        return f"{base}-w{work.id}" if base else f"w{work.id}"
    if base:
        return base
    import uuid

    return uuid.uuid4().hex


def _out_path(key: str, ext: str) -> Path:
    """Куда писать обложку с именем `key`: сам `<key><ext>`, если этот файл не
    обложка книги ДРУГОГО пользователя; иначе — `<key>-u<хеш пользователя><ext>`.

    Страховка для путей, где id книги ещё нет (новая книга) или имя по
    содержимому файла (`extract_cover`): чужой файл не перезаписывается никогда."""
    out = COVERS_DIR / f"{key}{ext}"
    if not out.exists():
        return out
    from .auth import acting_owner

    me = acting_owner()
    try:
        from sqlmodel import Session, select

        from .db import session as _dbs
        from .db.models import Work

        with Session(_dbs.engine) as s:
            owners = set(
                s.exec(select(Work.owner).where(Work.cover_path == str(out))).all()
            )
    except Exception as e:  # noqa: BLE001 — не знаем, чей файл: пишем в свой
        log.warning("обложка %s: не удалось проверить владельцев (%s) — пишу отдельным файлом", out.name, e)
        owners = {None}
    if owners - {me}:
        import hashlib

        tag = hashlib.sha1(me.encode(), usedforsecurity=False).hexdigest()[:8]
        return COVERS_DIR / f"{key}-u{tag}{ext}"
    return out


_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def fetch_cover_bytes(source_url: str) -> bytes | None:
    """Скачать байты обложки со страницы-источника по og:image. None при неудаче."""
    if not source_url:
        return None
    try:
        html = _fetch(source_url, _UA)
        if not html:
            return None
        m = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html
        ) or re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            html,
        )
        if not m:
            return None
        img_url = m.group(1)
        # ficbook отдаёт в og:image АЛЬБОМНЫЙ соц-кроп обложки (`/fanfic-covers/m_…`,
        # 600×400 → отсекся бы как баннер). Настоящая обложка фика — портретная
        # display-версия `/d_…` (400×600). Подменяем префикс, чтобы взять её.
        # Дженерик-заглушку (`/assets/design/…socials.png`) это не трогает — она
        # не в /fanfic-covers/ и отсекается по форме кадра как раньше.
        if "/fanfic-covers/" in img_url:
            img_url = re.sub(r"/m_", "/d_", img_url, count=1)
        data = _fetch(img_url, _UA, binary=True, base=source_url)
        return data if data and len(data) > 200 else None
    except Exception as e:  # noqa: BLE001 — обложка не обязательна, но причина видна
        logging.getLogger("reader.covers").warning(
            "обложка со страницы %s не получена: %s: %s", source_url, type(e).__name__, e
        )
        return None


def save_cover_bytes(data: bytes, sha1: str) -> Path | None:
    """Сохранить обложку как `<sha1><ext>`; `sha1` — ключ имени (для известной
    книги — cover_key(work)). Чужую обложку не перезаписывает (_out_path)."""
    if not data or is_generic_cover(data):
        return None
    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    out = _out_path(sha1, _img_ext(data))
    if out.exists() and out.stat().st_size == len(data):
        return out  # обложка не изменилась — не перезаписываем
    out.write_bytes(data)
    return out


def _mirror_urls(title: str, author: str, source_url: str) -> list[str]:
    """URL-страниц книги на разных сайтах-зеркалах. У одной книги обложка бывает
    только на одном из них (нет на ficbook — есть на author.today, и наоборот).
    Порядок: исходный источник, затем поиск по названию/автору на других сайтах."""
    seen: set[str] = set()
    out: list[str] = []

    def add(u: str | None) -> None:
        u = (u or "").strip()
        if u and u not in seen:
            seen.add(u)
            out.append(u)

    add(source_url)
    if title:
        try:
            from ..downloaders import authortoday
            from . import book_identity as _bi

            at_url = authortoday.search_work(title, author or "")
            if at_url:
                at_meta = authortoday.fetch_meta(at_url)
                if at_meta and _bi.same_book(
                    {"title": title, "author": author}, at_meta
                ):
                    add(at_url)  # верифицировано — не тёзка
        except Exception:  # noqa: BLE001 — зеркало не нашлось, не критично
            pass
        try:
            from ..downloaders import searchfloor

            bid = searchfloor.search_book(title, author or "")
            if bid:
                add(f"https://searchfloor.org/b/{bid}")
        except Exception:  # noqa: BLE001
            pass
    return out


def fetch_source_cover(
    source_url: str, sha1: str, title: str = "", author: str = ""
) -> Path | None:
    """Скачать настоящую обложку с сайта-источника или его зеркал и сохранить
    файлом (для cover_path). Перебирает исходный URL и найденные зеркала книги на
    других сайтах; берёт первую НЕ дженерик-баннер картинку (см. is_generic_cover
    с check_aspect). title/author нужны, чтобы искать книгу на зеркалах."""
    for url in _mirror_urls(title, author, source_url):
        data = fetch_cover_bytes(url)
        if data and not is_generic_cover(data, check_aspect=True):
            p = save_cover_bytes(data, sha1)
            if p:
                return p
    return None


def generate_cover(
    meta: dict, sha1: str, salt: str = "", provider: str | None = None,
    key: str | None = None,
) -> Path | None:
    """Сгенерировать обложку ИИ (ComfyUI/Pollinations/OpenAI) и сохранить файлом.

    ``meta`` — поля книги (title/author/genres/description/fandom). ``provider``
    перекрывает глобальный дефолт (батч зовёт с provider='comfy'). None, если
    генерация выключена или провайдер не отдал картинку."""
    from . import imagegen

    data = imagegen.generate({**meta, "sha1": sha1}, salt=salt, provider=provider)
    if not data or len(data) < 500:
        return None
    # Файл — по ключу книги (cover_key), сид генерации — по sha1, как раньше.
    return save_cover_bytes(data, key or sha1)


def _fetch(url: str, ua: str, binary: bool = False, base: str = ""):
    from urllib.parse import urljoin, urlparse

    if base and not url.startswith("http"):
        url = urljoin(base, url)
    import httpx

    from ..downloaders.redirect_guard import (
        check_redirect_target,
        host_matches,
        redirect_hooks,
        requests_redirect_hook,
    )

    # Адрес обложки берётся из HTML источника — проверяем его так же, как цель
    # редиректа (схема, порт, глобальные IP), а не только последующие хопы.
    url = str(check_redirect_target(httpx.URL(base or url), url))
    host = (urlparse(url).hostname or "").lower()
    if host_matches(host, "ficbook.net"):
        import cloudscraper
        from contextlib import closing

        # closing() обязателен — иначе keep-alive сокеты копятся в CLOSE-WAIT
        # до упора в RLIMIT_NOFILE (см. тот же фикс в accounts/feeds.py).
        with closing(cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows"}
        )) as c:
            # cloudscraper (requests) сам ходит по редиректам — каждый хоп проверяем
            # тем же правилом, что и у httpx-клиентов (serg/tasks#2330).
            c.hooks["response"].append(requests_redirect_hook)
            r = c.get(url, timeout=40)
            return r.content if binary else r.text
    with httpx.Client(
        timeout=40, follow_redirects=True, event_hooks=redirect_hooks(), headers={"User-Agent": ua}
    ) as c:
        r = c.get(url)
        return r.content if binary else r.text


def _img_ext(b: bytes) -> str:
    if b[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if b[:4] == b"GIF8":
        return ".gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def _read_opf(z: zipfile.ZipFile) -> tuple[str, str] | None:
    """(текст OPF, путь до OPF) по META-INF/container.xml. None, если не найден."""
    try:
        container = z.read("META-INF/container.xml").decode("utf-8", "ignore")
    except KeyError:
        return None
    m = re.search(r'full-path="([^"]+)"', container)
    if not m:
        return None
    opf_path = m.group(1)
    return z.read(opf_path).decode("utf-8", "ignore"), opf_path


def _epub_cover(path) -> bytes | None:
    with zipfile.ZipFile(path) as z:
        opf_info = _read_opf(z)
        if not opf_info:
            return None
        opf, opf_path = opf_info
        opf_dir = posixpath.dirname(opf_path)

        href = None
        m = re.search(
            r'<meta[^>]+name=["\']cover["\'][^>]+content=["\']([^"\']+)', opf
        ) or re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']cover["\']', opf
        )
        if m:
            cid = re.escape(m.group(1))
            mm = re.search(
                r'<item[^>]+id=["\']%s["\'][^>]+href=["\']([^"\']+)' % cid, opf
            ) or re.search(
                r'<item[^>]+href=["\']([^"\']+)["\'][^>]+id=["\']%s["\']' % cid, opf
            )
            if mm:
                href = mm.group(1)
        if not href:
            mm = re.search(
                r'<item[^>]+properties=["\'][^"\']*cover-image[^"\']*["\'][^>]+href=["\']([^"\']+)',
                opf,
            )
            if mm:
                href = mm.group(1)
        if not href:
            for mm in re.finditer(
                r'<item[^>]+href=["\']([^"\']+\.(?:jpe?g|png|webp))["\']', opf
            ):
                if "cover" in mm.group(1).lower():
                    href = mm.group(1)
                    break
        if not href:
            return None
        full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
        try:
            return z.read(full)
        except KeyError:
            return None


def _fb2_cover(path) -> bytes | None:
    text = Path(path).read_bytes().decode("utf-8", "ignore")
    m = re.search(r"<coverpage>(.*?)</coverpage>", text, re.S | re.I)
    if not m:
        return None
    mm = re.search(r'href="#?([^"]+)"', m.group(1))
    if not mm:
        return None
    bid = re.escape(mm.group(1))
    mb = re.search(r'<binary[^>]+id="%s"[^>]*>(.*?)</binary>' % bid, text, re.S)
    if not mb:
        return None
    try:
        return base64.b64decode(re.sub(r"\s+", "", mb.group(1)))
    except Exception:  # noqa: BLE001
        return None


def _epub_description(path) -> str:
    """Извлечь DC:description из EPUB OPF."""
    import html as _html

    try:
        with zipfile.ZipFile(path) as z:
            opf_info = _read_opf(z)
            if not opf_info:
                return ""
            opf, _ = opf_info
            desc_m = re.search(
                r"<dc:description[^>]*>(.*?)</dc:description>", opf, re.S | re.I
            )
            if not desc_m:
                return ""
            return _html.unescape(re.sub(r"<[^>]+>", " ", desc_m.group(1))).strip()
    except Exception:  # noqa: BLE001
        return ""


_COVER_URL_RE = re.compile(
    r"[Оо]бложк[аиаи]"
    r"\s*[-–—:]\s*(https?://[^\s<>\"')]+)",
    re.IGNORECASE,
)


def cover_from_description(description: str, sha1: str) -> "Path | None":
    """Ищет в описании книги URL обложки ('Обложка - https://...') и качает его."""
    if not description:
        return None
    m = _COVER_URL_RE.search(description)
    if not m:
        return None
    url = m.group(1).rstrip(".,;)")
    # Попытка 1: прямое скачивание (если URL ведёт на изображение напрямую)
    try:
        data = _fetch(url, _UA, binary=True)
        if data and len(data) > 500:
            magic = data[:4]
            if (
                magic[:2] == b"\xff\xd8"
                or magic == b"\x89PNG"
                or magic[:3] == b"GIF"
                or magic == b"RIFF"
            ):
                return save_cover_bytes(data, sha1)
    except Exception:  # noqa: BLE001
        pass
    # Попытка 2: og:image со страницы (работает для Google Photos, Vk, etc.)
    data = fetch_cover_bytes(url)
    if data and len(data) > 500:
        return save_cover_bytes(data, sha1)
    return None


def extract_pdf_cover(pdf_path: str | Path, sha1: str) -> Path | None:
    """Обложка PDF-книги — первая страница, отрендеренная через pdftoppm (poppler).
    Нужно для книг из Calibre, у которых обложка не сохранена как файл (OPDS её не
    отдаёт), но по факту это первая страница PDF (типично для Packt/O'Reilly)."""
    import subprocess
    import tempfile

    try:
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "cover")
            subprocess.run(
                [
                    "pdftoppm",
                    "-jpeg",
                    "-f",
                    "1",
                    "-l",
                    "1",
                    "-r",
                    "110",
                    "-singlefile",
                    str(pdf_path),
                    out,
                ],
                check=True,
                timeout=90,
                capture_output=True,
            )
            jpg = Path(out + ".jpg")
            if jpg.exists():
                return save_cover_bytes(jpg.read_bytes(), sha1)
    except Exception:  # noqa: BLE001 — обложка не критична
        return None
    return None
