"""Кто вошёл в читалку и чьи это данные (serg/tasks#3615).

Идентичность ставит ТОЛЬКО nginx: заголовок `X-Reader-User` (email из vps-sso;
для мобильного reader-only токена — email владельца). Клиентский заголовок с тем
же именем nginx перетирает (`proxy_set_header`), а пустое значение не передаёт
вовсе — поэтому «нет заголовка» значит «nginx никого не пустил», и ответ 401, а
не библиотека владельца по умолчанию.

Две вещи здесь:

* `current_user` — зависимость FastAPI. Возвращает email (в нижнем регистре) и
  кладёт его в contextvar: глубокие слои (регистрация скачанной книги, креды
  аккаунтов, чёрный список) берут владельца оттуда через `acting_owner()`, не
  протаскивая параметр через десяток сигнатур. Зависимость async намеренно:
  contextvar, выставленный в sync-зависимости, остался бы в копии контекста
  потока и до обработчика не дошёл бы.
* `as_user(owner)` — то же для фоновых потоков (очередь скачиваний, монитор
  подписок, планировщик): они работают от имени владельца записи.

Чужая книга отвечает 404, а не 403: существование чужих id не раскрываем.
"""

from __future__ import annotations

import contextvars
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Depends, HTTPException, Request

from . import config

log = logging.getLogger("reader.auth")

HEADER = "x-reader-user"

_acting: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "reader_acting_user", default=None
)


def norm_email(raw: str | None) -> str:
    return (raw or "").strip().lower()


def owner_email() -> str:
    """Email владельца библиотеки (READER_OWNER_EMAIL), в нижнем регистре."""
    return norm_email(config.OWNER_EMAIL)


def is_owner(user: str | None) -> bool:
    owner = owner_email()
    return bool(owner) and norm_email(user) == owner


def calibre_allowed(user: str | None) -> bool:
    """Calibre — личная библиотека владельца: ему и списку READER_CALIBRE_USERS."""
    if is_owner(user):
        return True
    u = norm_email(user)
    if not u:
        return False
    allowed = {norm_email(x) for x in os.getenv(config.CALIBRE_USERS_ENV, "").split(",")}
    return u in allowed - {""}


def warn_dev_user_in_prod() -> bool:
    """READER_DEV_USER вне тестов — громко в журнал: с ним запрос без заголовка
    получает этого пользователя вместо 401. Возвращает True, если предупредил."""
    dev = norm_email(os.getenv(config.DEV_USER_ENV))
    if not dev or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    log.warning(
        "!!! READER_DEV_USER=%s задан: запросы БЕЗ X-Reader-User работают от его "
        "имени. В проде переменная должна быть пустой (serg/tasks#3615) !!!", dev,
    )
    return True


async def current_user(request: Request) -> str:
    """Email вошедшего: заголовок X-Reader-User, иначе READER_DEV_USER, иначе 401."""
    user = norm_email(request.headers.get(HEADER))
    if not user:
        # Только для разработки/тестов; в проде переменная пустая.
        user = norm_email(os.getenv(config.DEV_USER_ENV))
    if not user:
        raise HTTPException(401, "не указан пользователь (X-Reader-User)")
    _acting.set(user)
    return user


def request_user() -> str:
    """Пользователь текущего запроса — для обработчиков.

    Его кладёт `current_user`: эта зависимость висит на КАЖДОМ роутере API
    (main.py), так что к телу обработчика пользователь уже известен. Нет его
    (обработчик позвали напрямую, вне запроса) — READER_DEV_USER (тесты,
    разработка), иначе 401. Владельцем по умолчанию НЕ подменяется.
    """
    user = _acting.get() or norm_email(os.getenv(config.DEV_USER_ENV))
    if not user:
        raise HTTPException(401, "не указан пользователь (X-Reader-User)")
    return user


async def require_calibre(user: str = Depends(current_user)) -> str:
    """Каталог Calibre владельца — только владельцу и READER_CALIBRE_USERS."""
    if not calibre_allowed(user):
        raise HTTPException(403, "Calibre недоступен этому пользователю")
    return user


async def require_owner(user: str = Depends(current_user)) -> str:
    """Только владельцу: аккаунты сайтов, ReadEra, глобальные операции."""
    if not is_owner(user):
        raise HTTPException(403, "доступно только владельцу библиотеки")
    return user


@contextmanager
def as_user(owner: str | None) -> Iterator[str]:
    """Выполнить блок от имени `owner` (фоновые задания, планировщик)."""
    owner = norm_email(owner) or owner_email()
    token = _acting.set(owner)
    try:
        yield owner
    finally:
        _acting.reset(token)


def acting_owner() -> str:
    """Владелец для записи/выборки в глубоких слоях.

    Порядок: пользователь запроса или фонового задания (contextvar) →
    READER_DEV_USER (разработка/тесты) → владелец библиотеки. Последний вариант —
    это код, который вызвали вне запроса и без `as_user`: поведение прежнее
    (одна библиотека Сержа), но с предупреждением в журнале, чтобы такой путь
    был виден и его обернули явно.
    """
    user = _acting.get()
    if user:
        return user
    dev = norm_email(os.getenv(config.DEV_USER_ENV))
    if dev:
        return dev
    owner = owner_email()
    if not owner:
        raise RuntimeError(
            "владелец не определён: нет пользователя запроса/задания и не задан "
            "READER_OWNER_EMAIL"
        )
    log.warning(
        "действие без пользователя (не в запросе и не в as_user) — выполняю от "
        "имени владельца %s", owner, stack_info=True,
    )
    return owner


def get_owned(session, model, obj_id, user: str):
    """Строка `model` с id, принадлежащая `user` (колонка owner), иначе 404."""
    row = session.get(model, obj_id)
    if row is None or norm_email(getattr(row, "owner", "")) != norm_email(user):
        raise HTTPException(404, "не найдено")
    return row


def owned_work(session, work_id: int, user: str, detail: str = "work not found"):
    """Книга текущего пользователя, иначе 404 (не 403 — не раскрываем чужие id)."""
    from .db.models import Work

    work = session.get(Work, work_id)
    if work is None or work.owner != norm_email(user):
        raise HTTPException(404, detail)
    return work


def owned_work_ids(user: str):
    """Подзапрос id книг пользователя — для фильтра дочерних таблиц по work_id."""
    from sqlmodel import select

    from .db.models import Work

    return select(Work.id).where(Work.owner == norm_email(user))
