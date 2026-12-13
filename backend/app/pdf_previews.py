"""Постраничный JPEG-кэш. Одна очередь на редакцию, общий пул для всех книг."""
from __future__ import annotations

import concurrent.futures
import logging
import subprocess
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)
_WORKERS = 4
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="pdf-preview")
_LOCK = threading.Lock()
_TIMEOUT = 90


@dataclass
class _Batch:
    pages: OrderedDict[int, dict]
    remaining: int


_QUEUES: OrderedDict[Path, _Batch] = OrderedDict()


def render(folder: Path, n: int, size: dict) -> None:
    """Рисуем отдельный PDF в том же CropBox и повороте, что и pdf.js."""
    dest = folder / f"{n}.jpg"
    if dest.exists():
        return
    try:
        # -scale-to задаёт длинную сторону. Ограничиваем высоту у длинных свитков.
        side = min(4096, round(1600 * max(1, size["height"] / size["width"])))
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            prefix = Path(tmp) / "preview"
            proc = subprocess.run(
                ["pdftoppm", "-singlefile", "-cropbox", "-scale-to", str(side),
                 "-jpeg", "-jpegopt", "quality=85", str(folder / f"{n}.pdf"), str(prefix)],
                capture_output=True, timeout=_TIMEOUT,
            )
            if proc.returncode:
                raise RuntimeError(f"pdftoppm ({proc.returncode}): {proc.stderr.decode(errors='replace')[-1000:]}")
            jpeg = prefix.with_suffix(".jpg")
            with jpeg.open("rb") as stream:
                stream.seek(-2, 2)
                if stream.read() != b"\xff\xd9":
                    raise ValueError("pdftoppm вернул неполный JPEG")
            jpeg.replace(dest)
    except Exception:
        log.warning("Не удалось создать превью PDF %s, страница %s", folder, n, exc_info=True)
        (folder / f"{n}.error").touch()


def _drain() -> None:
    while True:
        with _LOCK:
            # Новая книга получает слот после ближайшей страницы, даже если
            # предыдущая содержит сотни страниц. Далее чередуем книги.
            folder = next((p for p, batch in _QUEUES.items() if batch.pages), None)
            if folder is None:
                return
            _QUEUES.move_to_end(folder)
            batch = _QUEUES[folder]
            n, size = batch.pages.popitem(last=False)
        try:
            render(folder, n, size)
        except Exception:
            # Даже если не удалось записать статус на диск, продолжаем очередь.
            log.warning("Ошибка записи статуса превью %s, страница %s", folder, n, exc_info=True)
        with _LOCK:
            batch.remaining -= 1
            if not batch.remaining:
                del _QUEUES[folder]
                try:
                    (folder / "previews.done").touch()
                except OSError:
                    log.warning("Ошибка завершения очереди превью %s", folder, exc_info=True)


def schedule(folder: Path, pages: list[dict], ratio: float = 0) -> None:
    with _LOCK:
        if folder in _QUEUES or (folder / "previews.done").exists():
            return
        queue = OrderedDict(enumerate(pages, 1))
        if 0 < ratio <= 1:
            saved = min(len(pages), int(ratio * len(pages)) + 1)
            for index in (saved + 1, saved - 1, saved, 2, 1):
                if index in queue:
                    queue.move_to_end(index, last=False)
        _QUEUES[folder] = _Batch(queue, len(pages))
        _QUEUES.move_to_end(folder, last=False)
        for _ in range(min(_WORKERS, len(queue))):
            _POOL.submit(_drain)


def status(folder: Path, n: int) -> str:
    if (folder / f"{n}.jpg").is_file():
        return "ready"
    if (folder / f"{n}.error").exists() or (folder / "previews.done").exists():
        return "error"
    # Явный переход приоритетнее позиции, сохранённой на момент старта.
    with _LOCK:
        batch = _QUEUES.get(folder)
        if batch and n in batch.pages:
            _QUEUES.move_to_end(folder, last=False)
            for index in (n - 1, n + 1, n):
                if index in batch.pages:
                    batch.pages.move_to_end(index, last=False)
    return "pending"
