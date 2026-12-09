"""Роутер подсветок/цитат: список/создание/удаление по произведению.

Зеркало bookmarks.py, плюс поля text (выделенный фрагмент) и color. Много на
work_id. Вход гейтит nginx (vps-sso);
кто вошёл — заголовок X-Reader-User, и закладки/подсветки доступны только через
книги этого пользователя (serg/tasks#3615).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..auth import owned_work, request_user
from ..db.models import Highlight, Work
from ..db.session import get_session

router = APIRouter(prefix="/api/highlights", tags=["highlights"])


class HighlightIn(BaseModel):
    ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    locator: str = ""
    text: str = ""
    color: str = "yellow"


@router.get("/{work_id}")
def list_highlights(
    work_id: int, session: Session = Depends(get_session)
) -> list[Highlight]:
    # Нет книги или книга чужая — пустой список, как раньше для несуществующей:
    # ответ одинаков, существование чужой книги не раскрывается (serg/tasks#3615).
    user = request_user()
    if session.exec(select(Work.id).where(Work.id == work_id, Work.owner == user)).first() is None:
        return []
    rows = session.exec(
        select(Highlight).where(Highlight.work_id == work_id).order_by(Highlight.ratio)
    ).all()
    return list(rows)


@router.post("/{work_id}")
def add_highlight(
    work_id: int,
    body: HighlightIn,
    session: Session = Depends(get_session),
) -> Highlight:
    user = request_user()
    owned_work(session, work_id, user)
    hl = Highlight(
        work_id=work_id,
        ratio=body.ratio,
        locator=body.locator,
        text=body.text,
        color=body.color,
    )
    session.add(hl)
    session.commit()
    session.refresh(hl)
    return hl


@router.delete("/id/{highlight_id}")
def delete_highlight(
    highlight_id: int, session: Session = Depends(get_session)
) -> dict:
    user = request_user()
    hl = session.get(Highlight, highlight_id)
    # Чужая и несуществующая отвечают одинаково — 404 (serg/tasks#3615): по
    # ответу нельзя отличить «нет такой» от «есть у другого пользователя».
    owner = session.exec(select(Work.owner).where(Work.id == hl.work_id)).first() if hl else None
    if hl is None or owner != user:
        raise HTTPException(404, "not found")
    if hl:
        session.delete(hl)
        session.commit()
    return {"deleted": bool(hl)}
