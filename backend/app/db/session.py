"""Инициализация БД и выдача сессий."""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from ..config import DB_URL, ensure_dirs

_IS_SQLITE = DB_URL.startswith("sqlite")

if _IS_SQLITE:
    # check_same_thread=False — FastAPI/uvicorn могут дёргать из разных потоков;
    # для SQLite это безопасно при коротких сессиях.
    engine = create_engine(
        DB_URL, echo=False, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
        """WAL + busy_timeout: параллельные чтения/записи не дают 'database is
        locked' (мониторинг с докачкой работает долго, а фронт параллельно
        опрашивает API)."""
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()
else:
    # Postgres (mesh-postgres): pool_pre_ping отбраковывает мёртвые соединения
    # (докачки держат сессию долго; сервер мог закрыть idle-коннект).
    # Пул увеличен: при открытии библиотеки фронт шлёт десятки параллельных
    # запросов /cover — дефолт (5+10) исчерпывался и /file (открытие книги)
    # висел 30с в очереди за коннектом → "пусто, срабатывает со второй попытки".
    # 20+40=60 даёт запас; pool_recycle сбрасывает залежавшиеся коннекты.
    engine = create_engine(
        DB_URL,
        echo=False,
        pool_pre_ping=True,
        pool_size=20,
        max_overflow=40,
        pool_timeout=30,
        pool_recycle=1800,
    )


def init_db() -> None:
    """Создать каталоги и таблицы. Импорт моделей обязателен до create_all."""
    ensure_dirs()
    from . import models  # noqa: F401  (регистрирует таблицы в метаданных)

    SQLModel.metadata.create_all(engine)
    added = _migrate_add_columns()
    _ensure_edition_index()
    _backfill_content_updated_at()
    if ("progress", "finished_at") in added:
        _backfill_finished()
    migrate_owner()
    from ..auth import owner_email
    from ..tagging.store import sync_vocab

    with Session(engine) as session:
        sync_vocab(session, owner_email())
        session.commit()


def _migrate_add_columns() -> set[tuple[str, str]]:
    """Лёгкая авто-миграция: create_all не добавляет колонки в уже существующие
    таблицы, поэтому для новых полей моделей досоздаём их через ALTER TABLE.
    Возвращает добавленные (таблица, колонка) — по ним запускаются разовые бэкфиллы."""
    from sqlalchemy import inspect, text

    added: set[tuple[str, str]] = set()
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue  # только что создана create_all — колонки полные
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(engine.dialect)
                default = ""
                if (
                    col.default is not None
                    and getattr(col.default, "arg", None) is not None
                    and not callable(col.default.arg)
                ):
                    val = col.default.arg
                    default = (
                        f" DEFAULT {val!r}"
                        if isinstance(val, str)
                        else f" DEFAULT {val}"
                    )
                conn.execute(
                    text(
                        f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}{default}'
                    )
                )
                added.add((table.name, col.name))
    return added


def _ensure_edition_index() -> None:
    """Индекс work.edition_group_id для уже существующей таблицы work.

    create_all заводит индексы только у таблиц, которые создаёт сам, а ALTER
    из _migrate_add_columns добавляет одну колонку. Индекс ставим точечно, а не
    «все недостающие разом»: среди старых есть уникальные, и их внезапное
    создание на живых данных могло бы уронить старт сервиса (serg/tasks#3240).
    """
    from .models import Work

    for idx in Work.__table__.indexes:
        if idx.name == "ix_work_edition_group_id":
            idx.create(bind=engine, checkfirst=True)
            return
    # Индекса с таким именем нет в модели — значит, его переименовали; молча
    # пропустить нельзя, иначе группа изданий читалась бы полным перебором.
    import logging

    logging.getLogger("reader.db").warning(
        "индекс work.edition_group_id не найден в модели — миграция индекса пропущена"
    )


def _backfill_finished() -> None:
    """Разово, в момент появления Progress.finished_at: перенести «дочитано» со
    старого признака. Раньше дочитанность выводилась из доли (порог по главам),
    и он врал на середине последней главы. Переносим только честный финал —
    ratio ≥ 0.999 (foliate на последней странице даёт 0.9999…), остальное
    станет «прочитано», когда человек реально дойдёт до последней страницы."""
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE progress SET finished_at = last_read_time, "
                "finished_chapters = CASE WHEN chapters_at_read > 0 THEN chapters_at_read "
                "ELSE COALESCE((SELECT chapters_count FROM work WHERE work.id = progress.work_id), 0) END "
                "WHERE finished_at IS NULL AND ratio >= 0.999"
            )
        )


def _backfill_content_updated_at() -> None:
    """Заполнить content_updated_at там, где его ещё нет.

    Поле появилось позже книг, поэтому у старых записей оно пустое. Честный
    источник даты изменения содержимого — mtime самого файла книги: его пишет
    та же докачка. Где файла нет — берём created_at, чтобы карточка не осталась
    вовсе без даты. Разово: следующий старт уже никого не найдёт.
    """
    from pathlib import Path
    from sqlalchemy import text
    from datetime import datetime, timezone

    with engine.begin() as conn:
        rows = conn.execute(
            text(
                'SELECT id, file_path, created_at FROM work '
                "WHERE content_updated_at IS NULL"
            )
        ).fetchall()
        for work_id, file_path, created_at in rows:
            stamp = None
            try:
                if file_path:
                    p = Path(file_path)
                    if p.exists():
                        stamp = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
            except OSError:
                stamp = None
            stamp = stamp or created_at
            if stamp is None:
                continue
            conn.execute(
                text("UPDATE work SET content_updated_at = :ts WHERE id = :id"),
                {"ts": stamp, "id": work_id},
            )


# ---------------------------------------------------------------------------
# Владелец строк (serg/tasks#3615)
# ---------------------------------------------------------------------------


def migrate_owner(bind=None) -> dict:
    """Разделение данных по пользователям — идемпотентно, на каждом старте.

    1. Строки без владельца (всё, что было до разделения) → READER_OWNER_EMAIL.
    2. Индексы owner у уже существующих таблиц (create_all их не досоздаёт).
    3. Tag: UNIQUE(name) → UNIQUE(owner, name) — у каждого пользователя свой
       словарь. В SQLite уникальность из CREATE TABLE не снимается, поэтому
       таблица пересобирается; в Postgres снимается constraint.
    4. ingest_job: уникальный «один активный запрос» → «один активный запрос
       пользователя».
    Возвращает, что было сделано (для тестов и журнала).
    """
    import logging

    from sqlalchemy import inspect, text

    from ..auth import owner_email
    from .models import OWNED_MODELS, IngestJob, Tag

    bind = bind or engine
    log = logging.getLogger("reader.db")
    owner = owner_email()
    done: dict = {"backfilled": {}, "tag_rebuilt": False, "ingest_index": False}

    # 1. backfill
    with bind.begin() as conn:
        for model in OWNED_MODELS:
            table = model.__tablename__
            n = conn.execute(
                text(f'SELECT COUNT(*) FROM "{table}" WHERE owner IS NULL OR owner = \'\'')
            ).scalar_one()
            if not n:
                continue
            if not owner:
                # Без владельца строки стали бы ничьими: никто их не увидит, и это
                # выглядело бы как пропажа библиотеки. Лучше не стартовать.
                raise RuntimeError(
                    f"READER_OWNER_EMAIL не задан, а в {table} {n} строк без "
                    "владельца — некому их отдать"
                )
            conn.execute(
                text(f'UPDATE "{table}" SET owner = :o WHERE owner IS NULL OR owner = \'\''),
                {"o": owner},
            )
            done["backfilled"][table] = n
            log.warning("миграция владельца: %s строк %s → %s", n, table, owner)

    # 2. индексы owner
    for model in OWNED_MODELS:
        for idx in model.__table__.indexes:
            if list(idx.columns.keys()) == ["owner"]:
                idx.create(bind=bind, checkfirst=True)

    # 3. Tag: уникальность имени — в паре с владельцем
    insp = inspect(bind)
    name_unique = [
        u for u in insp.get_unique_constraints("tag") if u.get("column_names") == ["name"]
    ]
    name_unique_idx = [
        i for i in insp.get_indexes("tag")
        if i.get("unique") and i.get("column_names") == ["name"]
    ]
    if name_unique or name_unique_idx:
        if bind.dialect.name == "sqlite":
            _rebuild_sqlite_tag(bind)
        else:
            with bind.begin() as conn:
                for u in name_unique:
                    conn.execute(text(f'ALTER TABLE tag DROP CONSTRAINT "{u["name"]}"'))
                for i in name_unique_idx:
                    conn.execute(text(f'DROP INDEX IF EXISTS "{i["name"]}"'))
        done["tag_rebuilt"] = True
        log.warning("миграция владельца: tag UNIQUE(name) → UNIQUE(owner, name)")
    for idx in Tag.__table__.indexes:
        idx.create(bind=bind, checkfirst=True)

    # 4. ingest_job: старый глобальный уникальный индекс по query
    old = [i for i in inspect(bind).get_indexes("ingest_job")
           if i["name"] == "ux_ingest_job_active_query"]
    if old:
        with bind.begin() as conn:
            conn.execute(text('DROP INDEX IF EXISTS "ux_ingest_job_active_query"'))
        done["ingest_index"] = True
        log.warning("миграция владельца: ux_ingest_job_active_query → (owner, query)")
    for idx in IngestJob.__table__.indexes:
        idx.create(bind=bind, checkfirst=True)
    return done


def _rebuild_sqlite_tag(bind) -> None:
    """Пересобрать таблицу tag в SQLite по текущей модели (без UNIQUE(name)).

    Процедура из документации SQLite («12 шагов»): внешние ключи выключаются на
    время пересборки (на них ссылаются worktag.tag_id и сам tag.merged_into),
    новая таблица заводится под временным именем, данные копируются, старая
    удаляется, новая переименовывается. После — PRAGMA foreign_key_check: битая
    ссылка роняет старт, а не прячется.
    """
    from sqlalchemy import inspect
    from sqlalchemy.schema import CreateTable

    from .models import Tag

    ddl = str(CreateTable(Tag.__table__).compile(bind)).strip()
    marker = "CREATE TABLE tag ("
    if marker not in ddl:
        raise RuntimeError(f"неожиданный DDL таблицы tag: {ddl[:80]}")
    ddl = ddl.replace(marker, "CREATE TABLE tag__new (", 1)
    have = {c["name"] for c in inspect(bind).get_columns("tag")}
    cols = ", ".join(f'"{c.name}"' for c in Tag.__table__.columns if c.name in have)
    raw = bind.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("PRAGMA foreign_keys=OFF")  # вне транзакции, иначе no-op
        try:
            cur.execute("BEGIN")
            cur.execute("DROP TABLE IF EXISTS tag__new")
            cur.execute(ddl)
            cur.execute(f"INSERT INTO tag__new ({cols}) SELECT {cols} FROM tag")
            cur.execute("DROP TABLE tag")
            cur.execute("ALTER TABLE tag__new RENAME TO tag")
            broken = cur.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise RuntimeError(f"после пересборки tag битые внешние ключи: {broken[:5]}")
            cur.execute("COMMIT")
        except BaseException:
            cur.execute("ROLLBACK")
            raise
        finally:
            cur.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()


def get_session() -> Iterator[Session]:
    """Зависимость FastAPI: сессия на запрос."""
    with Session(engine) as session:
        yield session
