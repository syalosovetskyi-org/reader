"""Роутер библиотеки: список произведений, карточка, загрузка файла вручную."""

from __future__ import annotations

import logging
import os
import tempfile
import zipfile
from functools import partial
from pathlib import Path
from typing import Literal

import anyio

# Явно, а не полагаясь на ленивый __getattr__ пакета: он есть не во всех
# версиях anyio, а промах вылезет только в рантайме при загрузке книги.
import anyio.to_thread
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, select

from .. import covers, upload_progress
from ..auth import as_user, owned_work, request_user, require_owner
from ..db.models import (
    Bookmark,
    ChapterMeta,
    Highlight,
    Monitored,
    PositionHistory,
    Progress,
    Tag,
    Work,
    WorkTag,
    utcnow,
)
from ..db.session import get_session
from ..storage import (
    detect_format,
    extract_books_from_zip,
    import_file,
    sha1_of_file,
)
from ..tagging.store import merge_work_tags, try_apply_meta_tags, visible_work_tags
from ..upload_identity import clean_title, extract_identity

log = logging.getLogger("reader.library")

router = APIRouter(prefix="/api/library", tags=["library"])


def remove_unreferenced(session: Session, path_str: str, desc: str, work_id: int) -> None:
    """Удалить файл с диска, если на него больше не ссылается ни одна книга.

    Файлы книг и обложек общие для всех пользователей (имя по SHA-1, дедуп на
    диске, serg/tasks#3615): одна и та же книга у двух людей — две Work на один
    файл. Удаление книги у одного не должно отнимать файл у другого.
    Вызывать ПОСЛЕ того, как удаляемая книга ушла из БД (или исключена из поиска).
    """
    if not path_str:
        return
    from sqlalchemy import or_

    other = session.exec(
        select(Work.id).where(
            Work.id != work_id,
            or_(Work.file_path == path_str, Work.cover_path == path_str,
                Work.converted_path == path_str),
        )
    ).first()
    if other is not None:
        log.info("%s книги %s не удаляю: им пользуется книга %s (%s)",
                 desc.capitalize(), work_id, other, path_str)
        return
    try:
        os.remove(path_str)
    except FileNotFoundError:
        # Осознанно не считаем ошибкой: файла уже нет на диске (удалён ранее или
        # не создавался) — цель удаления достигнута, файл отсутствует.
        log.debug("%s книги %s уже отсутствует на диске: %s",
                  desc.capitalize(), work_id, path_str)
    except OSError as e:
        log.warning("Не удалось удалить %s книги %s (%s): %s", desc, work_id, path_str, e)


def _fsize(p: str) -> int:
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


# serg/tasks#3234: 21.11.2026 авто-дедуп склеил загрузки Unsong (PDF и три EPUB —
# разные переводы) в самый большой файл и удалил EPUB, который Серж читал.
# Дедуп нужен против calibre-стабов и повторных импортов; самостоятельный файл,
# отличный от выжившего, он больше не удаляет.
RECENT_READ_DAYS = 30


def _recently_read(session: Session, work: Work) -> bool:
    from datetime import timedelta

    prog = session.exec(select(Progress).where(Progress.work_id == work.id)).first()
    return bool(prog and prog.last_read_time
                and prog.last_read_time > utcnow() - timedelta(days=RECENT_READ_DAYS))


def _keep_separately(session: Session, keep: Work, dup: Work) -> str:
    """Причина НЕ сливать dup в keep (пустая строка — сливать можно)."""
    from datetime import timedelta

    # serg/tasks#3240: издания, которые человек связал, — разные книги по его
    # решению; дедуп их не сливает и не удаляет никогда (даже стаб без файла).
    if dup.edition_group_id or keep.edition_group_id:
        return "связанное издание (группа изданий)"
    if not dup.file_path:
        # Стаб без файла (calibre-ссылка) — сливаем как раньше, но не книгу, которую
        # читают в другом формате: CFI из EPUB в PDF указывает в никуда, место терялось.
        if ((dup.file_format or "").lower() != (keep.file_format or "").lower()
                and _recently_read(session, dup)):
            return f"читается в другом формате ({dup.file_format} vs {keep.file_format})"
        return ""
    if keep.file_path and dup.sha1 and dup.sha1 == keep.sha1:
        return ""  # тот же файл — настоящий дубль
    if keep.file_path and (dup.file_format or "").lower() != (keep.file_format or "").lower():
        return f"разные форматы ({dup.file_format} vs {keep.file_format})"
    if dup.site == "upload" or keep.site == "upload":
        return "пользовательская загрузка с другим файлом (другой перевод/издание)"
    prog = session.exec(select(Progress).where(Progress.work_id == dup.id)).first()
    if prog is not None and prog.last_read_time and prog.last_read_time > utcnow() - timedelta(days=RECENT_READ_DAYS):
        return f"читалась {prog.last_read_time:%Y-%m-%d}"
    return ""


def _dedup_works(session: Session) -> int:
    """Схлопнуть дубли книг (одинаковые название+автор): оставить самый полный
    файл, перевесить на него мониторинг, снести прогресс и файлы дублей.
    Возвращает число удалённых книг."""
    from collections import defaultdict

    from .. import book_identity as bi

    def _dsc(w: Work) -> dict:
        d = bi.work_descriptor(w)
        d["annotation"] = w.description or ""
        return d

    # Группируем по базовому названию (дёшево), внутри — кластеризуем по same_book:
    # одна книга с автором-ником и настоящим именем сливается, тёзки и разные тома —
    # нет (устойчиво к записи автора на разных ресурсах).
    # Ключ — (владелец, название): книги РАЗНЫХ пользователей не сливаются
    # никогда, даже одинаковые (serg/tasks#3615).
    buckets: dict[tuple[str, str], list[Work]] = defaultdict(list)
    for w in session.exec(select(Work)).all():
        buckets[(w.owner or "", bi._title_key(w.title)[0])].append(w)

    removed_works = 0
    for ws in buckets.values():
        if len(ws) <= 1:
            continue
        clusters: list[list[Work]] = []
        for w in ws:
            gta = (
                (lambda w=w: bi.extract_text_sample(w.file_path, w.file_format))
                if w.file_path
                else None
            )
            for cl in clusters:
                c0 = cl[0]
                gtb = (
                    (lambda c0=c0: bi.extract_text_sample(c0.file_path, c0.file_format))
                    if c0.file_path
                    else None
                )
                if bi.same_book(_dsc(w), _dsc(c0), get_text_a=gta, get_text_b=gtb):
                    cl.append(w)
                    break
            else:
                clusters.append([w])
        for cl in clusters:
            if len(cl) <= 1:
                continue
            # Безопасность: не сливаем сборники/омнибусы без автора (upload с пустым
            # автором) — иначе рискуем склеить их с одиночной книгой того же названия.
            if any(w.site == "upload" and not (w.author or "").strip() for w in cl):
                continue
            # Полный файл — первым. У calibre-ссылок файла нет (размер 0 у всех), и раньше
            # выживала случайная: 03.12 читаемый EPUB заменился новым стабом PDF. Теперь
            # при равенстве остаётся та, что читали последней, затем более старая запись.
            read_at = {
                wid: at.timestamp() for wid, at in session.exec(
                    select(Progress.work_id, Progress.last_read_time)
                    .where(Progress.work_id.in_([w.id for w in cl]))
                ).all() if at
            }
            cl.sort(key=lambda w: (-_fsize(w.file_path), -read_at.get(w.id, 0), w.id))
            keep = cl[0]
            for dup in cl[1:]:
                why = _keep_separately(session, keep, dup)
                if why:
                    log.info("dedup: оставляю отдельно work %s «%s» (выживший %s): %s",
                             dup.id, dup.title, keep.id, why)
                    continue
                # Переносим на выжившего то, чего у него нет: calibre_id (иначе
                # следующий calibre-синк пересоздаст удалённый дубль — рецидив),
                # описание и обложку.
                if dup.calibre_id is not None and keep.calibre_id is None:
                    keep.calibre_id = dup.calibre_id
                if dup.description and not keep.description:
                    keep.description = dup.description
                if dup.cover_path and not keep.cover_path:
                    keep.cover_path = dup.cover_path
                    keep.cover_source = dup.cover_source
                session.add(keep)
                # 1. Monitored: перевешиваем подписки на keep; дубли по source_url удаляем
                existing_mon_urls = {
                    (m.source_url or "").strip()
                    for m in session.exec(select(Monitored).where(Monitored.work_id == keep.id)).all()
                    if (m.source_url or "").strip()
                }
                for m in session.exec(
                    select(Monitored).where(Monitored.work_id == dup.id)
                ).all():
                    url = (m.source_url or "").strip()
                    if url and url in existing_mon_urls:
                        session.delete(m)
                    else:
                        m.work_id = keep.id
                        session.add(m)
                        if url:
                            existing_mon_urls.add(url)

                # 2. Bookmark: переносим закладки пользователя на keep; удаляем только дубликаты
                # Правило уникальности: (locator, label, ratio)
                existing_bm_keys = {
                    (b.locator or "", round(float(b.ratio or 0.0), 4), b.label or "")
                    for b in session.exec(select(Bookmark).where(Bookmark.work_id == keep.id)).all()
                }
                for bm in session.exec(
                    select(Bookmark).where(Bookmark.work_id == dup.id)
                ).all():
                    key = (bm.locator or "", round(float(bm.ratio or 0.0), 4), bm.label or "")
                    if key in existing_bm_keys:
                        session.delete(bm)
                    else:
                        bm.work_id = keep.id
                        session.add(bm)
                        existing_bm_keys.add(key)

                # 3. Highlight: переносим цитаты/выделения на keep; удаляем только дубликаты
                # Правило уникальности: (locator, text)
                existing_hl_keys = {
                    (h.locator or "", h.text or "")
                    for h in session.exec(select(Highlight).where(Highlight.work_id == keep.id)).all()
                }
                for hl in session.exec(
                    select(Highlight).where(Highlight.work_id == dup.id)
                ).all():
                    key = (hl.locator or "", hl.text or "")
                    if key in existing_hl_keys:
                        session.delete(hl)
                    else:
                        hl.work_id = keep.id
                        session.add(hl)
                        existing_hl_keys.add(key)

                # 4. PositionHistory: переносим историю переходов на keep; удаляем дубликаты
                # Правило уникальности: (locator, text_anchor, ratio)
                existing_ph_keys = {
                    (ph.locator or "", ph.text_anchor or "", round(float(ph.ratio or 0.0), 4))
                    for ph in session.exec(select(PositionHistory).where(PositionHistory.work_id == keep.id)).all()
                }
                for ph in session.exec(
                    select(PositionHistory).where(PositionHistory.work_id == dup.id)
                ).all():
                    key = (ph.locator or "", ph.text_anchor or "", round(float(ph.ratio or 0.0), 4))
                    if key in existing_ph_keys:
                        session.delete(ph)
                    else:
                        ph.work_id = keep.id
                        session.add(ph)
                        existing_ph_keys.add(key)

                # 5. ChapterMeta: переносим метаданные глав на keep; дубли по url/number удаляем
                existing_cm_keys = {
                    (cm.url or "") if cm.url else str(cm.number)
                    for cm in session.exec(select(ChapterMeta).where(ChapterMeta.work_id == keep.id)).all()
                }
                for cm in session.exec(
                    select(ChapterMeta).where(ChapterMeta.work_id == dup.id)
                ).all():
                    key = (cm.url or "") if cm.url else str(cm.number)
                    if key in existing_cm_keys:
                        session.delete(cm)
                    else:
                        cm.work_id = keep.id
                        session.add(cm)
                        existing_cm_keys.add(key)

                # 6. Progress: у keep может быть только ОДНА строка progress (unique=True).
                # Если у keep прогресса не было — переносим прогресс дубля.
                # Если у обоих есть — оставляем более свежий/продвинутый, дубль удаляем.
                keep_prog = session.exec(select(Progress).where(Progress.work_id == keep.id)).first()
                dup_prog = session.exec(select(Progress).where(Progress.work_id == dup.id)).first()
                if dup_prog is not None:
                    if keep_prog is None:
                        dup_prog.work_id = keep.id
                        session.add(dup_prog)
                    else:
                        dup_ts = dup_prog.last_read_time or utcnow()
                        keep_ts = keep_prog.last_read_time or utcnow()
                        if dup_ts > keep_ts or (dup_prog.saved_at or 0) > (keep_prog.saved_at or 0):
                            from .progress import _push_history, bump_rev, same_place

                            if not same_place(keep_prog.locator, keep_prog.text_anchor,
                                              dup_prog.locator, dup_prog.text_anchor,
                                              keep_prog.ratio, dup_prog.ratio):
                                _push_history(session, keep_prog, reason="merge")
                            bump_rev(keep_prog)
                            keep_prog.ratio = dup_prog.ratio
                            keep_prog.locator = dup_prog.locator
                            keep_prog.text_anchor = dup_prog.text_anchor
                            keep_prog.book_rev = dup_prog.book_rev
                            keep_prog.file_format = dup_prog.file_format
                            keep_prog.saved_at = dup_prog.saved_at
                            keep_prog.finished_at = dup_prog.finished_at
                            keep_prog.finished_chapters = dup_prog.finished_chapters
                            keep_prog.last_read_time = dup_prog.last_read_time
                            keep_prog.chapters_at_read = dup_prog.chapters_at_read
                            keep_prog.chapter = dup_prog.chapter
                            keep_prog.source = dup_prog.source
                            session.add(keep_prog)
                        session.delete(dup_prog)

                if dup.file_path and dup.file_path != keep.file_path:
                    # Файл может быть и у книги другого пользователя (общий по SHA-1).
                    remove_unreferenced(session, dup.file_path, "файл дубля", dup.id)
                merge_work_tags(session, keep, dup)
                session.delete(dup)
                removed_works += 1
    session.commit()
    return removed_works


def _backfill_covers(session: Session) -> int:
    """Дозаполнить настоящие обложки: встроенная в файл → с сайта-источника/зеркал.
    ИИ-обложку (generated/gen_failed) считаем временной и всегда вытесняем
    найденной настоящей. Возвращает число обновлённых книг."""
    added_covers = 0
    for w in session.exec(select(Work)).all():
        # ИИ-обложка (сгенерирована / генерация не удалась) — временная заглушка,
        # её ВСЕГДА вытесняем настоящей, если удалось найти.
        is_ai = w.cover_source in ("generated", "gen_failed")
        # Уже есть настоящая (не-ИИ) обложка — не трогаем.
        if w.cover_path and os.path.exists(w.cover_path) and not is_ai:
            continue
        c = None
        src = ""
        # 1) встроенная в файл книги (самый надёжный источник).
        if w.file_path and os.path.exists(w.file_path):
            with as_user(w.owner):
                c = covers.extract_cover(w.file_path, w.file_format, w.sha1)
            src = "embedded" if c else ""
        # 2) настоящая обложка с сайта-источника или зеркал на других сайтах.
        #    Даже поверх ИИ: реальная обложка приоритетнее сгенерированной. Раньше
        #    источник для ИИ-книг НЕ пробовался — и книга, у которой обложка не
        #    скачалась с первого раза (сайт под защитой/таймаут), НАВСЕГДА
        #    оставалась с ИИ-картинкой. Дженерик-баннер отсекается по md5+форме
        #    кадра внутри fetch_source_cover, так что хорошую ИИ он не затрёт.
        if not c and w.source_url:
            # Обход всей базы: от имени владельца книги и в её собственный файл
            # (cover_key) — чужая обложка с тем же sha1 не затирается (#3615).
            with as_user(w.owner):
                c = covers.fetch_source_cover(
                    w.source_url, covers.cover_key(w), w.title, w.author
                )
            src = "source" if c else ""
        if c:
            w.cover_path = str(c)
            w.cover_source = src
            session.add(w)
            added_covers += 1
    session.commit()
    return added_covers


# Глобальное обслуживание всей базы — только владельцу (serg/tasks#3615).
@router.post("/maintenance", dependencies=[Depends(require_owner)])
def maintenance(session: Session = Depends(get_session)) -> dict:
    """Убрать дубликаты книг (оставить самый полный файл), подчистить мониторинг,
    добэкафиллить обложки."""
    removed_works = _dedup_works(session)

    # Дедуп мониторинга: одна запись на work_id/source_url + снятие ложных
    # has_update (см. accounts.dedup — единый переиспользуемый модуль).
    from ...accounts.dedup import dedup_monitored

    removed_mon = dedup_monitored(session)["removed"]

    added_covers = _backfill_covers(session)
    return {
        "removed_duplicates": removed_works,
        "removed_monitored": removed_mon,
        "covers_added": added_covers,
    }


# Поля, которые реально рисует список библиотеки (frontend/js/library.js).
# Всё остальное страница книги дотягивает через GET /api/library/{id}.
_LIST_COLUMNS = (
    Work.id,
    Work.title,
    Work.author,
    Work.calibre_id,
    Work.chapters_count,
    Work.file_format,  # читалка по нему узнаёт PDF: память формата, кнопка PDF/EPUB
    Work.series,
    Work.series_index,
    Work.updated_at,
    Work.content_updated_at,  # «обновлено» для карточки — про главы, не про чтение
    Work.write_status,
    Work.cover_path,  # только ради cover_v ниже, наружу не отдаётся
)


@router.get("")
def list_works(
    hidden: bool = False,
    session: Session = Depends(get_session),
) -> list[dict]:
    """Все произведения, новые сверху — узким набором полей.

    Раньше здесь материализовался весь Work: 27 колонок × ~1400 записей, потом из
    словаря выбрасывалось description — то есть длинные аннотации ехали из БД
    только чтобы быть выкинутыми в Python. Сам Postgres в этом не виноват (6 мс
    из ~104), горит сериализация: ORM-материализация ~45%, json.dumps ~16%,
    model_dump ~13%.
    """
    user = request_user()
    result = []
    # Скрытые книги (serg/tasks#923) в обычном списке не показываются; фронт
    # берёт их отдельным запросом ?hidden=1 и только когда человек ищет.
    # `is_(True)` / `~is_(True)`, а не `== False`: у книг, заведённых до
    # появления колонки, значение может остаться NULL, и сравнение с False
    # потеряло бы их из библиотеки молча.
    cond = Work.hidden.is_(True) if hidden else ~Work.hidden.is_(True)
    # Только книги вошедшего пользователя (serg/tasks#3615).
    cond = cond & (Work.owner == user)
    rows = session.exec(
        select(*_LIST_COLUMNS).where(cond).order_by(Work.updated_at.desc())
    ).all()
    tag_ids: dict[int, list[int]] = {}
    # Один узкий запрос на всю выдачу, без ORM-моделей тегов и без N+1.
    for work_id, tag_id in session.exec(
        select(WorkTag.work_id, WorkTag.tag_id)
        .join(Tag, Tag.id == WorkTag.tag_id)
        .join(Work, Work.id == WorkTag.work_id)
        .where(cond, WorkTag.removed.is_(False), Tag.state == "active")
        .order_by(WorkTag.work_id, WorkTag.tag_id)
    ).all():
        tag_ids.setdefault(work_id, []).append(tag_id)
    for r in rows:
        cover_path = r.cover_path
        cover_v = 0
        if cover_path:
            p = Path(cover_path)
            cover_v = int(p.stat().st_mtime) if p.exists() else 0
        result.append(
            {
                "id": r.id,
                "title": r.title,
                "author": r.author,
                "calibre_id": r.calibre_id,
                "chapters_count": r.chapters_count,
                "file_format": r.file_format,
                "series": r.series,
                "series_index": r.series_index,
                "updated_at": r.updated_at,
                "content_updated_at": r.content_updated_at,
                "cover_v": cover_v,
                "write_status": r.write_status,
                "tag_ids": tag_ids.get(r.id, []),
            }
        )
    return result


# Массовый перескан метаданных всей базы — только владельцу.
@router.post("/backfill-meta", dependencies=[Depends(require_owner)])
def backfill_meta(
    session: Session = Depends(get_session), limit: int = 0, force: bool = False
) -> dict:
    """Разобрать метаданные (описание/жанры/статус/рейтинг) из локальных файлов
    (epub-opf и fb2) для книг, где они ещё не заполнены. Без сети."""
    from .. import bookmeta

    updated = 0
    scanned = 0
    q = select(Work) if force else select(Work).where(Work.meta_synced == False)  # noqa: E712
    for w in session.exec(q).all():
        if limit and updated >= limit:
            break
        if not w.file_path or not os.path.exists(w.file_path):
            continue
        scanned += 1
        meta = bookmeta.extract_meta(w.file_path, w.file_format)
        if not meta:
            continue
        if bookmeta.apply_meta(w, meta, overwrite=True):
            session.add(w)
            try_apply_meta_tags(session, w)
            updated += 1
    session.commit()
    return {"scanned": scanned, "updated": updated}


def _do_refresh_covers() -> None:
    """Фоновое обновление обложек — запускается из refresh_covers."""
    import logging as _logging
    import re as _re
    from urllib.parse import urlparse

    from ...downloaders import authortoday as _at
    from ...downloaders.redirect_guard import check_url, guarded_client, host_matches
    from ..db.session import get_session as _gs

    _log = _logging.getLogger("reader.covers_refresh")

    _ELIGIBLE_HOSTS = ("ficbook.net", "readli.net", "searchfloor.org", "fanfics.me")

    def _host_ok(url: str) -> bool:
        h = (urlparse(url).hostname or "").lower()
        return host_matches(h, _ELIGIBLE_HOSTS)

    def _author_match(our: str, at_author: str) -> bool:
        if not our or not at_author:
            return False
        our_words = {w.lower().strip(".,") for w in our.split() if len(w) > 2}
        at_words = {w.lower().strip(".,") for w in at_author.split() if len(w) > 2}
        return bool(our_words & at_words)

    def _at_author(at_url: str) -> str:
        try:
            check_url(at_url)
            with guarded_client(
                timeout=10,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0"},
            ) as _c:
                r = _c.get(at_url)
            _pat = "itemprop=['\"{0,1}author['\"{0,1}[^>]*>([^<]{2,60})<"
            m = _re.search(_pat, r.text)
            if not m:
                m = _re.search(
                    r"book-authors[^>]*>.*?href=[^>]+>([^<]{2,60})<", r.text, _re.S
                )
            return m.group(1).strip() if m else ""
        except Exception as e:  # noqa: BLE001 — нет автора AT → обложку не трогаем
            _log.warning("обложки: не удалось прочитать автора %s: %s", at_url, e)
            return ""

    for session in _gs():
        works = session.exec(select(Work)).all()
        for w in works:
            if not w.title or not w.source_url or not _host_ok(w.source_url):
                continue
            if w.cover_source == "manual":  # выбор человека (serg/tasks#1055)
                continue
            try:
                at_url = _at.search_work(w.title, w.author or "")
                if not at_url:
                    continue
                at_author = _at_author(at_url)
                if not _author_match(w.author or "", at_author):
                    continue
                img_bytes = covers.fetch_cover_bytes(at_url)
                if not img_bytes or len(img_bytes) < 5000:
                    continue
                with as_user(w.owner):
                    new_path = covers.save_cover_bytes(img_bytes, covers.cover_key(w))
                if new_path:
                    w.cover_path = str(new_path)
                    session.add(w)
                    session.commit()
            except Exception as e:  # noqa: BLE001 — одна книга не останавливает обход
                _log.warning("обложки: книга %s «%s» пропущена: %s", w.id, w.title, e)


# Обход обложек всей базы — только владельцу.
@router.post("/refresh-covers", dependencies=[Depends(require_owner)])
def refresh_covers(background_tasks: BackgroundTasks) -> dict:
    """Запускает обновление обложек с author.today в фоне, возвращает сразу."""
    background_tasks.add_task(_do_refresh_covers)
    return {"status": "started"}


# Google Drive ReadEra/Books — диск владельца; книги ложатся владельцу.
@router.post("/scan-drive-books", dependencies=[Depends(require_owner)])
def scan_drive_books(
    days: int = 7,
    limit: int = 30,
    commit: bool = False,
    session: Session = Depends(get_session),
) -> dict:
    """Сканировать gdrive:ReadEra/Books и импортировать недавно добавленные книги.
    dry-run по умолчанию (commit=false) — вернёт список кандидатов, ничего не меняя."""
    from ..drive_books import scan

    return scan(session, days=days, limit=limit, commit=commit)


@router.get("/{work_id}")
def get_work(
    work_id: int, session: Session = Depends(get_session)
) -> dict:
    user = request_user()
    work = owned_work(session, work_id, user)
    from ..book_revision import file_rev
    from ..editions import official_epub_for

    d = work.model_dump()
    d["tags"] = visible_work_tags(session, work_id)
    d["file_rev"] = file_rev(work)
    d.update(_completeness(work, session))
    off = official_epub_for(session, work)
    d["official_epub_id"] = off.id if off is not None else None
    return d


class AddTagIn(BaseModel):
    tag_id: int


class WriteStatusIn(BaseModel):
    status: Literal["", "done", "wip", "dead"]


@router.post("/{work_id}/tags")
def add_work_tag(
    work_id: int, body: AddTagIn, session: Session = Depends(get_session),
) -> list[dict]:
    user = request_user()
    owned_work(session, work_id, user)
    tag = session.get(Tag, body.tag_id)
    if tag is None or tag.state != "active" or tag.owner != user:
        raise HTTPException(404, "active tag not found")
    row = session.get(WorkTag, (work_id, tag.id))
    if row is None:
        row = WorkTag(work_id=work_id, tag_id=tag.id)
    row.source, row.confidence, row.removed = "manual", 1.0, False
    session.add(row)
    session.commit()
    return visible_work_tags(session, work_id)


@router.delete("/{work_id}/tags/{tag_id}")
def remove_work_tag(
    work_id: int, tag_id: int, session: Session = Depends(get_session),
) -> list[dict]:
    user = request_user()
    owned_work(session, work_id, user)
    tag = session.get(Tag, tag_id)
    if tag is None or tag.owner != user:
        raise HTTPException(404, "tag not found")
    row = session.get(WorkTag, (work_id, tag_id))
    if row is None:
        row = WorkTag(work_id=work_id, tag_id=tag_id)
    row.source, row.confidence, row.removed = "manual", 1.0, True
    session.add(row)
    session.commit()
    return visible_work_tags(session, work_id)


@router.put("/{work_id}/write-status")
def set_write_status(
    work_id: int, body: WriteStatusIn, session: Session = Depends(get_session),
) -> dict:
    user = request_user()
    work = owned_work(session, work_id, user)
    work.write_status = body.status
    work.write_status_source = "manual"
    work.write_status_checked_at = utcnow()
    session.add(work)
    session.commit()
    return {"write_status": work.write_status, "write_status_source": work.write_status_source}


def _completeness(work: Work, session: Session) -> dict:
    """Полнота книги для страницы «информация»: сколько глав у нас и сколько на
    сайте. Без этих двух чисел «недокачано» невозможно ни увидеть, ни проверить
    — книга просто молча стоит на месте (живой случай: 21 глава из 25).

    Считается только для одной книги (страница), а не для списка: обход файла
    на каждую карточку библиотеки был бы неоправданно дорогим.
    """
    from ...accounts.monitor import _metric_kind
    from ..services import count_sections

    # Нет файла — нет и глав «у нас». Иначе книга-ссылка (только в Calibre или
    # ещё не скачанная) показывала бы унаследованное от метаданных число как
    # будто она уже лежит на диске.
    have = (work.chapters_count or 0) if work.file_path else 0
    if not have and work.file_path:
        # Ленивый бэкфилл: поле появилось позже части книг, и без досчёта
        # страница показывала бы «— из 25» на давно скачанной книге.
        try:
            have = count_sections(
                work.file_path, work.file_format, book_title=work.title or ""
            )
        except Exception:  # noqa: BLE001
            have = 0
        if have and have != (work.chapters_count or 0):
            # Пересчёт по файлу разошёлся с сохранённым — значит контент менялся
            # мимо обычного пути (ручная замена файла, сбой при докачке).
            work.chapters_count = have
            work.content_updated_at = utcnow()
            session.add(work)
            session.commit()

    mons = session.exec(
        select(Monitored).where(Monitored.work_id == work.id, Monitored.owner == work.owner)
    ).all()
    # Из нескольких подписок берём ту, что видела больше глав — она и есть
    # самый полный известный источник.
    best = max(mons, key=lambda m: m.last_seen_chapters or 0, default=None)
    site = (best.last_seen_chapters or 0) if best else 0
    unit = (
        _metric_kind(best.last_seen_source or best.source_url) if best else "chapters"
    )
    return {
        "chapters_have": have,
        "chapters_site": site,
        # «страницы» у readli — величина ДРУГОГО рода, и подписывать её главами
        # нельзя: 21 глава «из 84» выглядела бы как потеря двух третей книги.
        "chapters_unit": unit,
        "monitored": bool(mons),
        "update_error": (best.last_error or "") if best else "",
        "update_paused": bool(best and (best.fail_count or 0) >= 5),
    }


def _add_work(
    session: Session, title: str, fmt: str, dest: Path, sha1: str, author: str = "",
    owner: str = "",
) -> Work:
    """Завести запись о загруженной книге (owner — кто загрузил)."""
    work = Work(
        owner=owner,
        title=title,
        author=author,
        site="upload",
        file_path=str(dest),
        file_format=fmt,
        sha1=sha1,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    session.add(work)
    session.commit()
    session.refresh(work)
    return work


async def _import_one(
    session: Session, path: Path, title: str, job_id: str | None = None, *, owner: str
) -> tuple[Work, bool]:
    """Импортировать один файл книги. Возвращает (книга, новая ли она).

    Файловые операции — в поток: это async-обработчик, а sha1_of_file читает
    книгу целиком и import_file её копирует.
    """
    fmt = detect_format(path.name)
    if not fmt:
        raise HTTPException(400, f"неподдерживаемый формат: {path.name}")
    sha1 = await anyio.to_thread.run_sync(sha1_of_file, path)
    # Дедуп: если книга с таким SHA-1 уже есть У ЭТОГО пользователя — вернуть её.
    # У другого пользователя та же книга — отдельная Work на тот же файл.
    existing = session.exec(select(Work).where(Work.sha1 == sha1, Work.owner == owner)).first()
    if existing:
        return existing, False
    dest, _ = await anyio.to_thread.run_sync(import_file, path, sha1)
    if fmt == "pdf":
        from .. import pdf_pages

        await anyio.to_thread.run_sync(pdf_pages.ensure, Path(dest), sha1)
    # Название и автор — из самого файла (serg/tasks#1055); имя файла — последний
    # запасной вариант. Разбор читает файл → в поток, а не в event loop; сбой не роняет загрузку.
    if job_id:
        upload_progress.update(job_id, "извлечение метаданных")
    found_title, found_author = await anyio.to_thread.run_sync(
        extract_identity, path, fmt, title
    )
    work = _add_work(session, found_title or clean_title(title) or "Без названия", fmt, dest, sha1,
                     found_author, owner=owner)
    from .. import bookmeta
    meta = await anyio.to_thread.run_sync(bookmeta.extract_meta, str(dest), fmt)
    # Название и автор уже выбраны extract_identity с отсевом хешей и заглушек.
    meta = {k: v for k, v in (meta or {}).items() if k not in ("title", "author")}
    if meta:
        bookmeta.apply_meta(work, meta, overwrite=True)
        session.add(work)
        try_apply_meta_tags(session, work)
        session.commit()
    if job_id:
        upload_progress.update(job_id, "извлечение обложки")
    cover = await anyio.to_thread.run_sync(covers.extract_cover, str(dest), fmt, sha1)
    if cover:
        work.cover_path = str(cover)
        work.cover_source = "embedded"
        session.add(work)
        session.commit()
    return work, True


async def _import_zip(
    session: Session, zip_path: Path, job_id: str | None = None, *, owner: str
) -> dict:
    """Импортировать книги из zip: один файл внутри — одна книга, много — много."""
    with tempfile.TemporaryDirectory() as td:
        try:
            paths = await anyio.to_thread.run_sync(
                extract_books_from_zip, zip_path, Path(td)
            )
        except zipfile.BadZipFile:
            raise HTTPException(400, "файл не открывается как zip-архив") from None
        except ValueError as e:
            # Единственный ValueError отсюда — превышен лимит распаковки.
            raise HTTPException(400, str(e)) from None
        if not paths:
            raise HTTPException(400, "в архиве нет книг (.epub, .fb2, .pdf)")
        added: list[Work] = []
        duplicates: list[Work] = []
        for p in paths:
            work, is_new = await _import_one(session, p, p.stem, job_id, owner=owner)
            (added if is_new else duplicates).append(work)
    return {
        "ok": True,
        "added": len(added),
        "duplicates": len(duplicates),
        "works": [{"id": w.id, "title": w.title, "new": True} for w in added]
        + [{"id": w.id, "title": w.title, "new": False} for w in duplicates],
    }


class UploadJobIn(BaseModel):
    filename: str


@router.post("/upload/jobs")
def create_upload_job(payload: UploadJobIn) -> dict:
    user = request_user()
    return upload_progress.create(payload.filename, owner=user)


@router.post("/upload/jobs/{job_id}/cancel")
def cancel_upload_job(job_id: str) -> dict:
    user = request_user()
    upload_progress.update(job_id, "ошибка загрузки",
                           error="отправка файла прервана — повторите загрузку", owner=user)
    return {"ok": True}


@router.post("/upload", response_model=None)
async def upload_book(
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    job_id: str | None = None,
) -> Work | dict:
    """Загрузка с этапами в общей панели; старый контракт ответа сохранён."""
    user = request_user()
    filename = file.filename or ""
    if job_id:
        upload_progress.check_owner(job_id, user)
    job_id = job_id or upload_progress.create(filename, owner=user)["job_id"]
    tmp_path = None
    try:
        upload_progress.update(job_id, "приём файла")
        suffix = Path(filename).suffix.lower()
        is_zip = suffix == ".zip"
        if not detect_format(filename) and not is_zip:
            raise HTTPException(400, "поддерживаются только .epub, .fb2, .pdf и .zip с книгами внутри")
        fd, tmp_name = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        tmp_path = Path(tmp_name)
        async with await anyio.open_file(tmp_path, "wb") as tmp:
            while chunk := await file.read(1 << 20):
                await tmp.write(chunk)
        upload_progress.update(job_id, "обработка файла")
        if is_zip:
            result = await _import_zip(session, tmp_path, job_id, owner=user)
            works = result["works"]
        else:
            result, _ = await _import_one(session, tmp_path, Path(filename).stem, job_id, owner=user)
            works = [{"id": result.id, "title": result.title}]
        upload_progress.update(job_id, "добавлено", works=works)
        return result
    except Exception as exc:
        session.rollback()
        reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
        try:
            upload_progress.update(job_id, "ошибка загрузки", error=reason)
        except HTTPException as e:
            # Задание уже закрыто (отменено клиентом) — исходную ошибку всё равно
            # пробрасываем ниже; сам факт видно в журнале.
            log.warning("загрузка %s: не удалось отметить ошибку в задании: %s", job_id, e.detail)
        raise
    finally:
        if tmp_path:
            await anyio.to_thread.run_sync(partial(tmp_path.unlink, missing_ok=True))


class IdentityIn(BaseModel):
    title: str = Field(max_length=500)
    author: str | None = Field(default=None, max_length=500)

    @field_validator("title", "author")
    @classmethod
    def strip_identity(cls, value: str | None, info):
        if value is None:
            return None
        value = value.strip()
        if info.field_name == "title" and not value:
            raise ValueError("название не должно быть пустым")
        return value


@router.put("/{work_id}/identity")
def rename_book(
    work_id: int, payload: IdentityIn, session: Session = Depends(get_session),
) -> dict:
    """Исправить название и автора вручную (serg/tasks#1903)."""
    user = request_user()
    work = owned_work(session, work_id, user)
    work.title = payload.title
    work.title_manual = True
    if payload.author is not None:
        work.author = payload.author
        work.author_manual = True
    session.add(work)
    session.commit()
    return {"id": work.id, "title": work.title, "author": work.author}


class HiddenIn(BaseModel):
    hidden: bool


@router.put("/{work_id}/hidden")
def set_hidden(
    work_id: int, payload: HiddenIn, session: Session = Depends(get_session),
) -> dict:
    """Скрыть книгу из библиотеки или вернуть её обратно (serg/tasks#923).

    updated_at намеренно НЕ трогаем: он задаёт порядок библиотеки, и книга,
    которую вернули из скрытых, прыгала бы на первое место как свежая.
    """
    user = request_user()
    work = owned_work(session, work_id, user)
    work.hidden = bool(payload.hidden)
    session.add(work)
    session.commit()
    return {"ok": True, "id": work_id, "hidden": work.hidden}


class MirrorIn(BaseModel):
    url: str
    # Сделать адрес основным источником книги: на него поведёт «Оригинал», и
    # его же спросит кнопка проверки. Нужно, когда фик переехал (ficbook выдал
    # новый id, старая страница — 404).
    primary: bool = False


@router.post("/{work_id}/mirror")
def add_mirror(
    work_id: int, payload: MirrorIn, session: Session = Depends(get_session),
) -> dict:
    """Добавить книге ещё один адрес на сайте (serg/tasks#1853).

    Заводит подписку на этот адрес, привязанную к книге: дальше монитор
    проверяет его наравне с остальными и докачивает с того, где глав больше.
    Счётчик «видели» стартует с числа глав книги, чтобы новая подписка не
    вызвала полную перекачку на первом же тике.
    """
    user = request_user()
    from ...accounts import monitor
    from ..blacklist import unblock
    from ..source_url import SourceUrlError, validate_source_url

    work = owned_work(session, work_id, user)
    # Только сайты-источники reader и только глобальные IP (serg/tasks#1859, SSRF).
    try:
        url = validate_source_url(payload.url)
    except SourceUrlError as e:
        raise HTTPException(400, str(e)) from e
    other = session.exec(
        select(Monitored).where(Monitored.source_url == url, Monitored.work_id != work_id,
                                Monitored.owner == user)
    ).first()
    if other and other.work_id:
        raise HTTPException(409, f"этот адрес уже привязан к другой книге (id {other.work_id})")
    unblock(session, source_url=url, owner=user)  # явное ручное действие снимает чёрный список
    mon = monitor.add_monitor(session, url, work.id, int(work.chapters_count or 0), owner=user)
    if mon is None:
        raise HTTPException(409, "адрес в чёрном списке")
    if payload.primary and work.source_url != url:
        work.source_url = url
        session.add(work)
        session.commit()
    return {"ok": True, "monitor_id": mon.id, "source_url": work.source_url}


@router.delete("/{work_id}/update-flag")
def clear_update_flag(
    work_id: int, session: Session = Depends(get_session)
) -> dict:
    """Сбросить has_update для книги (пользователь дочитал до конца)."""
    user = request_user()
    owned_work(session, work_id, user)
    mons = session.exec(
        select(Monitored).where(Monitored.work_id == work_id, Monitored.owner == user)
    ).all()
    for m in mons:
        if m.has_update:
            m.has_update = False
            session.add(m)
    session.commit()
    return {"ok": True}


CHILD_MODELS = (
    WorkTag,
    PositionHistory,
    ChapterMeta,
    Bookmark,
    Highlight,
    Progress,
    Monitored,
)


@router.delete("/{work_id}")
def delete_work(
    work_id: int, session: Session = Depends(get_session)
) -> dict:
    """Удалить книгу из библиотеки (файл + БД)."""
    user = request_user()
    work = owned_work(session, work_id, user)
    # Чёрный список: запоминаем книгу (название/автор + все source_url), чтобы
    # фиды и монитор её больше не докачивали и не показывали в библиотеке.
    from ..blacklist import add_entry as _bl_add

    _urls = [work.source_url] + [
        m.source_url
        for m in session.exec(
            select(Monitored).where(Monitored.work_id == work_id)
        ).all()
    ]
    file_path = work.file_path
    cover_path = work.cover_path
    converted_path = work.converted_path

    # Заносим в blacklist в рамках той же транзакции (без промежуточного commit)
    _bl_add(session, title=work.title, author=work.author, urls=_urls, commit=False, owner=user)

    # Удаляем строки из всех дочерних таблиц с FK на work.id в одной транзакции
    for child_cls in CHILD_MODELS:
        for row in session.exec(
            select(child_cls).where(child_cls.work_id == work_id)
        ).all():
            session.delete(row)

    session.flush()  # дочерние строки удаляем до ON DELETE CASCADE книги
    group_id = work.edition_group_id
    session.delete(work)
    # Книга была изданием в группе: оставшееся одно издание — уже не группа.
    if group_id:
        from .editions import dissolve_if_single

        session.flush()
        dissolve_if_single(session, group_id)
    try:
        session.commit()
    except Exception:
        session.rollback()
        log.exception("Не удалось удалить книгу %s из БД", work_id)
        raise

    # Файлы общие по SHA-1 (serg/tasks#3615): удаляем, только если ни одна
    # другая книга (в т.ч. другого пользователя) на них не ссылается.
    for path_str, desc in (
        (file_path, "файл книги"),
        (cover_path, "файл обложки"),
        (converted_path, "конвертированный файл"),
    ):
        remove_unreferenced(session, path_str, desc, work_id)

    return {"ok": True}
