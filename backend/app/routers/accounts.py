"""Роутер аккаунтов и мониторинга обновлений."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from ...accounts import at_login, check_job, monitor, store
from ..auth import request_user, require_owner
from ..db.session import get_session

router = APIRouter(prefix="/api", tags=["accounts"])
# Аккаунты сайтов (логины/пароли/куки) и общая проверка всех подписок — только
# владельцу (serg/tasks#3615). Свои подписки (список, добавить, проверить книгу)
# есть у каждого пользователя.
_OWNER = [Depends(require_owner)]


class AccountIn(BaseModel):
    site: str       # ficbook | fanfics | ao3 | ffn
    username: str
    password: str


class MonitorIn(BaseModel):
    url: str


# ---- аккаунты ----
@router.get("/accounts", dependencies=_OWNER)
def accounts(session: Session = Depends(get_session)) -> list[dict]:
    return store.list_accounts(session)


@router.post("/accounts", dependencies=_OWNER)
def add_account(body: AccountIn, session: Session = Depends(get_session)) -> dict:
    if not body.site or not body.username:
        raise HTTPException(400, "нужны site и username")
    acc = store.upsert_account(session, body.site.strip(), body.username.strip(), body.password)
    return {"id": acc.id, "site": acc.site, "username": acc.username}


@router.delete("/accounts/{account_id}", dependencies=_OWNER)
def del_account(account_id: int, session: Session = Depends(get_session)) -> dict:
    return {"deleted": store.delete_account(session, account_id)}


# ---- мониторинг ----
@router.get("/monitored")
def monitored(
    session: Session = Depends(get_session)
) -> list[dict]:
    user = request_user()
    return monitor.list_monitored(session, owner=user)


@router.post("/monitored")
def add_monitored(
    body: MonitorIn, session: Session = Depends(get_session)
) -> dict:
    user = request_user()
    if not body.url.strip():
        raise HTTPException(400, "нужен url")
    # Явное ручное добавление снимает книгу с чёрного списка.
    from ..blacklist import unblock as _bl_unblock
    _bl_unblock(session, source_url=body.url.strip(), owner=user)
    m = monitor.add_monitor(session, body.url.strip(), owner=user)
    if m is None:
        raise HTTPException(409, "книга в чёрном списке")
    return {"id": m.id, "source_url": m.source_url}


@router.post("/monitored/check", dependencies=_OWNER)
def check_now(session: Session = Depends(get_session)) -> dict:
    """Запустить проверку обновлений в фоне и сразу вернуть управление.

    Раньше проверка шла синхронно и при 38 фиклах вылезала за nginx-таймаут (60s)
    → 504. Теперь стартуем фоновый поток и отдаём {status}; результат фронт
    забирает поллингом GET /api/monitored/check/status."""
    # Ручной запуск = пользователь просит попробовать снова: снимаем backoff
    # с подписок, выведенных из авторетрая после серии неудач.
    monitor.reset_fail_counters(session)
    return check_job.start("manual")


@router.get("/monitored/check/status", dependencies=_OWNER)
def check_status() -> dict:
    """Статус фоновой проверки: idle | running | done | error (+ result/error)."""
    return check_job.state()


@router.post("/monitored/check/{work_id}")
def check_one_now(
    work_id: int, force: bool = True, session: Session = Depends(get_session),
) -> dict:
    """Проверить обновления для одной книги и немедленно вернуть результат.

    Это ручная кнопка, поэтому по умолчанию force: человек нажал «проверить» —
    значит, перекачать со всех зеркал, а не верить счётчикам (monitor.check_one)."""
    # Чья книга, проверяет check_one (по пользователю запроса): чужая и
    # несуществующая — 404 (serg/tasks#3615).
    res = monitor.check_one(session, work_id, force=force)
    if isinstance(res, dict) and res.get("error") == "not_found":
        raise HTTPException(404, "work not found")
    return res


# ---- интерактивный вход author.today (2FA email-код) ----
class AtLoginStart(BaseModel):
    username: str
    password: str


class AtLoginCode(BaseModel):
    code: str


@router.post("/accounts/at-login/start", dependencies=_OWNER)
def at_login_start(body: AtLoginStart, session: Session = Depends(get_session)) -> dict:
    res = at_login.start(body.username, body.password)
    if res.get("status") == "logged_in":
        store.upsert_account(session, "authortoday", res["_user"], res["_pw"])
        store.set_cookies(session, "authortoday", res["_cookies"])
    return {k: v for k, v in res.items() if not k.startswith("_")}


@router.post("/accounts/at-login/code", dependencies=_OWNER)
def at_login_code(body: AtLoginCode, session: Session = Depends(get_session)) -> dict:
    return at_login.submit_code(session, body.code)
