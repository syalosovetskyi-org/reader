"""Роутер чтения: отдаёт файл книги для рендера во foliate-js на клиенте."""

from __future__ import annotations

import concurrent.futures
import logging
import threading
from functools import lru_cache
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlmodel import Session

from .. import booktoc, chapterdates, config, covers, imagegen, manual_cover
from ..auth import as_user, owned_work, request_user
from ..db.models import Work
from ..db.session import get_session
from ..ratelimit import guest_limit

router = APIRouter(prefix="/api/reader", tags=["reader"])


def _ensure_owned(work_id: int, user: str, detail: str = "книги нет") -> None:
    """Книга пользователя, иначе 404 (serg/tasks#3615). Файлы на диске общие
    (по SHA-1), поэтому доступ к файлу, обложке, пакету текста и превью — только
    через книгу вошедшего пользователя. Своя короткая сессия: обработчики ниже
    держат коннект БД минимально (см. get_book_file)."""
    from ..db.session import engine

    with Session(engine) as session:
        owned_work(session, work_id, user, detail)

log = logging.getLogger("reader.cover")

_MEDIA = {
    "epub": "application/epub+zip",
    "fb2": "application/x-fictionbook+xml",
    "pdf": "application/pdf",
}

# Дедуп одновременной генерации одной и той же обложки (несколько <img> одной
# книги на странице / параллельные вкладки не должны плодить генерации).
_gen_locks: dict[int, threading.Lock] = {}
_gen_registry_lock = threading.Lock()

# ВАЖНО: генерация НЕ должна блокировать отдачу обложек. Ленивую генерацию
# уводим в фоновый пул (макс 2 разом), чтобы медленный Pollinations (1-120с) не
# забивал потоки uvicorn — иначе даже книги с готовой обложкой висят. Запрос
# /cover отдаёт готовое мгновенно либо 404 (фолбэк-текст), а обложка появляется
# на следующем заходе.
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="covergen"
)
_inflight: set[int] = set()
_inflight_lock = threading.Lock()


def _lock_for(work_id: int) -> threading.Lock:
    with _gen_registry_lock:
        lk = _gen_locks.get(work_id)
        if lk is None:
            lk = _gen_locks[work_id] = threading.Lock()
        return lk


def _bg_generate(work_id: int) -> None:
    """Фоновая ленивая генерация (в пуле): своя сессия, снимает in-flight флаг."""
    try:
        from ..db.session import engine

        with Session(engine) as session:
            # Пул без контекста запроса — от имени владельца книги (#3615).
            w = session.get(Work, work_id)
            with as_user(w.owner if w else None):
                _generate_and_persist(work_id, session, force=False)
    except Exception as e:  # noqa: BLE001
        log.warning("Фоновая генерация обложки work=%s упала: %s", work_id, e)
    finally:
        with _inflight_lock:
            _inflight.discard(work_id)


def _schedule_generation(work: Work) -> None:
    """Поставить ленивую генерацию в фоновую очередь (с дедупом)."""
    if not (
        config.IMAGE_GEN_ENABLED and work.title and work.cover_source != "gen_failed"
    ):
        return
    with _inflight_lock:
        if work.id in _inflight:
            return
        _inflight.add(work.id)
    _EXECUTOR.submit(_bg_generate, work.id)


def _schedule_generation_by_id(work_id: int) -> None:
    """Как _schedule_generation, но по id — короткой сессией (коннект БД не
    держится дольше чтения флагов)."""
    from ..db.session import engine

    with Session(engine) as s:
        work = s.get(Work, work_id)
        if work:
            _schedule_generation(work)


def _usable_cover(work: Work) -> Path | None:
    """Сохранённая обложка, если она вообще похожа на обложку.

    Мусор (баннер/логотип/плейсхолдер сайта) отбраковываем: иначе он навсегда
    занимает место настоящей обложки — ветки «взять из Calibre» и «перекачать
    с источника» ниже просто не выполняются (был живой случай: PNG 122x41).
    """
    if work and work.cover_path:
        p = Path(work.cover_path)
        if p.exists():
            # Выбор человека критерию «баннер» не подлежит: широкая картинка,
            # которую он загрузил сам, иначе отвечала бы 404. Границы задаёт
            # приём файла (manual_cover.inspect_image), а не показ.
            if work.cover_source == "manual":
                return p
            try:
                if covers.is_generic_cover(p.read_bytes(), check_aspect=True):
                    return None
            except OSError:
                return None
            return p
    return None


def _try_real_cover(work: Work) -> tuple[Path | None, str]:
    """Найти НАСТОЯЩУЮ обложку книги (встроенную в файл или с сайта-источника/
    зеркал) — прежде чем прибегать к ИИ-генерации. Возвращает (путь, источник).

    Предпочитаем оригинал сгенерированному: при импорте источник мог быть под
    защитой/таймаутом, и книга ушла в ИИ. Здесь пробуем ещё раз, в т.ч. зеркала
    на других сайтах (у книги обложка бывает только на одном из них)."""
    if work.file_path and Path(work.file_path).exists():
        c = covers.extract_cover(work.file_path, work.file_format, work.sha1)
        if c:
            return c, "embedded"
    if work.source_url:
        # Файл — свой у книги (cover_key), не общий <sha1> (serg/tasks#3615).
        c = covers.fetch_source_cover(
            work.source_url, covers.cover_key(work), work.title, work.author
        )
        if c:
            return c, "source"
    # PDF-книга (обычно из Calibre) без сохранённой обложки: рендерим первую
    # страницу — у технических книг (Packt/O'Reilly) это и есть обложка.
    if work.file_format == "pdf":
        pdf = work.file_path
        if not (pdf and Path(pdf).exists()):
            try:
                from ...calibre import sync as _csync

                pdf = _csync.ensure_cached(work.id)
            except Exception:  # noqa: BLE001
                pdf = None
        if pdf and Path(pdf).exists():
            c = covers.extract_pdf_cover(pdf, covers.cover_key(work))
            if c:
                return c, "pdf"
    return None, ""


def _meta_of(work: Work) -> dict:
    return {
        "title": work.title,
        "author": work.author,
        "genres": work.genres,
        "description": work.description,
        "fandom": work.fandom,
        "rating": work.rating,
        "cover_brief": work.cover_brief,
    }


def _ensure_brief(work: Work) -> None:
    """Заполнить work.cover_brief через Ollama, если ещё пусто (кеш)."""
    if config.BRIEF_ENABLED and not (work.cover_brief or "").strip():
        brief = imagegen.summarize(_meta_of(work))
        if brief:
            work.cover_brief = brief


def _generate_and_persist(
    work_id: int, session: Session, *, force: bool, provider: str | None = None
) -> Path | None:
    """Сгенерировать обложку ИИ под локом и записать результат в БД."""
    lk = _lock_for(work_id)
    with lk:
        work = session.get(Work, work_id)
        if not work:
            return None
        existing = _usable_cover(work)  # другой поток мог успеть, пока ждали лок
        if existing and not force:
            return existing
        # Оригинал важнее генерации: перед ИИ ещё раз пробуем настоящую обложку
        # (встроенную + зеркала на других сайтах). ИИ — только если её нигде нет.
        if not force:
            real, real_src = _try_real_cover(work)
            if real:
                work.cover_path = str(real)
                work.cover_source = real_src
                session.add(work)
                session.commit()
                return real
        _ensure_brief(work)  # арт-бриф (Ollama) → в промпт; кешируется в work
        salt = (
            f"-{int(threading.current_thread().ident or 0) & 0xFFFF}" if force else ""
        )
        try:
            path = covers.generate_cover(
                _meta_of(work), work.sha1, salt=salt, provider=provider,
                key=covers.cover_key(work),
            )
        except Exception as e:  # noqa: BLE001
            log.warning("Генерация обложки work=%s упала: %s", work_id, e)
            path = None
        if path:
            work.cover_path = str(path)
            work.cover_source = "generated"
        else:
            work.cover_source = "gen_failed"
        session.add(work)
        session.commit()
        return path


def _file_etag(path: Path) -> str:
    """ETag ровно по формуле Starlette (md5 от "mtime-size").

    Свой вариант вычисления был бы хуже совместимого: ответ 200 объявляет ETag,
    посчитанный Starlette, и если 304 отдавать по другому правилу, браузер начнёт
    получать противоречивые валидаторы на один и тот же файл.
    """
    import hashlib

    st = path.stat()
    base = f"{st.st_mtime}-{st.st_size}"
    return f'"{hashlib.md5(base.encode(), usedforsecurity=False).hexdigest()}"'


@lru_cache(maxsize=128)
def _file_sha1(path: str, mtime_ns: int, size: int) -> str:
    """Хеш старого/конвертированного файла считаем один раз на редакцию."""
    from ..storage import sha1_of_file

    return sha1_of_file(Path(path))


def _path_sha1(path: Path) -> str:
    import re

    if re.fullmatch(r"[0-9a-fA-F]{40}", path.stem):
        return path.stem.lower()
    stat = path.stat()
    return _file_sha1(str(path), stat.st_mtime_ns, stat.st_size)


def _not_modified(request, path: Path, fmt: str) -> Response | None:
    """304 без тела, если у клиента уже лежит эта же версия файла.

    Книга — самый тяжёлый ответ сервиса (до 39 МБ), и при открытии она ехала
    заново каждый раз. Здесь же решается свежесть: дорос фанфик новыми главами —
    поменялись mtime/size, ETag другой, совпадения нет, приедет новая версия.
    """
    inm = request.headers.get("if-none-match")
    if not inm:
        return None
    etag = _file_etag(path)
    if etag not in {t.strip() for t in inm.split(",")}:
        return None
    return Response(
        status_code=304,
        headers={"ETag": etag, "Cache-Control": "no-cache", "X-Book-Format": fmt or ""},
    )


def _serve(path: Path, sha1: str) -> FileResponse:
    mtime = int(path.stat().st_mtime)
    resp = FileResponse(path)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["ETag"] = f'"{sha1}-{mtime}"'
    return resp


# Превью обложек. Оригиналы весят в среднем 169 КБ (максимум 3.5 МБ, 1920×2880),
# а рисуются в ячейку ~160×240 px — на библиотеку это давало 95.7% веса страницы
# и мобильный LCP 7.1 с. Отдаём уменьшенный WEBP, оригинал остаётся нетронутым.
_THUMB_WIDTHS = (320, 640)  # 1x/2x для мобильной и десктопной сетки
_THUMB_DIR_NAME = "_thumbs"


def _thumb(src: Path, width: int) -> Path | None:
    """Кэшированное превью ширины `width` или None — тогда отдаётся оригинал.

    Ширина берётся только из белого списка: иначе произвольный ?w= позволил бы
    забить диск бесконечными вариантами одной картинки. Имя кэша включает mtime
    оригинала, поэтому обновлённая обложка сама получает новый файл, а старые
    варианты того же размера подчищаются.
    """
    if width not in _THUMB_WIDTHS:
        return None
    try:
        mtime = int(src.stat().st_mtime)
        out_dir = src.parent / _THUMB_DIR_NAME
        out = out_dir / f"{src.stem}_{width}_{mtime}.webp"
        if out.exists():
            return out

        from PIL import Image

        with Image.open(src) as im:
            if im.width <= width:
                return None  # оригинал и так не больше запрошенного
            height = round(im.height * width / im.width)
            im = im.convert("RGB").resize((width, height), Image.LANCZOS)
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp")
            im.save(tmp, "WEBP", quality=82, method=4)
            tmp.replace(out)  # атомарно: параллельный запрос не увидит огрызок

        for stale in out_dir.glob(f"{src.stem}_{width}_*.webp"):
            if stale != out:
                stale.unlink(missing_ok=True)
        return out
    except Exception:  # noqa: BLE001 — превью не должно ронять отдачу обложки
        return None


def _pdf_revision(work_id: int, sha1: str, *, with_position: bool = False) -> tuple[Path, str, float]:
    from sqlmodel import select

    from ..db.models import Progress
    from ..db.session import engine

    ratio = 0.0
    with Session(engine) as session:
        work = owned_work(session, work_id, request_user(), "книга не найдена")
        if work.file_format != "pdf":
            raise HTTPException(400, "страницы доступны только для PDF")
        path = Path(work.file_path) if work.file_path else None
        calibre = work.site == "calibre"
        if with_position:
            ratio = session.exec(select(Progress.ratio).where(Progress.work_id == work_id)).first() or 0
    if not path and calibre:
        from ...calibre import sync

        path = sync.ensure_cached(work_id)
    if not path or not path.is_file():
        raise HTTPException(410, "файл книги отсутствует на диске")
    revision = _path_sha1(path)
    if sha1 and sha1 != revision:
        raise HTTPException(409, "PDF изменился")
    return path, revision, ratio


def _page_headers(revision: str, pinned: bool, part: str) -> dict:
    # URL без sha1 может указывать на другую редакцию при следующем открытии.
    return {"ETag": f'"pdf-pages-v1-{revision}-{part}"', "X-Book-SHA1": revision,
            "Cache-Control": "private, max-age=31536000, immutable" if pinned else "private, no-cache"}


@router.get("/{work_id}/pdf-pages")
def get_pdf_pages(request: Request, work_id: int, sha1: str = ""):
    from .. import pdf_pages

    path, revision, ratio = _pdf_revision(work_id, sha1, with_position=True)
    result = pdf_pages.ensure(path, revision, ratio)
    if result["status"] != "ready":
        return JSONResponse(result, headers={"Cache-Control": "no-store",
                                             "Retry-After": "3" if result["status"] == "pending" else "300"})
    headers = _page_headers(revision, bool(sha1), "metadata")
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return JSONResponse(result, headers=headers)


@router.get("/{work_id}/pdf-page/{n}.jpg")
def get_pdf_preview(request: Request, work_id: int, n: int, sha1: str = ""):
    from .. import pdf_pages, pdf_previews

    path, revision, _ = _pdf_revision(work_id, sha1)
    folder = pdf_pages.directory(revision)
    if n < 1 or not (folder / f"{n}.pdf").is_file():
        raise HTTPException(404, "страница не найдена")
    status = pdf_previews.status(folder, n)
    if status != "ready":
        # После рестарта pages.json может уже лежать в HTTP-кэше клиента.
        if status == "pending":
            pdf_pages.ensure(path, revision)
        return JSONResponse({"status": status, "page": n}, status_code=202 if status == "pending" else 503,
                            headers={"Cache-Control": "no-store"})
    headers = _page_headers(revision, bool(sha1), f"{n}.jpg")
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return FileResponse(folder / f"{n}.jpg", media_type="image/jpeg", headers=headers)


@router.get("/{work_id}/pdf-page/{n}")
def get_pdf_page(request: Request, work_id: int, n: int, sha1: str = ""):
    """Номера страниц от единицы, как у qpdf."""
    from .. import pdf_pages

    _, revision, _ = _pdf_revision(work_id, sha1)
    page = pdf_pages.directory(revision) / f"{n}.pdf"
    if n < 1 or not page.is_file():
        raise HTTPException(404, "страница не найдена")
    headers = _page_headers(revision, bool(sha1), str(n))
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return FileResponse(page, media_type=_MEDIA["pdf"], headers=headers)


@router.get("/{work_id}/pdf-crop")
def get_pdf_crop(
    request: Request, work_id: int, session: Session = Depends(get_session),
):
    user = request_user()
    from fastapi.responses import JSONResponse

    from .. import pdf_crop

    work = owned_work(session, work_id, user, "книга не найдена")
    if work.file_format != "pdf" or not work.file_path:
        raise HTTPException(400, "обрезка доступна только для PDF")
    path = Path(work.file_path)
    if not path.exists():
        raise HTTPException(410, "файл книги отсутствует на диске")
    sha1 = work.sha1 or _path_sha1(path)
    result = pdf_crop.ensure(path, sha1)
    if result["status"] == "pending":
        return JSONResponse(result, headers={"Cache-Control": "no-store", "Retry-After": "3"})
    etag = f'"pdf-crop-v1-{sha1}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "X-Book-SHA1": sha1}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(result, headers=headers)


@router.head("/{work_id}/file")
@router.get("/{work_id}/file")
def get_book_file(
    request: Request, work_id: int, original: bool = False, fmt: str = "",
) -> Response:
    """Бинарь книги (EPUB/FB2). foliate-js грузит и рендерит его на клиенте.

    У PDF есть EPUB-версия (convert.py) — отдаём её: перетекающий текст вместо
    картинок-страниц. original=1 — принудительно оригинал (скачивание, сверка
    с вёрсткой). Фактический формат — в заголовке X-Book-Format (фронт по нему
    именует файл для foliate-js, иначе EPUB уедет в pdf.js).

    Коннект БД держится только на чтение метаданных; сама докачка из Calibre
    (до 180с) идёт БЕЗ занятого коннекта — иначе параллельные открытия забивали
    пул и книга «висла, срабатывала со второй попытки»."""
    user = request_user()
    from ..db.session import engine

    original = original or bool(fmt and fmt != "epub")
    with Session(engine) as session:
        work = owned_work(session, work_id, user, "книги нет")
        is_calibre_link = work.site == "calibre" and not work.file_path
        file_path = work.file_path
        file_format = work.file_format
        sha1 = work.sha1 or ""
        converted = work.converted_path if work.converted_status == "ready" else ""

    # EPUB-версия готова — отдаём её (оригинал остаётся доступен по original=1).
    if converted and not original:
        cpath = Path(converted)
        if cpath.exists():
            converted_sha1 = _path_sha1(cpath)
            fresh = _not_modified(request, cpath, "epub")
            if fresh is not None:
                fresh.headers["X-Book-SHA1"] = converted_sha1
                fresh.headers["X-Book-Rev"] = converted_sha1
                return fresh
            resp = FileResponse(
                cpath, media_type=_MEDIA["epub"], filename=cpath.name
            )
            # См. комментарий ниже: no-cache = «храни, но валидируй», а не «не храни».
            resp.headers["Cache-Control"] = "no-cache"
            resp.headers["X-Book-Format"] = "epub"
            resp.headers["X-Book-SHA1"] = converted_sha1
            resp.headers["X-Book-Rev"] = converted_sha1
            return resp

    if is_calibre_link:
        # Книга-ссылка: тянем файл из Calibre по требованию в вытесняемый кэш.
        from ...calibre import sync as csync

        path = csync.ensure_cached(work_id)
        if not path:
            raise HTTPException(502, "не удалось получить файл из Calibre")
    else:
        if not file_path:
            raise HTTPException(404, "файл книги не найден")
        path = Path(file_path)
        if not path.exists():
            raise HTTPException(410, "файл книги отсутствует на диске")
    # Старые записи и ссылки Calibre могут ещё не иметь SHA-1 в Work.
    sha1 = _path_sha1(path)
    if file_format == "pdf":
        from ..pdf_crop import ensure

        ensure(path, sha1)
    media = _MEDIA.get(file_format, "application/octet-stream")
    fresh = _not_modified(request, path, file_format or "")
    if fresh is not None:
        fresh.headers["X-Book-SHA1"] = sha1
        fresh.headers["X-Book-Rev"] = sha1
        return fresh
    resp = FileResponse(path, media_type=media, filename=path.name)
    # Раньше здесь стоял no-store, и книга ехала по сети при КАЖДОМ открытии —
    # на замерах это давало 86% времени до появления текста. no-cache позволяет
    # браузеру хранить файл, но обязывает проверить его перед использованием:
    # FileResponse отдаёт ETag/Last-Modified, значит повторное открытие стоит
    # одного условного запроса и 304 без тела. Книга дорастает новыми главами —
    # меняется файл, меняется ETag, устаревшая версия не отдаётся.
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Book-Format"] = file_format or ""
    resp.headers["X-Book-SHA1"] = sha1
    resp.headers["X-Book-Rev"] = sha1
    return resp


def _book_path(work_id: int, fmt: str = "") -> tuple[Path, str]:
    """Путь к файлу книги и его формат — тот же выбор, что у GET /file.

    EPUB-версия (конвертация PDF) приоритетнее оригинала: читают её, значит и
    оглавление должно быть от неё, иначе номера секций разъедутся с читалкой.
    """
    from ..db.session import engine

    with Session(engine) as session:
        work = session.get(Work, work_id)
        if not work:
            raise HTTPException(404, "книги нет")
        is_calibre_link = work.site == "calibre" and not work.file_path
        file_path = work.file_path
        file_format = (work.file_format or "").lower()
        converted = work.converted_path if work.converted_status == "ready" else ""

    if converted and (not fmt or fmt == "epub"):
        cpath = Path(converted)
        if cpath.exists():
            return cpath, "epub"
    if is_calibre_link:
        from ...calibre import sync as csync

        cached = csync.ensure_cached(work_id)
        if not cached:
            raise HTTPException(502, "не удалось получить файл из Calibre")
        path = Path(cached)
        return path, (path.suffix.lstrip(".").lower() or file_format)
    if not file_path:
        raise HTTPException(404, "файл книги не найден")
    path = Path(file_path)
    if not path.exists():
        raise HTTPException(410, "файл книги отсутствует на диске")
    return path, file_format


def _resume_path(work_id: int, fmt: str) -> Path:
    from ..db.session import engine

    # Не скачиваем исходный PDF/FB2 ради заведомо невозможного превью.
    with Session(engine) as session:
        work = session.get(Work, work_id)
        if not work:
            raise HTTPException(404, "книги нет")
        converted = (work.converted_status == "ready" and work.converted_path
                     and Path(work.converted_path).exists() and (not fmt or fmt == "epub"))
        if work.file_format != "epub" and not converted:
            raise HTTPException(404, "текстовое превью недоступно: готовой EPUB-версии нет")
    path, actual = _book_path(work_id, fmt)
    if actual != "epub":
        raise HTTPException(404, "текстовое превью недоступно: готовой EPUB-версии нет")
    return path


@router.get("/{work_id}/resume-text")
def get_resume_text(
    work_id: int, background_tasks: BackgroundTasks, fmt: str = "",
):
    user = request_user()
    from sqlmodel import select

    from .. import resume_text
    from ..db.models import Progress
    from ..db.session import engine

    try:
        _ensure_owned(work_id, user)
        path = _resume_path(work_id, fmt)
        revision = _path_sha1(path)
        with Session(engine) as session:
            work = session.get(Work, work_id)
            if work.write_status != "wip":
                from .. import text_pack
                if not text_pack.pack_path(work_id, revision).exists():
                    background_tasks.add_task(text_pack.build_background, work_id, revision, path)
            prog = session.exec(select(Progress).where(Progress.work_id == work_id)).first()
            position = {key: getattr(prog, key) for key in (
                "locator", "text_anchor", "chapter", "ratio", "book_rev", "file_format", "saved_at"
            )} if prog else {"locator": "", "text_anchor": "", "chapter": "", "ratio": 0}
        # PDF-CFI относится к оригиналу, при конвертации переносится только доля.
        selection = position
        if position.get("file_format") == "pdf" or (
            position["locator"].startswith("epubcfi(") and "!" not in position["locator"]
        ):
            selection = {"ratio": position["ratio"]}
        sections = resume_text.spine_for(str(path), revision)
        index = resume_text.select_spine(path, sections, selection)
        sizes = [size if linear != "no" else 0 for _, size, linear in sections]
        before = sum(sizes[:index])
        fraction = max(0, min(1, (position["ratio"] * sum(sizes) - before) / (sizes[index] or 1)))
        return JSONResponse(
            content={
                **position, "spine": index, "href": sections[index][0], "sha1": revision,
                "section_fraction": fraction,
                "html": resume_text.section_html(work_id, revision, index, str(path)),
            }, headers={"Cache-Control": "no-store"},
        )
    except HTTPException as e:
        log.warning("resume-text work=%s fmt=%s: %s", work_id, fmt, e.detail)
        raise
    except Exception as e:
        log.warning("resume-text work=%s fmt=%s: %s", work_id, fmt, e, exc_info=True)
        raise HTTPException(422, "не удалось прочитать текстовое превью EPUB") from e


@router.get("/{work_id}/text-pack")
def get_text_pack(
    request: Request, work_id: int, fmt: str = ""
):
    user = request_user()
    from .. import text_pack
    from ..db.session import engine

    try:
        with Session(engine) as session:
            work = owned_work(session, work_id, user, "книги нет")
            if work.write_status == "wip":
                raise HTTPException(404, "книга пишется: поиск по главам")
        path, actual = _book_path(work_id, fmt)
        if actual != "epub":
            raise HTTPException(404, "пакет текста недоступен: готовой EPUB-версии нет")
        revision = _path_sha1(path)
        # Обычно уже собран при resume-text; запрос сразу после открытия может
        # дождаться той же сборки (ensure дедуплицирует по work/SHA-1).
        packed = text_pack.ensure(work_id, revision, path)
        headers = {"ETag": f'"{revision}"',
                   "Cache-Control": "private, max-age=31536000, immutable",
                   "Content-Encoding": "gzip"}
        tags = request.headers.get("if-none-match", "").split(",")
        if any(tag.strip().removeprefix("W/") in {headers["ETag"], "*"} for tag in tags):
            return Response(status_code=304, headers=headers)
        return FileResponse(packed, media_type="application/json", headers=headers)
    except HTTPException as e:
        log.warning("text-pack work=%s fmt=%s: %s", work_id, fmt, e.detail)
        raise
    except Exception as e:
        log.warning("text-pack work=%s fmt=%s: %s", work_id, fmt, e, exc_info=True)
        raise HTTPException(422, "не удалось собрать пакет текста EPUB") from e


@router.get("/{work_id}/asset")
def get_book_asset(
    request: Request, work_id: int, path: str, fmt: str = "", rev: str = "",
):
    user = request_user()
    import mimetypes
    from zipfile import ZipFile

    from ..resume_text import resource_path

    try:
        _ensure_owned(work_id, user)
        book_path = _resume_path(work_id, fmt)
        if rev and rev != _path_sha1(book_path):
            raise HTTPException(409, "файл книги изменился: откройте книгу заново")
        name = resource_path("", path)
        with ZipFile(book_path) as book:
            info = book.getinfo(name)
            # Валидация по записи и редакции файла без чтения всей книги/картинки.
            etag = f'"{book_path.stat().st_mtime_ns}-{info.CRC}-{info.file_size}"'
            headers = {"Cache-Control": "private, max-age=86400", "ETag": etag,
                       "X-Content-Type-Options": "nosniff",
                       "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'"}
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers=headers)
            data = book.read(info)
        return Response(data, media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                        headers=headers)
    except HTTPException as e:
        log.warning("asset work=%s path=%r: %s", work_id, path, e.detail)
        raise
    except (KeyError, ValueError) as e:
        log.warning("asset work=%s path=%r: %s", work_id, path, e)
        raise HTTPException(404, "ресурс EPUB не найден") from e
    except Exception as e:
        log.warning("asset work=%s path=%r: %s", work_id, path, e, exc_info=True)
        raise HTTPException(422, "не удалось прочитать ресурс EPUB") from e


# Сбор дат глав ходит в сеть (страница произведения у источника) и может занять
# десятки секунд. Отдельный однопоточный пул: оглавление должно отдаваться
# сразу, а даты — появляться к следующему открытию книги.
_DATES_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="chapdates"
)


def _attach_dates(work_id: int, items: list[dict]) -> tuple[list[dict], int]:
    """Проставить датам глав место в пунктах оглавления. Возвращает (items, сколько с датой).

    Сопоставляем по ссылке на главу у источника, а при её отсутствии (FB2,
    книги не из сети) — по номеру: в оглавлении EPUB встречаются служебные
    страницы, и позиция в списке не равна номеру главы.
    """
    from ..db.session import engine

    with Session(engine) as session:
        by_url, by_number = chapterdates.dates_for_work(session, work_id)
    if not by_url and not by_number:
        # Поле ставим всегда: отсутствие ключа и «даты нет» — разные вещи
        # для фронта, а разбираться с этим на его стороне незачем.
        for it in items:
            it["date"] = None
        return items, 0

    dated = 0
    # Номер главы у источника считаем по пунктам верхнего уровня, у которых
    # есть свой файл: служебные страницы без ссылки в счёт не идут.
    number = 0
    for it in items:
        url = (it.get("url") or "").strip()
        when = by_url.get(url) if url else None
        if url:
            number += 1
        elif not by_url:
            number += 1
        if when is None and not by_url:
            when = by_number.get(number)
        it["date"] = when.isoformat() if when else None
        if when:
            dated += 1
    return items, dated


def _schedule_dates(work_id: int, owner: str) -> None:
    """Фоново собрать даты глав, чтобы к следующему открытию они были.

    Пул не наследует contextvar запроса — задача идёт явно от имени владельца
    книги (serg/tasks#3615), а не владельца библиотеки по умолчанию."""
    def run() -> None:
        try:
            with as_user(owner):
                chapterdates.fetch_for_work(work_id)
        except Exception:  # noqa: BLE001 — фон: молча падать нельзя
            log.exception("сбор дат глав %s сорвался", work_id)

    _DATES_EXECUTOR.submit(run)


@router.get("/{work_id}/toc")
async def get_toc(
    work_id: int, refresh: bool = False
) -> dict:
    """Оглавление книги для страницы книги (serg/tasks#1077) с датами глав (#1080).

    Разбор файла (zip + XML) блокирующий, а книга бывает толстой — уводим в
    пул, чтобы список глав не занимал поток event loop целиком. Даты берутся из
    таблицы ChapterMeta; если их ещё нет, запускаем сбор в фоне и говорим об
    этом фронту — отдавать оглавление с задержкой на сетевой запрос к сайту
    нельзя.
    """
    user = request_user()
    await run_in_threadpool(_ensure_owned, work_id, user)
    path, fmt = await run_in_threadpool(_book_path, work_id)
    items = await run_in_threadpool(booktoc.toc_for, work_id, path, fmt)
    items, dated = await run_in_threadpool(_attach_dates, work_id, items)

    pending = False
    if (refresh or not dated) and items:
        from ..db.session import engine

        with Session(engine) as session:
            work = session.get(Work, work_id)
            has_source = bool(work and work.source_url)
        if has_source:
            _schedule_dates(work_id, user)
            pending = True

    return {
        "format": fmt,
        "count": len(items),
        "dated": dated,
        # true — даты сейчас собираются, имеет смысл перезапросить оглавление.
        "dates_pending": pending,
        "items": items,
    }


@router.get("/{work_id}/cover")
@router.head("/{work_id}/cover")
def get_cover(work_id: int, w: int = 0) -> FileResponse:
    """Обложка книги. Если её нет — пробуем сгенерировать ИИ (лениво, 1 раз).
    Иначе 404 → фронт рисует текстовую заглушку.

    Коннект БД держится только на чтение метаданных; сетевой запрос обложки из
    Calibre идёт без него (см. get_book_file)."""
    user = request_user()
    from ..db.session import engine

    with Session(engine) as session:
        work = owned_work(session, work_id, user, "книги нет")
        path = _usable_cover(work)
        if path:
            return _serve(_thumb(path, w) or path, work.sha1)
        is_calibre = work.site == "calibre" and bool(work.calibre_id)
        sha_fallback = work.sha1 or (f"cal{work.calibre_id}" if work.calibre_id else "")

    # Книга Calibre: берём настоящую обложку из Calibre по требованию (кешируем).
    if is_calibre:
        from ...calibre import sync as csync

        cpath = csync.ensure_cover(work_id)
        if cpath:
            return _serve(cpath, sha_fallback)

    # Обложки нет — НЕ блокируем запрос генерацией: ставим её в фон (дедуп,
    # gen_failed не повторяем) и сразу отдаём 404 → фронт рисует текст-заглушку.
    # Обложка появится при следующем открытии библиотеки.
    _schedule_generation_by_id(work_id)
    raise HTTPException(404, "обложки нет")


def _store_manual_cover(work_id: int, data: bytes, *, allow_gif: bool = False) -> dict:
    """Проверить картинку и сделать её ручной обложкой книги.

    Порядок важен: файл целиком → строка БД → только потом удаление прежнего
    ручного файла. Любая ошибка до конца оставляет прежнюю обложку нетронутой.
    Под тем же локом, что и генерация: фоновая ИИ-генерация, начатая раньше, не
    сможет дописать свою обложку поверх ручной.
    """
    from ..db.session import engine

    try:
        ext = manual_cover.inspect_image(data, allow_gif=allow_gif)
    except manual_cover.CoverRejected as e:
        raise HTTPException(e.status, e.message) from None
    with _lock_for(work_id), Session(engine) as session:
        work = session.get(Work, work_id)
        if not work:
            raise HTTPException(404, "книги нет")
        old = work.cover_path
        dest = manual_cover.write_manual_file(data, ext, work_id, work.sha1, old)
        # updated_at не трогаем: он задаёт порядок библиотеки (как у скрытия, #923).
        work.cover_path = str(dest)
        work.cover_source = "manual"
        try:
            session.add(work)
            session.commit()
        except BaseException:
            session.rollback()
            if str(dest) != old:  # новый файл без записи в БД — мусор
                dest.unlink(missing_ok=True)
            raise
        # Ручной файл именуется по содержимому: та же картинка у книги другого
        # пользователя — тот же файл. Чужой не удаляем (serg/tasks#3615).
        from sqlmodel import select

        if old and session.exec(
            select(Work.id).where(Work.cover_path == old, Work.id != work_id)
        ).first() is None:
            manual_cover.discard_old(old, dest)
        elif old:
            log.info("обложка %s: прежний файл %s нужен другой книге — не удаляю", work_id, old)
        return {"ok": True, "cover_v": int(dest.stat().st_mtime), "cover_source": "manual"}


@router.post("/{work_id}/cover/upload")
async def upload_cover(
    work_id: int, file: UploadFile = File(...)
) -> dict:
    """Обложка из файла с устройства (кнопка «Загрузить обложку»).

    JPEG/PNG/WebP до 10 МБ, тип определяется по содержимому. Читаем не больше
    лимита + 1 байт: клиенту, приславшему гигабайт, память сервиса не отдаём.
    """
    user = request_user()
    await run_in_threadpool(_ensure_owned, work_id, user)
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(1 << 20):
        size += len(chunk)
        if size > manual_cover.MAX_BYTES:
            raise HTTPException(413, f"файл больше {manual_cover.MAX_BYTES // (1024 * 1024)} МБ")
        chunks.append(chunk)
    return await run_in_threadpool(_store_manual_cover, work_id, b"".join(chunks))


@router.post("/{work_id}/cover/copy-from/{src_id}")
def copy_cover_from(work_id: int, src_id: int) -> dict:
    """Взять обложку другой книги (кнопка «Взять обложку из другой книги»).

    Копируется ФАЙЛ: у книги появляется своя обложка, а исходная книга не меняется.
    Источник должен иметь настоящую обложку — ту же, что показывает /cover.
    """
    user = request_user()
    from ..db.session import engine

    if work_id == src_id:
        raise HTTPException(400, "нельзя взять обложку у самой этой книги")
    with Session(engine) as session:
        owned_work(session, work_id, user, "книги нет")
        # Источник — тоже своя книга: чужая обложка не копируется (и её
        # существование не подтверждается).
        src = owned_work(session, src_id, user, "книга-источник не найдена")
        path = _usable_cover(src)
        is_calibre = src.site == "calibre" and bool(src.calibre_id)
    if not path and is_calibre:
        # Обложка Calibre подтягивается по требованию — как в /cover.
        from ...calibre import sync as csync

        path = csync.ensure_cover(src_id)
    if not path or not Path(path).exists():
        raise HTTPException(409, "у выбранной книги нет обложки")
    try:
        data = Path(path).read_bytes()
    except OSError:
        raise HTTPException(409, "обложку выбранной книги не удалось прочитать") from None
    # GIF у источника бывает (`_img_ext` его знает), и копировать его можно.
    return _store_manual_cover(work_id, data, allow_gif=True)


@router.post("/{work_id}/cover/generate", dependencies=[guest_limit("cover")])
def regenerate_cover(
    work_id: int,
    force: bool = True,
    provider: str | None = None,
    session: Session = Depends(get_session),
) -> dict:
    """Принудительно сгенерировать/переснять обложку ИИ (кнопка на странице
    книги). force=1 игнорит существующую/gen_failed и рисует заново. provider=comfy
    — явно попросить FLUX (если ComfyUI доступен)."""
    user = request_user()
    owned_work(session, work_id, user, "книги нет")
    path = _generate_and_persist(work_id, session, force=force, provider=provider)
    if not path:
        raise HTTPException(502, "не удалось сгенерировать обложку")
    return {
        "ok": True,
        "cover_v": int(path.stat().st_mtime),
        "cover_source": "generated",
    }
