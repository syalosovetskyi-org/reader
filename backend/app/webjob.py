"""Фоновые задачи импорта веб-статей (поиск частей серии и сборка книги).

Зачем фон: 23 статьи с картинками качаются минутами, а nginx рвёт запрос по
proxy_read_timeout (60s) — как было с проверкой обновлений (см. accounts/check_job).
HTTP-эндпоинт сразу отдаёт {status:"started"}, фронт поллит /api/ingest/web/status.

In-memory состояние корректно ТОЛЬКО при uvicorn --workers 1 (так и запущен
reader.service). Одновременно выполняется одна задача: и поиск частей, и сборка
ходят на один и тот же сайт, параллелить их незачем.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

from sqlmodel import Session

from ..downloaders import webarticle
from ..downloaders.base import DownloaderError
from .auth import as_user
from .db.session import engine
from .services import register_download

_lock = threading.Lock()


def _new_state() -> dict:
    return {
        "status": "idle",       # idle | running | done | error
        "kind": None,           # discover | build | auto
        "started_at": None,
        "finished_at": None,
        "progress": {"current": 0, "total": 0, "url": "", "stage": ""},
        "result": None,
        "error": None,
    }


# Слот и состояние — у каждого пользователя свои (serg/tasks#3615): папа не видит
# статуса/результата сборки Сержа и не упирается в его идущую задачу. Внутри
# одного пользователя по-прежнему одна задача за раз.
_states: dict[str, dict] = {}


def _state_of(owner: str) -> dict:
    with _lock:
        return _states.setdefault(owner, _new_state())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def state(owner: str) -> dict:
    st = _state_of(owner)
    snap = dict(st)
    snap["progress"] = dict(st["progress"])
    return snap


def _begin(kind: str, owner: str) -> dict | None:
    """Занять слот пользователя. Вернёт состояние-отказ, если его задача уже идёт."""
    st = _state_of(owner)
    with _lock:
        if st["status"] == "running":
            return {"status": "running", "kind": st["kind"],
                    "started_at": st["started_at"]}
        st.update(status="running", kind=kind, started_at=_now(),
                  finished_at=None, result=None, error=None)
        st["progress"].update(current=0, total=0, url="", stage="")
    return None


def _finish(st: dict, result: dict | None = None, error: str | None = None) -> None:
    st.update(
        status="error" if error else "done",
        finished_at=_now(),
        result=result,
        error=error,
    )


def start_discover(url: str, owner: str) -> dict:
    """Найти остальные части серии по одной ссылке (в фоне)."""
    busy = _begin("discover", owner)
    if busy:
        return busy
    st = _state_of(owner)

    def _run() -> None:
        # Поток без контекста запроса: всё — от имени пользователя, начавшего задачу.
        with as_user(owner):
            _run_inner()

    def _run_inner() -> None:
        try:
            st["progress"].update(total=1, current=0, url=url)
            res = webarticle.discover_parts(url)
            st["progress"].update(current=1, total=1)
            _finish(st, result=res)
        except DownloaderError as e:
            _finish(st, error=str(e)[:300])
        except Exception as e:  # noqa: BLE001 — фон, поток не роняем
            _finish(st, error=f"{type(e).__name__}: {e}"[:300])

    threading.Thread(target=_run, daemon=True, name="web-discover").start()
    return {"status": "started", "kind": "discover"}


def start_build(urls: list[str], title: str = "", author: str = "", *, owner: str) -> dict:
    """Собрать книгу из списка ссылок и зарегистрировать её в библиотеке."""
    busy = _begin("build", owner)
    if busy:
        return busy
    st = _state_of(owner)

    def _run() -> None:
        # Поток без контекста запроса: всё — от имени пользователя, начавшего задачу.
        with as_user(owner):
            _run_inner()

    def _run_inner() -> None:
        def _progress(current: int, total: int, url: str) -> None:
            st["progress"].update(current=current, total=total, url=url)

        try:
            result = webarticle.build_book(urls, title=title, author=author,
                                           progress_cb=_progress)
            with Session(engine) as session:
                work = register_download(result, session)
                extra = result.extra or {}
                _finish(st, result={
                    "work_id": work.id,
                    "title": work.title,
                    "author": work.author,
                    "chapters": work.chapters_count,
                    "images": extra.get("images", 0),
                    "images_skipped": extra.get("images_skipped", 0),
                    "parts": len(extra.get("web_parts") or []),
                    "warnings": (extra.get("warnings") or [])[:10],
                })
        except DownloaderError as e:
            _finish(st, error=str(e)[:300])
        except Exception as e:  # noqa: BLE001
            _finish(st, error=f"{type(e).__name__}: {e}"[:300])

    threading.Thread(target=_run, daemon=True, name="web-build").start()
    return {"status": "started", "kind": "build", "total": len(urls)}


def start_auto(url: str, title: str = "", author: str = "", *, owner: str) -> dict:
    """Одна ссылка → готовая книга: сами находим части серии и собираем.

    Это режим «кинул ссылку и забыл» (Алиса, мобильный шэр): клиенту не нужно
    оркестрировать discover+build двумя вызовами и держать список ссылок.
    """
    busy = _begin("auto", owner)
    if busy:
        return busy
    st = _state_of(owner)

    def _run() -> None:
        # Поток без контекста запроса: всё — от имени пользователя, начавшего задачу.
        with as_user(owner):
            _run_inner()

    def _run_inner() -> None:
        try:
            st["progress"].update(stage="discover", url=url, current=0, total=0)
            found = webarticle.discover_parts(url)
            urls = [p["url"] for p in found.get("parts") or []] or [url]

            def _progress(current: int, total: int, u: str) -> None:
                st["progress"].update(current=current, total=total, url=u,
                                          stage="download")

            result = webarticle.build_book(
                urls, title=title or found.get("series", ""), author=author,
                progress_cb=_progress,
            )
            with Session(engine) as session:
                work = register_download(result, session)
            extra = result.extra or {}
            _finish(st, result={
                "work_id": work.id,
                "title": work.title,
                "author": work.author,
                "chapters": work.chapters_count,
                "images": extra.get("images", 0),
                "images_skipped": extra.get("images_skipped", 0),
                "parts": len(extra.get("web_parts") or []),
                "found": len(urls),
                "series_note": found.get("note", ""),
                "source": found.get("source", ""),
                "warnings": (extra.get("warnings") or [])[:10],
            })
        except DownloaderError as e:
            _finish(st, error=str(e)[:300])
        except Exception as e:  # noqa: BLE001
            _finish(st, error=f"{type(e).__name__}: {e}"[:300])

    threading.Thread(target=_run, daemon=True, name="web-auto").start()
    return {"status": "started", "kind": "auto"}
