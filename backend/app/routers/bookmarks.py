"""Роутер закладок: список/создание/удаление по произведению.

В отличие от Progress (одна строка на work_id), закладок может быть много.
Хранят ratio (сортировка/совместимость) + точный locator для перехода и
необязательную подпись. Вход гейтит nginx (vps-sso);
кто вошёл — заголовок X-Reader-User, и закладки/подсветки доступны только через
книги этого пользователя (serg/tasks#3615).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..auth import owned_work, request_user
from ..db.models import Bookmark, Work
from ..db.session import get_session

router = APIRouter(prefix="/api/bookmarks", tags=["bookmarks"])


class BookmarkIn(BaseModel):
    ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    locator: str = ""
    label: str = ""


@router.get("/{work_id}")
def list_bookmarks(
    work_id: int, session: Session = Depends(get_session)
) -> list[Bookmark]:
    # Нет книги или книга чужая — пустой список, как раньше для несуществующей:
    # ответ одинаков, существование чужой книги не раскрывается (serg/tasks#3615).
    user = request_user()
    if session.exec(select(Work.id).where(Work.id == work_id, Work.owner == user)).first() is None:
        return []
    rows = session.exec(
        select(Bookmark).where(Bookmark.work_id == work_id).order_by(Bookmark.ratio)
    ).all()
    return list(rows)


@router.post("/{work_id}")
def add_bookmark(
    work_id: int,
    body: BookmarkIn,
    session: Session = Depends(get_session),
) -> Bookmark:
    user = request_user()
    owned_work(session, work_id, user)
    bm = Bookmark(work_id=work_id, ratio=body.ratio, locator=body.locator, label=body.label)
    session.add(bm)
    session.commit()
    session.refresh(bm)
    return bm


@router.delete("/id/{bookmark_id}")
def delete_bookmark(
    bookmark_id: int, session: Session = Depends(get_session)
) -> dict:
    user = request_user()
    bm = session.get(Bookmark, bookmark_id)
    # Чужая и несуществующая отвечают одинаково — 404 (serg/tasks#3615): по
    # ответу нельзя отличить «нет такой» от «есть у другого пользователя».
    owner = session.exec(select(Work.owner).where(Work.id == bm.work_id)).first() if bm else None
    if bm is None or owner != user:
        raise HTTPException(404, "not found")
    if bm:
        session.delete(bm)
        session.commit()
    return {"deleted": bool(bm)}
