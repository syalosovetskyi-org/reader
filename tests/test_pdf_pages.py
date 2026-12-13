"""Подготовка страниц, изоляция читателей и кэширование по SHA-1."""
import faulthandler
import hashlib
import io
import logging
import subprocess
import threading
import time

import pytest
from PIL import Image

from backend.app import pdf_pages, pdf_previews
from pdf_fixture import sample_pdf


@pytest.fixture(autouse=True)
def limit():
    faulthandler.dump_traceback_later(30, exit=True)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


def upload(client, data):
    response = client.post("/api/library/upload", files={"file": ("pages.pdf", data, "application/pdf")})
    assert response.status_code == 200, response.text
    return f"/api/reader/{response.json()['id']}"


def wait_for_result(client, url):
    for _ in range(100):
        response = client.get(url)
        assert response.status_code == 200, response.text
        if response.json()["status"] != "pending":
            return response
        assert response.headers["cache-control"] == "no-store"
        time.sleep(.05)
    pytest.fail("Подготовка не завершилась")


def test_pages(client, tmp_path):
    data = sample_pdf(5)
    sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
    base = upload(client, data)
    metadata = f"{base}/pdf-pages?sha1={sha1}"
    page = f"{base}/pdf-page/2?sha1={sha1}"
    response = wait_for_result(client, metadata)
    result = response.json()
    assert result["status"] == "ready" and result["sha1"] == sha1
    assert result["count"] == len(result["pages"]) == 5
    assert result["pages"][0] == {"width": 600, "height": 800,
                                  "links": [{"rect": [20, 50, 100, 80], "index": 1}]}
    assert result["pages"][1] == {"width": 780, "height": 570}
    assert result["toc"] == [{"label": "Penultimate", "index": 3, "subitems": [
        {"label": "Second", "index": 1, "subitems": []}]}]
    for url in (metadata, page):
        response = client.get(url)
        assert response.status_code == 200
        assert "immutable" in response.headers["cache-control"]
        assert response.headers["x-book-sha1"] == sha1
        assert client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        assert client.get(url, headers={"X-Reader-User": "other@test.local"}).status_code == 404
        assert client.get(url.replace(sha1, "stale")).status_code == 409
    assert response.headers["content-type"] == "application/pdf"
    assert len(response.content) < len(data) / 3
    out = tmp_path / "page.pdf"
    out.write_bytes(response.content)
    subprocess.run(["/usr/bin/qpdf", "--check", out], check=True, timeout=5)
    assert subprocess.check_output(["/usr/bin/qpdf", "--show-npages", out], timeout=5).strip() == b"1"
    assert client.get(f"{base}/pdf-page/0").status_code == 404
    assert client.get(f"{base}/pdf-page/6").status_code == 404
    assert "immutable" not in client.get(f"{base}/pdf-pages").headers["cache-control"]


def test_qpdf_error(client, caplog):
    data = b"%PDF-1.7\nbroken pages"
    sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
    with caplog.at_level(logging.WARNING, logger=pdf_pages.__name__):
        base = upload(client, data)
        response = wait_for_result(client, f"{base}/pdf-pages")
    assert response.json() == {"status": "error", "sha1": sha1}
    assert response.headers["cache-control"] == "no-store"
    assert sha1 in caplog.text and "qpdf" in caplog.text
    assert not pdf_pages.directory(sha1).exists()
    assert client.get(f"{base}/pdf-page/1").status_code == 404


def test_import_starts_one_atomic_build(client, monkeypatch):
    data = sample_pdf(4)
    sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
    started, resume = threading.Event(), threading.Event()
    calls = []
    real = pdf_pages._qpdf

    def pause(path, *args):
        result = real(path, *args)
        if "--split-pages" in args:
            calls.append(path)
            started.set()
            assert resume.wait(10)
        return result

    monkeypatch.setattr(pdf_pages, "_qpdf", pause)
    try:
        base = upload(client, data)
        assert started.wait(5)
        assert not pdf_pages.directory(sha1).exists()
        for _ in range(2):
            response = client.get(f"{base}/pdf-pages")
            assert response.json()["status"] == "pending"
            assert response.headers["cache-control"] == "no-store"
        assert client.get(f"{base}/pdf-page/1").status_code == 404
    finally:
        resume.set()
    assert wait_for_result(client, f"{base}/pdf-pages").json()["status"] == "ready"
    assert len(calls) == 1


def wait_for_preview(client, url):
    for _ in range(150):
        response = client.get(url)
        if response.status_code != 202:
            return response
        assert response.json()["status"] == "pending"
        assert response.headers["cache-control"] == "no-store"
        time.sleep(.05)
    pytest.fail("Превью не готово")


def test_preview_api(client):
    data = sample_pdf(6)
    sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
    base = upload(client, data)
    wait_for_result(client, f"{base}/pdf-pages")
    for n, aspect in [(1, 600/800), (2, 780/570), (6, 600/800)]:
        url = f"{base}/pdf-page/{n}.jpg?sha1={sha1}"
        response = wait_for_preview(client, url)
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(response.content)) as img:
            img.load()
            assert img.width == 1600
            assert img.width / img.height == pytest.approx(aspect, abs=.002)
        assert "immutable" in response.headers["cache-control"]
        assert response.headers["x-book-sha1"] == sha1
        assert response.headers["etag"] != client.get(f"{base}/pdf-page/{n}").headers["etag"]
        assert client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        assert client.get(url, headers={"X-Reader-User": "other@test.local"}).status_code == 404
        assert client.get(url.replace(sha1, "stale")).status_code == 409
    assert client.get(f"{base}/pdf-page/7.jpg").status_code == 404


def test_preview_timeout_and_priority(client, monkeypatch, caplog):
    data = sample_pdf(12)
    folder = pdf_pages.directory(hashlib.sha1(data, usedforsecurity=False).hexdigest())
    started, resume = threading.Event(), threading.Event()
    calls = []
    lock = threading.Lock()
    run = subprocess.run

    def pause(args, **kwargs):
        if args[0] == "pdftoppm" and str(folder) in args[-2]:
            with lock:
                calls.append(args[-2])
                if len(calls) == 4:
                    started.set()
            assert 0 < kwargs["timeout"] <= 90
            assert resume.wait(10)
            if args[-2] == str(folder / "1.pdf"):
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause)
    caplog.set_level(logging.WARNING, logger=pdf_previews.__name__)
    try:
        base = upload(client, data)
        assert started.wait(5)
        pending = client.get(f"{base}/pdf-page/11.jpg")
        assert pending.status_code == 202 and pending.json() == {"status": "pending", "page": 11}
        assert len(calls) == 4
        assert not list(folder.glob("*.jpg"))
    finally:
        resume.set()
    failed = wait_for_preview(client, f"{base}/pdf-page/1.jpg")
    assert failed.status_code == 503 and failed.json() == {"status": "error", "page": 1}
    assert failed.headers["cache-control"] == "no-store"
    assert "TimeoutExpired" in caplog.text
    assert client.get(f"{base}/pdf-page/1").status_code == 200
    for n in range(2, 13):
        assert wait_for_preview(client, f"{base}/pdf-page/{n}.jpg").status_code == 200
    assert calls[4] == str(folder / "11.pdf")
    assert len(calls) == 12


def test_preview_resume_priority(tmp_path, monkeypatch):
    seen = []
    lock = threading.Lock()
    full, resume = threading.Event(), threading.Event()
    original = pdf_previews.render

    def record(folder, n, size):
        if folder != tmp_path:
            return original(folder, n, size)
        with lock:
            seen.append(n)
            if len(seen) == 4:
                full.set()
        assert resume.wait(5)

    monkeypatch.setattr(pdf_previews, "render", record)
    try:
        pdf_previews.schedule(tmp_path, [{}] * 100, .75)
        assert full.wait(5)
        assert set(seen) == {1, 2, 75, 76}
    finally:
        resume.set()
    for _ in range(100):
        if (tmp_path / "previews.done").exists():
            break
        time.sleep(.02)
    assert sorted(seen) == list(range(1, 101))
    assert (tmp_path / "previews.done").exists()
