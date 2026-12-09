"""Разделение данных по пользователям (serg/tasks#3615).

Два пользователя через X-Reader-User (его ставит nginx): A — владелец
библиотеки (READER_OWNER_EMAIL), B — второй пользователь. B не видит списков A,
на id A получает 404 (не 403), его записи создаются с его owner; без заголовка —
401; разделы владельца — 403 для B. Отдельно — миграция старой БД без owner.
"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine, inspect
from sqlmodel import Session, select

A = {"X-Reader-User": "Owner@Test.Local"}  # регистр — бэкенд приводит к нижнему
B = {"X-Reader-User": "papa@test.local"}


@pytest.fixture
def mu(client, monkeypatch):
    """Без dev-фолбэка: пользователь — только из заголовка."""
    monkeypatch.delenv("READER_DEV_USER", raising=False)
    return client


def _upload(c, headers, name: str) -> int:
    files = {"file": (f"{name}.epub", f"content-{name}".encode(), "application/epub+zip")}
    r = c.post("/api/library/upload", files=files, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _owner_of(model, row_id):
    from backend.app.db.session import engine

    with Session(engine) as s:
        return s.get(model, row_id).owner


def test_no_header_is_401(mu):
    for path in ("/api/library", "/api/progress", "/api/me", "/api/tags", "/api/monitored"):
        assert mu.get(path).status_code == 401, path
    # Открытые: здоровье и список оболочки для SW.
    assert mu.get("/api/health").status_code == 200


def test_me(mu):
    assert mu.get("/api/me", headers=A).json() == {
        "email": "owner@test.local", "is_owner": True, "calibre": True}
    assert mu.get("/api/me", headers=B).json() == {
        "email": "papa@test.local", "is_owner": False, "calibre": False}


def test_library_separation_and_404(mu):
    from backend.app.db.models import Work

    wa = _upload(mu, A, "mu-a-book")
    wb = _upload(mu, B, "mu-b-book")
    assert _owner_of(Work, wa) == "owner@test.local"
    assert _owner_of(Work, wb) == "papa@test.local"

    ids_b = {w["id"] for w in mu.get("/api/library", headers=B).json()}
    ids_a = {w["id"] for w in mu.get("/api/library", headers=A).json()}
    assert wb in ids_b and wa not in ids_b
    assert wa in ids_a and wb not in ids_a

    assert mu.get(f"/api/library/{wa}", headers=B).status_code == 404
    assert mu.put(f"/api/library/{wa}/identity", json={"title": "x"}, headers=B).status_code == 404
    assert mu.put(f"/api/library/{wa}/hidden", json={"hidden": True}, headers=B).status_code == 404
    assert mu.put(f"/api/library/{wa}/write-status", json={"status": "done"}, headers=B).status_code == 404
    assert mu.delete(f"/api/library/{wa}/update-flag", headers=B).status_code == 404
    assert mu.delete(f"/api/library/{wa}", headers=B).status_code == 404
    # Книга A цела.
    assert mu.get(f"/api/library/{wa}", headers=A).status_code == 200


def test_same_file_uploaded_by_both_is_two_works_and_shared_file_survives(mu):
    files = {"file": ("same.epub", b"identical-bytes-3615", "application/epub+zip")}
    wa = mu.post("/api/library/upload", files=files, headers=A).json()["id"]
    wb = mu.post("/api/library/upload", files=files, headers=B).json()["id"]
    assert wa != wb
    assert mu.delete(f"/api/library/{wb}", headers=B).status_code == 200
    # Файл общий (по sha1): удаление книги B не трогает файл A.
    assert mu.get(f"/api/reader/{wa}/file", headers=A).status_code == 200


def test_progress_bookmarks_highlights(mu):
    from backend.app.db.models import Bookmark, Highlight

    wa = _upload(mu, A, "mu-prog-a")
    assert mu.put(f"/api/progress/{wa}", json={"ratio": 0.3}, headers=A).status_code == 200
    bm = mu.post(f"/api/bookmarks/{wa}", json={"ratio": 0.1}, headers=A).json()
    hl = mu.post(f"/api/highlights/{wa}", json={"locator": "epubcfi(/6/2)", "text": "t"}, headers=A)
    assert hl.status_code == 200, hl.text
    hl = hl.json()

    assert all(p["work_id"] != wa for p in mu.get("/api/progress", headers=B).json())
    assert mu.get(f"/api/progress/{wa}", headers=B).status_code == 404
    assert mu.put(f"/api/progress/{wa}", json={"ratio": 0.9}, headers=B).status_code == 404
    assert mu.put(f"/api/progress/{wa}/finished", json={"finished": True}, headers=B).status_code == 404
    assert mu.get(f"/api/progress/{wa}/history", headers=B).status_code == 404
    assert mu.post(f"/api/progress/{wa}/history", json={"ratio": 0.2}, headers=B).status_code == 404
    assert mu.delete(f"/api/progress/{wa}/history", headers=B).status_code == 404

    # Списки закладок/выделений чужой книги — пусто (как у несуществующей).
    assert mu.get(f"/api/bookmarks/{wa}", headers=B).json() == []
    assert mu.get(f"/api/highlights/{wa}", headers=B).json() == []
    assert mu.post(f"/api/bookmarks/{wa}", json={"ratio": 0.5}, headers=B).status_code == 404
    assert mu.post(f"/api/highlights/{wa}", json={"locator": "x"}, headers=B).status_code == 404
    assert mu.delete(f"/api/bookmarks/id/{bm['id']}", headers=B).status_code == 404
    assert mu.delete(f"/api/highlights/id/{hl['id']}", headers=B).status_code == 404

    from backend.app.db.session import engine

    with Session(engine) as s:
        assert s.get(Bookmark, bm["id"]) is not None
        assert s.get(Highlight, hl["id"]) is not None
    assert mu.get(f"/api/progress/{wa}", headers=A).json()["ratio"] == pytest.approx(0.3)


def test_reader_and_convert_and_editions_404(mu):
    wa = _upload(mu, A, "mu-reader-a")
    wb = _upload(mu, B, "mu-reader-b")
    for path in (f"/api/reader/{wa}/file", f"/api/reader/{wa}/cover", f"/api/reader/{wa}/toc",
                 f"/api/reader/{wa}/text-pack", f"/api/reader/{wa}/resume-text",
                 f"/api/reader/{wa}/convert", f"/api/editions/{wa}",
                 f"/api/editions/{wa}/suggest"):
        assert mu.get(path, headers=B).status_code == 404, path
    assert mu.post(f"/api/reader/{wa}/convert", headers=B).status_code == 404
    # Чужую книгу нельзя ни привязать к своей редакции, ни взять у неё обложку.
    assert mu.post(f"/api/editions/{wb}/link", json={"other_id": wa}, headers=B).status_code == 404
    assert mu.post(f"/api/editions/{wa}/link", json={"other_id": wb}, headers=B).status_code == 404
    assert mu.post(f"/api/reader/{wb}/cover/copy-from/{wa}", headers=B).status_code == 404


def test_tags_are_per_user(mu):
    from backend.app.db.models import Tag

    tags_a = mu.get("/api/tags", headers=A).json()
    tags_b = mu.get("/api/tags", headers=B).json()
    assert tags_a and tags_b
    ids_a = {t["id"] for t in tags_a}
    assert not ids_a & {t["id"] for t in tags_b}
    # Одинаковые имена у разных владельцев — UNIQUE(owner, name).
    assert {t["name"] for t in tags_a} == {t["name"] for t in tags_b}
    assert _owner_of(Tag, tags_b[0]["id"]) == "papa@test.local"

    wb = _upload(mu, B, "mu-tags-b")
    # Тег A на книгу B не вешается.
    r = mu.post(f"/api/library/{wb}/tags", json={"tag_id": tags_a[0]["id"]}, headers=B)
    assert r.status_code == 404
    assert mu.get("/api/tags/progress", headers=B).json()["total"] >= 1


def test_monitored_separation(mu):
    from backend.app.db.models import Monitored

    url = "https://ficbook.net/readfic/36153615"
    ma = mu.post("/api/monitored", json={"url": url}, headers=A).json()
    assert _owner_of(Monitored, ma["id"]) == "owner@test.local"
    assert all(m["id"] != ma["id"] for m in mu.get("/api/monitored", headers=B).json())
    # Та же ссылка у B — отдельная подписка, не перехват подписки A.
    mb = mu.post("/api/monitored", json={"url": url}, headers=B).json()
    assert mb["id"] != ma["id"]
    assert _owner_of(Monitored, mb["id"]) == "papa@test.local"

    wa = _upload(mu, A, "mu-mon-a")
    assert mu.post(f"/api/monitored/check/{wa}", headers=B).status_code == 404


def test_ingest_jobs_are_per_user(mu, monkeypatch):
    from backend.app import ingestjob

    ingestjob.stop_workers(mark=False)
    url = "https://ficbook.net/readfic/36150001"
    ja = mu.post("/api/ingest", json={"query": url, "background": True}, headers=A).json()
    jb = mu.post("/api/ingest", json={"query": url, "background": True}, headers=B).json()
    # Один и тот же запрос у двух людей — два задания, не «уже в очереди».
    assert ja["job_id"] != jb["job_id"]
    assert mu.get(f"/api/ingest/jobs/{ja['job_id']}", headers=B).status_code == 404
    body_b = mu.get("/api/ingest/jobs", headers=B).json()
    listed_b = {j["job_id"] for j in body_b["jobs"]}
    assert ja["job_id"] not in listed_b and jb["job_id"] in listed_b


@pytest.mark.parametrize("method,path", [
    ("get", "/api/accounts"),
    ("post", "/api/monitored/check"),
    ("get", "/api/monitored/check/status"),
    ("post", "/api/readera/sync"),
    ("post", "/api/library/maintenance"),
    ("post", "/api/library/backfill-meta"),
    ("post", "/api/library/refresh-covers"),
    ("post", "/api/library/scan-drive-books"),
    ("post", "/api/calibre/sync"),
    ("post", "/api/tags/run"),
    ("post", "/api/tags/backfill"),
])
def test_owner_only_is_403_for_other(mu, method, path):
    assert getattr(mu, method)(path, headers=B).status_code == 403


def test_owner_only_allowed_for_owner(mu):
    assert mu.get("/api/accounts", headers=A).status_code == 200


# --- Миграция старой БД ---------------------------------------------------


def _old_schema_db(path):
    """Схема до разделения: без owner, tag с UNIQUE(name) (DDL как у модели Tag
    до #3615), старый индекс ingest_job."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE tag (
            id INTEGER PRIMARY KEY, name VARCHAR NOT NULL UNIQUE, "group" VARCHAR NOT NULL,
            synonyms VARCHAR NOT NULL DEFAULT '[]', state VARCHAR NOT NULL DEFAULT 'active',
            merged_into INTEGER REFERENCES tag(id), created_at DATETIME NOT NULL,
            CHECK (state IN ('active', 'proposed', 'rejected', 'merged'))
        );
        INSERT INTO tag (id, name, "group", created_at)
            VALUES (1, 'Фэнтези', 'Жанр', '2026-01-01 00:00:00');
        """
    )
    con.commit()
    con.close()


def test_migration_old_db_goes_to_owner(tmp_path, monkeypatch):
    from sqlmodel import SQLModel

    from backend.app.db import session as db_session
    from backend.app.db.models import IngestJob, Tag, Work, WorkTag
    from backend.app.db.session import _migrate_add_columns, migrate_owner

    db = tmp_path / "old.db"
    _old_schema_db(db)
    eng = create_engine(f"sqlite:///{db}")
    SQLModel.metadata.create_all(eng)  # прочие таблицы; tag уже есть — без owner
    with eng.begin() as conn:
        from sqlalchemy import text

        conn.execute(text('DROP INDEX IF EXISTS "ux_ingest_job_active_owner_query"'))
        # Core insert: питон-дефолты колонок есть, ORM-слушатель owner — нет.
        wid = conn.execute(
            Work.__table__.insert().values(title="Старая", author="Автор")
        ).inserted_primary_key[0]
        # Ссылка worktag → tag должна пережить пересборку tag.
        conn.execute(WorkTag.__table__.insert().values(work_id=wid, tag_id=1, source="meta"))
        conn.execute(text('DROP INDEX IF EXISTS "ix_work_owner"'))
        conn.execute(text("ALTER TABLE work DROP COLUMN owner"))
        conn.execute(text(
            "CREATE UNIQUE INDEX ux_ingest_job_active_query ON ingest_job (query) "
            "WHERE status IN ('queued','running')"))
    monkeypatch.setattr(db_session, "engine", eng)
    _migrate_add_columns()
    assert "owner" in {c["name"] for c in inspect(eng).get_columns("tag")}

    done = migrate_owner(eng)
    assert done["tag_rebuilt"] is True
    assert done["ingest_index"] is True
    assert done["backfilled"].get("work") == 1 and done["backfilled"].get("tag") == 1

    with Session(eng) as s:
        assert {w.owner for w in s.exec(select(Work)).all()} == {"owner@test.local"}
        assert s.exec(select(Tag)).one().owner == "owner@test.local"
        assert s.exec(select(WorkTag)).one().tag_id == 1
        # После пересборки то же имя у другого владельца — можно.
        s.add(Tag(name="Фэнтези", group="Жанр", owner="papa@test.local"))
        s.add(IngestJob(query="q", kind="ingest", owner="owner@test.local"))
        s.add(IngestJob(query="q", kind="ingest", owner="papa@test.local"))
        s.commit()
    names = {i["name"] for i in inspect(eng).get_indexes("ingest_job")}
    assert "ux_ingest_job_active_query" not in names
    # Повторный старт — ничего не делает.
    again = migrate_owner(eng)
    assert again == {"backfilled": {}, "tag_rebuilt": False, "ingest_index": False}



# --- Ревью безопасности #3615 ---------------------------------------------

PAPA = "papa@test.local"


def _work(**kw) -> int:
    from backend.app.db.models import Work
    from backend.app.db.session import engine

    w = Work(**kw)
    with Session(engine) as s:
        s.add(w)
        s.commit()
        return w.id


# 1. Calibre владельца закрыт посторонним

def test_calibre_closed_for_other_user(mu, monkeypatch):
    from backend.calibre import client

    monkeypatch.delenv("READER_CALIBRE_USERS", raising=False)
    monkeypatch.setattr(client, "list_books", lambda force=False: [
        {"calibre_id": 7, "title": "T", "authors": "A", "formats": ["epub"], "has_cover": 1}])
    monkeypatch.setattr(client, "http_mode", lambda: True)
    monkeypatch.setattr(client, "cover_bytes", lambda cid: b"x" * 10)
    assert mu.get("/api/calibre/books", headers=B).status_code == 403
    assert mu.get("/api/calibre/7/cover", headers=B).status_code == 403
    assert mu.post("/api/calibre/import/7", headers=B).status_code == 403
    assert mu.get("/api/calibre/status", headers=B).json() == {"available": False}
    st = mu.get("/api/calibre/status", headers=A).json()
    assert st["available"] is True and "configured" in st
    assert mu.get("/api/calibre/books", headers=A).status_code == 200


def test_calibre_open_by_env_list(mu, monkeypatch):
    from backend.app.db.models import Work
    from backend.calibre import client

    monkeypatch.setenv("READER_CALIBRE_USERS", " Someone@x.y , PAPA@test.local ")
    monkeypatch.setattr(client, "list_books", lambda force=False: [
        {"calibre_id": 8, "title": "T8", "authors": "A", "formats": ["epub"], "has_cover": 0}])
    assert mu.get("/api/me", headers=B).json()["calibre"] is True
    assert mu.get("/api/calibre/books", headers=B).status_code == 200
    r = mu.post("/api/calibre/import/8", headers=B)
    assert r.status_code == 200, r.text
    assert _owner_of(Work, r.json()["id"]) == PAPA


def test_calibre_link_of_user_without_access_does_not_fetch(mu, monkeypatch):
    """Старая (или подсунутая) книга-ссылка постороннего не тянет файл Calibre."""
    from backend.calibre import client
    from backend.calibre import sync as csync

    monkeypatch.delenv("READER_CALIBRE_USERS", raising=False)
    monkeypatch.setattr(client, "http_mode", lambda: True)
    calls = []

    def fake_download(cid, fmt, dest):
        calls.append(cid)
        from pathlib import Path

        Path(dest).write_bytes(b"book")
        return Path(dest), "sha"

    monkeypatch.setattr(client, "download_book", fake_download)
    monkeypatch.setattr(client, "cover_bytes", lambda cid: calls.append(("cover", cid)) or b"x")
    wid = _work(title="Чужая", site="calibre", calibre_id=36151, file_path="",
                file_format="epub", owner=PAPA)
    assert csync.ensure_cached(wid) is None
    assert csync.ensure_cover(wid) is None
    assert mu.get(f"/api/reader/{wid}/file", headers=B).status_code != 200
    assert calls == []
    # Тот же путь у пользователя с доступом — качает.
    monkeypatch.setenv("READER_CALIBRE_USERS", PAPA)
    assert csync.ensure_cached(wid) is not None
    assert calls == [36151]


# 2. Даты глав — креды владельца книги, не библиотеки

def test_chapter_dates_use_book_owner_creds(mu, monkeypatch):
    from backend.accounts import store
    from backend.app import auth, chapterdates
    from backend.downloaders import fanficfare_engine as fff

    # Фильтр по своему хосту: фоновые потоки других тестов зовут те же функции.
    host = "dates3615.example"
    seen = {}

    def creds(s, h, owner=None):
        if h == host:
            seen["creds_owner"] = owner

    def meta(url, **k):
        if host in url:
            seen["meta_owner"] = auth.acting_owner()

    monkeypatch.setattr(store, "creds_for_host", creds)
    monkeypatch.setattr(fff, "supports", lambda url: True)
    monkeypatch.setattr(fff, "get_meta", meta)
    wid = _work(title="Д", source_url=f"https://{host}/readfic/361502", owner=PAPA)
    assert chapterdates.fetch_for_work(wid) == 0  # вне запроса, без контекста
    assert seen == {"creds_owner": PAPA, "meta_owner": PAPA}


def test_schedule_dates_runs_as_owner(monkeypatch):
    from backend.app import auth, chapterdates
    from backend.app.routers import reader

    seen = []
    monkeypatch.setattr(chapterdates, "fetch_for_work",
                        lambda wid: seen.append((wid, auth.acting_owner())))
    reader._schedule_dates(5, PAPA)
    reader._DATES_EXECUTOR.submit(lambda: None).result(timeout=10)
    assert seen == [(5, PAPA)]


# 3. Обложки: свой файл у книги, чужой не перезаписывается

def _png(n: int) -> bytes:
    # Достаточно «настоящая» картинка для is_generic_cover: PNG-заголовок + размер.
    import struct
    import zlib

    w, h = 300, 450
    raw = b"".join(b"\x00" + bytes([n % 256, 0, 0]) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_cover_key_is_per_work():
    from types import SimpleNamespace

    from backend.app import covers

    assert covers.cover_key(SimpleNamespace(sha1="abc", id=7, calibre_id=None)) == "abc-w7"
    assert covers.cover_key(SimpleNamespace(sha1="", id=7, calibre_id=3)) == "cal3-w7"
    assert covers.cover_key(SimpleNamespace(sha1="abc", id=None, calibre_id=None)) == "abc"


def test_cover_of_other_owner_not_overwritten(mu):
    from backend.app import covers
    from backend.app.auth import as_user
    from backend.app.config import COVERS_DIR

    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    legacy = COVERS_DIR / "sha3615legacy.png"
    legacy.write_bytes(_png(1))
    before = legacy.read_bytes()
    _work(title="Обложка владельца", sha1="sha3615legacy", cover_path=str(legacy),
          owner="owner@test.local")
    with as_user(PAPA):
        p = covers.save_cover_bytes(_png(2), "sha3615legacy")
    assert p is not None and p != legacy
    assert legacy.read_bytes() == before  # обложка владельца цела
    # Владелец свой же файл обновлять может (имя прежнее — ничего не теряется).
    with as_user("owner@test.local"):
        assert covers.save_cover_bytes(_png(3), "sha3615legacy") == legacy


def test_generated_cover_goes_to_per_work_file(mu, monkeypatch):
    from backend.app import covers, imagegen
    from backend.app.db.session import engine
    from backend.app.routers import reader

    monkeypatch.setattr(imagegen, "generate", lambda meta, salt="", provider=None: _png(4))
    monkeypatch.setattr(reader, "_try_real_cover", lambda w: (None, ""))
    monkeypatch.setattr(reader.config, "BRIEF_ENABLED", False, raising=False)
    wid = _work(title="Ген", sha1="sha3615gen", owner=PAPA)
    with Session(engine) as s:
        p = reader._generate_and_persist(wid, s, force=True)
    assert p is not None and p.name.startswith(f"sha3615gen-w{wid}")
    assert covers.cover_key  # не общий <sha1>.<ext>
    assert not (p.parent / "sha3615gen.png").exists()


# 4. Первая фаза check_all — от имени владельца подписки

def test_count_chapters_task_runs_as_subscription_owner(monkeypatch):
    from backend.accounts import monitor
    from backend.app import auth

    seen = []
    monkeypatch.setattr(monitor, "_chapter_count",
                        lambda url, host, creds, drv=None: seen.append(auth.acting_owner()) or 3)
    task = {"url": "https://ficbook.net/readfic/1", "host": "ficbook.net", "creds": None,
            "owner": PAPA}
    assert monitor._count_chapters_task(task) == 3
    assert seen == [PAPA]


# 5. Лимиты: очередь — на пользователя, гостю — частота дорогих вызовов

def test_ingest_queue_limit_is_per_user(mu, monkeypatch):
    from backend.app import ingestjob

    from backend.app.db.models import IngestJob
    from backend.app.db.session import engine

    ingestjob.stop_workers(mark=False)
    # Активные задания других тестов в общей БД исказили бы счёт — чистим.
    with Session(engine) as s:
        for row in s.exec(select(IngestJob)).all():
            s.delete(row)
        s.commit()
    monkeypatch.setattr(ingestjob, "MAX_ACTIVE", 1)
    ingestjob.enqueue("https://ficbook.net/readfic/36159001", owner="owner@test.local")
    # Очередь владельца полна — у папы своя.
    ingestjob.enqueue("https://ficbook.net/readfic/36159002", owner=PAPA)
    with pytest.raises(ingestjob.QueueFull):
        ingestjob.enqueue("https://ficbook.net/readfic/36159003", owner=PAPA)
    with pytest.raises(ingestjob.QueueFull):
        ingestjob.enqueue("https://ficbook.net/readfic/36159004", owner="owner@test.local")


def test_guest_rate_limit(mu, monkeypatch):
    from backend.app import ratelimit

    monkeypatch.setenv("READER_GUEST_RATE_PER_MIN", "2")
    ratelimit.reset()
    for _ in range(2):
        assert mu.post("/api/tts/synth", json={"text": ""}, headers=B).status_code == 400
    r = mu.post("/api/tts/synth", json={"text": ""}, headers=B)
    assert r.status_code == 429 and "в минуту" in r.json()["detail"]
    assert r.headers.get("retry-after")
    # Свой счётчик у каждого вида и у владельца лимита нет.
    assert mu.post("/api/translate", json={"items": []}, headers=B).status_code != 429
    for _ in range(5):
        assert mu.post("/api/tts/synth", json={"text": ""}, headers=A).status_code == 400
    wb = _upload(mu, B, "mu-rate-cover")
    monkeypatch.setenv("READER_GUEST_RATE_PER_MIN", "1")
    ratelimit.reset()
    mu.post(f"/api/reader/{wb}/cover/generate", headers=B)
    assert mu.post(f"/api/reader/{wb}/cover/generate", headers=B).status_code == 429
    ratelimit.reset()


def test_rate_window_expires():
    from fastapi import HTTPException

    from backend.app import ratelimit

    ratelimit.reset()
    ratelimit.check("x", "g@x", now=0.0)
    for _ in range(ratelimit.per_min() - 1):
        ratelimit.check("x", "g@x", now=1.0)
    with pytest.raises(HTTPException):
        ratelimit.check("x", "g@x", now=2.0)
    ratelimit.check("x", "g@x", now=61.0)  # первый вышел из окна
    ratelimit.reset()


# 7. READER_DEV_USER вне тестов — громкое предупреждение

def test_dev_user_warns_outside_tests(monkeypatch, caplog):
    import logging

    from backend.app import auth

    monkeypatch.setenv("READER_DEV_USER", "dev@x")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with caplog.at_level(logging.WARNING, logger="reader.auth"):
        assert auth.warn_dev_user_in_prod() is True
    assert "READER_DEV_USER" in caplog.text
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    assert auth.warn_dev_user_in_prod() is False
    monkeypatch.delenv("READER_DEV_USER")
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert auth.warn_dev_user_in_prod() is False
