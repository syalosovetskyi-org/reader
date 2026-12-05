"""Пакет текста совпадает с textWalker, хранится в gzip и строится при открытии."""
import asyncio
import gzip
import hashlib
import io
import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import BackgroundTasks
from sqlmodel import Session

from backend.app import config, resume_text, text_pack
from backend.app.db.models import Work
from backend.app.db.session import engine

BODY = ('<p><em>architectural thinking</em>.</p><p>Каб<i>ба</i>ла &amp; Ёлка\u00a0'
        'со\u00adлнце.</p>до<script>не искать</script>после<style>не искать</style>!'
        '<!--не искать--><![CDATA[<буквы>]]>\n<p>Конец</p>')
TEXT = 'architectural thinking.Каббала & Ёлка\u00a0со\u00adлнце.допосле!<буквы>\nКонец'


def epub_bytes(body=BODY):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip')
        z.writestr('META-INF/container.xml', '<container><rootfiles>'
                   '<rootfile full-path="OPS/book.opf"/></rootfiles></container>')
        z.writestr('OPS/book.opf', '<package><manifest>'
                   '<item id="a" href="a.xhtml"/><item id="b" href="b.xhtml"/>'
                   '</manifest><spine><itemref idref="a"/>'
                   '<itemref idref="b" linear="no"/></spine></package>')
        for name, content in [('a', body), ('b', '<p>Вторая секция</p>')]:
            z.writestr(f'OPS/{name}.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml">'
                       f'<head><title>не искать</title></head><body>{content}</body></html>')
        z.writestr('OPS/image.png', 'не читать картинку'.encode())
    return out.getvalue()


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    path = tmp_path / 'test.epub'
    path.write_bytes(epub_bytes())
    return path, hashlib.sha1(path.read_bytes()).hexdigest()


@pytest.fixture
def book(client, source):
    path, revision = source
    with Session(engine) as session:
        work = Work(title='Пакет', file_path=str(path), file_format='epub', sha1=revision)
        session.add(work)
        session.commit()
        session.refresh(work)
        return work.id, path, revision


def update_work(work_id, **values):
    with Session(engine) as session:
        work = session.get(Work, work_id)
        for key, value in values.items():
            setattr(work, key, value)
        session.add(work)
        session.commit()


def test_build_text_and_gzip(source, monkeypatch):
    path, revision = source
    opened = []
    original = zipfile.ZipFile.open

    def tracked(self, name, *args, **kwargs):
        opened.append(str(name))
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', tracked)
    packed = text_pack.ensure(7, revision, path)
    assert packed == config.DATA_DIR / 'text_packs' / f'7-{revision}.json.gz'
    assert packed.read_bytes().startswith(b'\x1f\x8b')
    assert json.loads(gzip.decompress(packed.read_bytes())) == {
        'sha1': revision, 'sections': [{'spine': 0, 'text': TEXT}, {'spine': 1, 'text': 'Вторая секция'}]}
    assert not any(name.endswith('.png') for name in opened)
    opened.clear()
    assert text_pack.ensure(7, revision, path) == packed
    assert not opened, 'готовый пакет не перечитывает EPUB'


def test_html_fallback_text():
    data = b'<html><head><title>head</title></head><body><p><em>architectural thinking</em>.</p>A&nbsp;B<script>bad</script><style>bad</style><!--bad--></body></html>'
    assert resume_text.body_text(data) == 'architectural thinking.A\u00a0B'


def test_html_media_type_and_template():
    # XML сохранил бы вложенный p, HTML5 закрывает первый p перед div.
    data = b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>A<div>B</div>C</p><template>hidden</template>D</body></html>'
    assert resume_text.body_text(data, 'text/html') == 'ABCD'
    assert resume_text.body_text(data) == 'ABChiddenD', 'в XML template содержит обычные узлы'


def test_changed_source_does_not_get_old_sha1(source):
    path, revision = source
    path.write_bytes(epub_bytes('<p>Другая редакция</p>'))
    with pytest.raises(ValueError, match='редакция EPUB изменилась'):
        text_pack.ensure(7, revision, path)
    assert not text_pack.pack_path(7, revision).exists()


def test_new_revision_removes_old_pack(source):
    path, revision = source
    old = text_pack.ensure(7, revision, path)
    other_work = text_pack.ensure(8, revision, path)
    path.write_bytes(epub_bytes('<p>Новая редакция</p>'))
    new_revision = hashlib.sha1(path.read_bytes()).hexdigest()
    new = text_pack.ensure(7, new_revision, path)
    assert not old.exists()
    assert other_work.exists() and new.exists()
    assert json.loads(gzip.decompress(new.read_bytes()))['sections'][0]['text'] == 'Новая редакция'


def test_concurrent_build_is_deduplicated(source, monkeypatch):
    path, revision = source
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = resume_text.spine_texts

    def blocked(*args):
        calls.append(args)
        entered.set()
        assert release.wait(5)
        yield from original(*args)

    monkeypatch.setattr(resume_text, 'spine_texts', blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(text_pack.ensure, 7, revision, path)
        assert entered.wait(5)
        second = pool.submit(text_pack.ensure, 7, revision, path)
        release.set()
        assert first.result(5) == second.result(5)
    assert len(calls) == 1


def test_background_failure_is_logged(source, monkeypatch, caplog):
    path, revision = source

    def fail(*args):
        raise ValueError('сломанный EPUB')

    monkeypatch.setattr(resume_text, 'spine_texts', fail)
    text_pack.build_background(7, revision, path)
    assert 'text-pack work=7' in caplog.text and 'сломанный EPUB' in caplog.text
    assert not text_pack.pack_path(7, revision).exists()
    assert not text_pack._building


def test_headers_etag_and_304(client, book):
    work_id, path, revision = book
    response = client.get(f'/api/reader/{work_id}/text-pack?fmt=epub')
    assert response.status_code == 200, response.text
    assert response.headers['content-encoding'] == 'gzip'
    assert response.headers['content-type'].startswith('application/json')
    assert response.headers['etag'] == f'"{revision}"'
    assert response.headers['cache-control'] == 'private, max-age=31536000, immutable'
    # httpx распаковывает тело сам; на диске лежит тот же JSON в gzip.
    assert response.json() == json.loads(gzip.decompress(text_pack.pack_path(work_id, revision).read_bytes()))
    cached = client.get(f'/api/reader/{work_id}/text-pack', headers={'If-None-Match': response.headers['etag']})
    assert cached.status_code == 304 and cached.content == b''
    assert cached.headers['etag'] == response.headers['etag']


def test_resume_schedules_before_any_search(client, book):
    from backend.app.routers.reader import get_resume_text
    work_id, path, revision = book
    tasks = BackgroundTasks()
    response = get_resume_text(work_id, tasks, 'epub')
    assert response.status_code == 200
    assert not text_pack.pack_path(work_id, revision).exists(), 'сборка не задерживает превью'
    assert len(tasks.tasks) == 1
    asyncio.run(tasks())
    assert text_pack.pack_path(work_id, revision).exists()
    repeat = BackgroundTasks()
    get_resume_text(work_id, repeat, 'epub')
    assert not repeat.tasks


def test_resume_response_runs_background_task(client, book):
    work_id, path, revision = book
    assert client.get(f'/api/reader/{work_id}/resume-text').status_code == 200
    assert text_pack.pack_path(work_id, revision).exists()


@pytest.mark.parametrize('status', ['', 'done', 'dead', 'wip'])
def test_write_status(client, book, status):
    work_id, path, revision = book
    update_work(work_id, write_status=status)
    assert client.get(f'/api/reader/{work_id}/resume-text').status_code == 200
    packed = text_pack.pack_path(work_id, revision)
    assert packed.exists() == (status != 'wip')
    response = client.get(f'/api/reader/{work_id}/text-pack')
    if status == 'wip':
        assert response.status_code == 404
        assert response.json()['detail'] == 'книга пишется: поиск по главам'
        assert not packed.exists()
    else:
        assert response.status_code == 200


def test_converted_pdf_matches_file_revision(client, book, tmp_path):
    work_id, epub, revision = book
    pdf = tmp_path / 'original.pdf'
    pdf.write_bytes(b'%PDF-test')
    update_work(work_id, file_path=str(pdf), file_format='pdf', sha1=hashlib.sha1(pdf.read_bytes()).hexdigest())
    response = client.get(f'/api/reader/{work_id}/text-pack?fmt=epub')
    assert response.status_code == 404 and 'EPUB' in response.json()['detail']
    update_work(work_id, converted_path=str(epub), converted_status='ready')
    for fmt in ['', '?fmt=epub']:
        response = client.get(f'/api/reader/{work_id}/text-pack{fmt}')
        file = client.get(f'/api/reader/{work_id}/file{fmt}')
        assert response.status_code == 200
        assert response.json()['sha1'] == file.headers['X-Book-SHA1'] == revision
    assert client.get(f'/api/reader/{work_id}/text-pack?fmt=pdf').status_code == 404
