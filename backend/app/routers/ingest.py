"""Роутер скачивания: вставил ссылку -> скачали -> добавили в библиотеку и Calibre."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlmodel import Session

from ...downloaders import chain
from ...downloaders.base import DownloaderError
from ...downloaders.redirect_guard import UrlBlocked, check_url
from .. import ingest_service, ingestjob, webjob
from ..auth import request_user
from ..db.session import get_session

log = logging.getLogger("reader.ingest_router")

router = APIRouter(prefix="/api/ingest", tags=["ingest"])


class IngestIn(BaseModel):
    query: str
    # true — не ждать скачивания: ответ сразу (202, job_id), итог опросом
    # GET /api/ingest/jobs/{job_id}. Большая книга качается дольше nginx
    # proxy_read_timeout (300 с): «Червь», 311 глав, ~7 мин — пользователь видел
    # 504, хотя книга докачивалась (serg/tasks#887). false — прежний синхронный
    # контракт для внешних клиентов.
    background: bool = False


@router.post("", response_model=None)
def ingest(
    body: IngestIn, response: Response, session: Session = Depends(get_session),
):
    """Скачать произведение по ссылке и зарегистрировать в библиотеке.

    background=true — задание в очередь (таблица ingest_job), ответ сразу 202;
    очередь переживает рестарт сервиса (serg/tasks#892). Синхронный режим
    FastAPI выполнит в threadpool — прежний контракт для внешних клиентов.
    """
    user = request_user()
    q = (body.query or "").strip()
    if not q:
        raise HTTPException(400, "пустой запрос")
    if chain.is_url(q):
        try:
            check_url(q)
        except UrlBlocked as e:
            log.warning("POST /api/ingest: отклонён адрес %s: %s", q, e)
            raise HTTPException(400, f"запрещённый адрес: {e.reason}") from e
    if body.background:
        try:
            snap = ingestjob.enqueue(q)  # владелец — пользователь запроса (contextvar)
        except ingestjob.QueueFull as e:
            raise HTTPException(429, str(e)) from e
        response.status_code = 202
        return snap
    try:
        return ingest_service.do_ingest(q, session, owner=user)
    except DownloaderError as e:
        raise HTTPException(422, str(e)) from e


@router.get("/jobs")
def ingest_jobs(limit: int = 20) -> dict:
    """Панель «Скачивания»: активные задания и завершённые за сутки — свои."""
    user = request_user()
    return ingestjob.list_jobs(limit=limit, owner=user)


@router.get("/jobs/{job_id}")
def ingest_job(job_id: str) -> dict:
    """Статус фонового добавления: queued | running | done | error."""
    user = request_user()
    st = ingestjob.get(job_id, owner=user)
    if st is None:
        raise HTTPException(
            404, "задание не найдено — возможно, оно старше недели и уже удалено"
        )
    return st


# ---- сборка книги из веб-статей (несколько ссылок → одна книга) ----


class WebIn(BaseModel):
    urls: list[str]
    title: str = ""
    author: str = ""


class DiscoverIn(BaseModel):
    url: str
    title: str = ""
    author: str = ""


@router.post("/web")
def ingest_web(body: WebIn) -> dict:
    """Собрать одну книгу из нескольких статей: ссылка = глава, картинки внутрь.

    Работа идёт в фоне (десятки страниц с картинками не укладываются в
    nginx proxy_read_timeout) — статус забирать поллингом GET /api/ingest/web/status.
    """
    user = request_user()
    urls = [u.strip() for u in (body.urls or []) if (u or "").strip()]
    if not urls:
        raise HTTPException(400, "не передано ни одной ссылки")
    bad = [u for u in urls if not chain.is_url(u)]
    if bad:
        raise HTTPException(400, f"это не ссылки: {', '.join(bad[:3])}")
    for u in urls:
        try:
            check_url(u)
        except UrlBlocked as e:
            log.warning("POST /api/ingest/web: отклонён адрес %s: %s", u, e)
            raise HTTPException(400, f"запрещённый адрес: {e.reason}") from e
    return webjob.start_build(urls, title=body.title, author=body.author, owner=user)


@router.post("/web/auto")
def ingest_web_auto(body: DiscoverIn) -> dict:
    """Одна ссылка → книга: сами находим остальные части серии и собираем.

    Точка для «кинул ссылку и забыл» (скилл Алисы, шэр с телефона). Прогресс —
    там же, GET /api/ingest/web/status (stage: discover → download).
    """
    user = request_user()
    url = (body.url or "").strip()
    if not chain.is_url(url):
        raise HTTPException(400, "нужна http(s)-ссылка")
    try:
        check_url(url)
    except UrlBlocked as e:
        log.warning("POST /api/ingest/web/auto: отклонён адрес %s: %s", url, e)
        raise HTTPException(400, f"запрещённый адрес: {e.reason}") from e
    return webjob.start_auto(url, title=body.title, author=body.author, owner=user)


@router.post("/web/discover")
def ingest_web_discover(body: DiscoverIn) -> dict:
    """Найти остальные части серии по ссылке на одну из них (в фоне)."""
    user = request_user()
    url = (body.url or "").strip()
    if not chain.is_url(url):
        raise HTTPException(400, "нужна http(s)-ссылка")
    try:
        check_url(url)
    except UrlBlocked as e:
        log.warning("POST /api/ingest/web/discover: отклонён адрес %s: %s", url, e)
        raise HTTPException(400, f"запрещённый адрес: {e.reason}") from e
    return webjob.start_discover(url, owner=user)


@router.get("/web/status")
def ingest_web_status() -> dict:
    """Статус своей фоновой задачи: idle | running | done | error (+progress/result)."""
    user = request_user()
    return webjob.state(user)


def _host(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url).hostname or ""
