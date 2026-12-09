"""Точка входа FastAPI: инициализация БД, роутеры API, раздача фронтенда.

Запуск (из корня репозитория):
    uvicorn backend.app.main:app --reload --port 8123
"""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from . import ingestjob, scheduler
from .auth import calibre_allowed, current_user, is_owner, warn_dev_user_in_prod
from .config import FRONTEND_DIR
from .db.session import init_db
from .routers import article, accounts, bookmarks, calibre, convert, editions, highlights, ingest, library, progress, reader, readera, tags, translate, tts


def _setup_logging() -> None:
    """Привязать логгеры приложения к stdout — иначе их не видно НИГДЕ.

    uvicorn настраивает ТОЛЬКО свои логгеры; root остаётся без хендлеров, и всё,
    что пишет `logging.getLogger("reader.*")`, уходит в никуда (INFO — точно;
    WARNING попадал в lastResort без имени логгера и времени). Проверено
    2026-09-01: за три дня в journal ноль записей от reader.monitor / reader.chain,
    включая ошибки докачки. См. spec.reader.update-pipeline: отказ обязан быть виден.
    """
    log = logging.getLogger("reader")
    if log.handlers:  # идемпотентность: --reload и тесты зовут lifespan повторно
        return
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    _setup_logging()
    warn_dev_user_in_prod()
    init_db()
    # Очередь скачиваний в БД: сперва вернуть свои задания, прерванные крэшем,
    # потом поднять воркеры (serg/tasks#892).
    ingestjob.recover_on_startup()
    ingestjob.start_workers()
    scheduler.start()
    yield
    ingestjob.stop_workers(mark=True)
    scheduler.shutdown()


app = FastAPI(title="Reader — фанфики и Calibre", lifespan=lifespan)


# UI-ассеты (включая модули PDF и манифесты) — always-revalidate. StaticFiles не слал Cache-Control,
# и мобильные браузеры кешировали старые css/js эвристически (правки не доезжали).
# no-cache = браузер обязан ревалидировать по ETag (быстрый 304, но всегда свежий).
@app.middleware("http")
async def _no_cache_ui(request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.endswith((
        ".html", ".js", ".mjs", ".css", ".json", ".webmanifest",
        ".svg", ".png", ".ico", ".woff", ".woff2",
    )):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp

# Каждый роутер API — только с пользователем (X-Reader-User, serg/tasks#3615):
# без него 401. Проверка «чья книга» — внутри обработчиков (auth.owned_work).
_USER = [Depends(current_user)]
for _r in (library, reader, convert, progress, bookmarks, highlights, ingest, calibre,
           readera, accounts, tts, article, translate, editions, tags):
    app.include_router(_r.router, dependencies=_USER)


@app.get("/api/me")
def me(user: str = Depends(current_user)) -> dict:
    """Кто вошёл: фронт по is_owner прячет разделы владельца и чистит кэши
    при смене пользователя в том же браузере."""
    return {"email": user, "is_owner": is_owner(user), "calibre": calibre_allowed(user)}


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/shell-assets")
def shell_assets() -> dict:
    """Список файлов оболочки для офлайн-кэша service worker.

    Раньше этот список жил РУКАМИ в sw.js, и его забывали пополнять: новый
    ES-модуль появлялся, в PRECACHE не попадал, и без сети недостающий импорт
    ронял загрузку целиком. Вендорных модулей там не было вовсе — а
    `js/app.js` импортирует `vendor/foliate-js/view.js` первой строкой, так что
    офлайн-старт не поднимался никогда. Теперь список считает сервер обходом
    каталога: забыть строку больше негде.

    Отдаём только то, без чего оболочка не стартует: разметку, стили, иконки и
    ВСЕ .js. Тяжёлый pdfjs (`.mjs`, ~10 МБ вместе с картами) сюда не попадает
    намеренно — PDF читалка отдаёт конвертированным в EPUB, а тащить это в
    офлайн-кэш телефона незачем.
    """
    if not FRONTEND_DIR.exists():
        return {"assets": []}
    keep_suffix = {".js", ".css", ".svg", ".webmanifest"}
    assets = ["/", "/index.html"]
    for path in sorted(FRONTEND_DIR.rglob("*")):
        if not path.is_file() or path.suffix not in keep_suffix:
            continue
        rel = path.relative_to(FRONTEND_DIR).as_posix()
        # sw.js кэшировать самому себе незачем; служебные пробники — тем более.
        if rel == "sw.js" or path.name.startswith("_"):
            continue
        assets.append("/" + rel)
    return {"assets": assets}


# Раздача SPA-фронтенда (foliate-js + UI темы ReadEra). Должна идти последней,
# чтобы не перехватывать /api/*. html=True сама отдаёт index.html на корень "/",
# а no-cache для "/" ставит middleware _no_cache_ui выше — отдельный роут не нужен.
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
