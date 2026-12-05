"""Дисковый пакет текста EPUB; параллельные открытия разделяют одну сборку."""
from __future__ import annotations

import gzip
import json
import logging
import threading
from pathlib import Path

from . import config, resume_text
from .storage import sha1_of_file

log = logging.getLogger(__name__)
_condition = threading.Condition()
_building: set[tuple[int, str]] = set()


def pack_path(work_id: int, revision: str) -> Path:
    return config.DATA_DIR / "text_packs" / f"{work_id}-{revision}.json.gz"


def ensure(work_id: int, revision: str, source: Path) -> Path:
    key = (work_id, revision)
    target = pack_path(*key)
    with _condition:
        while key in _building:
            _condition.wait()
        if target.exists():
            return target
        _building.add(key)
    temporary = target.with_suffix(".tmp")
    try:
        before = source.stat()
        if sha1_of_file(source) != revision:
            raise ValueError("редакция EPUB изменилась до сборки пакета")
        payload = {"sha1": revision, "sections": list(resume_text.spine_texts(str(source), revision))}
        after = source.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise ValueError("EPUB изменился во время сборки пакета")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False,
                                                      separators=(",", ":")).encode(), mtime=0))
        temporary.replace(target)
        for old in target.parent.glob(f"{work_id}-*.json.gz"):
            if old != target:
                old.unlink(missing_ok=True)
        return target
    finally:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            with _condition:
                _building.discard(key)
                _condition.notify_all()


def build_background(work_id: int, revision: str, source: Path) -> None:
    try:
        ensure(work_id, revision, source)
    except Exception:
        log.warning("text-pack work=%s sha1=%s: сборка не удалась", work_id, revision, exc_info=True)
