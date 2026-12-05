"""Текст у места чтения приходит без загрузки изображений EPUB."""
import hashlib
import io
import zipfile

import pytest
from bs4 import BeautifulSoup
from sqlmodel import Session

from backend.app.db.models import Progress, Work
from backend.app.db.session import engine


def epub_bytes():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>')
        z.writestr("OPS/book.opf", '<package><manifest>' + ''.join(
            f'<item id="c{i}" href="text/c{i}.xhtml"/>' for i in range(3))
            + '</manifest><spine>' + ''.join(f'<itemref idref="c{i}"/>' for i in range(3)) + '</spine></package>')
        for i in range(3):
            z.writestr(f"OPS/text/c{i}.xhtml", f'''<html><head><style>body{{display:none}}</style></head>
                <body onload="evil()"><h1>Глава {i}</h1><p>Уникальный абзац номер {i} у места чтения.</p>
                <script>evil()</script><iframe src="https://evil.test"></iframe><object>bad</object>
                <form><input name="password"/></form><p onclick="evil()" style="background:url(https://evil.test)">Текст</p>
                <img src="../images/figure%201.png" width="640" height="480" onerror="evil()" srcset="https://evil.test 2x"/>
                <img src="javascript:evil()"/><a href="javascript:evil()">ссылка</a></body></html>''')
        z.writestr("OPS/images/figure 1.png", b"\x89PNG\r\n\x1a\nimage-data")
    return out.getvalue()


@pytest.fixture
def book(client, tmp_path):
    path = tmp_path / "test.epub"
    data = epub_bytes()
    path.write_bytes(data)
    with Session(engine) as s:
        work = Work(title="Превью", file_path=str(path), file_format="epub",
                    sha1=hashlib.sha1(data).hexdigest())
        s.add(work)
        s.commit()
        s.refresh(work)
        work_id = work.id
        s.add(Progress(work_id=work_id, locator="epubcfi(/6/4[c1]!/4/2/1:0)",
                       text_anchor="Уникальный абзац номер 1", chapter="Глава 1", ratio=.5))
        s.commit()
    return work_id, path


def set_progress(work_id, **values):
    from sqlmodel import select
    with Session(engine) as s:
        prog = s.exec(select(Progress).where(Progress.work_id == work_id)).one()
        for key, value in values.items():
            setattr(prog, key, value)
        s.add(prog)
        s.commit()


def test_cfi_sanitization_and_lazy_asset(client, book, monkeypatch):
    work_id, path = book
    reads = []
    original = zipfile.ZipFile.read

    def read(self, name, *args, **kwargs):
        reads.append(name)
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", read)
    response = client.get(f"/api/reader/{work_id}/resume-text?fmt=epub")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["spine"] == 1 and data["href"] == "OPS/text/c1.xhtml"
    assert data["chapter"] == "Глава 1"
    assert data["locator"] == "epubcfi(/6/4[c1]!/4/2/1:0)"
    assert data["text_anchor"] == "Уникальный абзац номер 1"
    assert not any(str(name).endswith(".png") for name in reads)
    assert "OPS/text/c0.xhtml" not in reads and "OPS/text/c2.xhtml" not in reads
    doc = BeautifulSoup(data["html"], "html.parser")
    assert not doc.select("script, iframe, object, form, style, input")
    assert not any(key.startswith("on") or key in {"style", "srcset", "href"}
                   for el in doc.find_all(True) for key in el.attrs)
    image = doc.img
    assert image["loading"] == "lazy"
    assert (image["width"], image["height"]) == ("640", "480")
    assert image["src"].startswith(f"/api/reader/{work_id}/asset?path=OPS%2Fimages%2Ffigure%201.png")
    asset = client.get(image["src"])
    assert asset.status_code == 200
    assert asset.headers["content-type"] == "image/png"
    assert asset.content == b"\x89PNG\r\n\x1a\nimage-data"
    assert "max-age" in asset.headers["cache-control"]
    assert client.get(image["src"], headers={"If-None-Match": asset.headers["etag"]}).status_code == 304
    for bad in ("../secret", "/etc/passwd", "%2e%2e/secret", "https://evil.test/a"):
        assert client.get(f"/api/reader/{work_id}/asset", params={"path": bad}).status_code == 404


@pytest.mark.parametrize("locator,anchor,ratio,expected", [
    ("", "Уникальный абзац номер 2", 0, 2),
    ("сломано", "Уникальный   абзац номер 0", .9, 0),
    ("", "", .5, 1),
    ("", "нет такого якоря", 1, 2),
    ("epubcfi(/6/88!/4/2)", "Уникальный абзац номер 1", 0, 1),
])
def test_section_fallbacks(client, book, locator, anchor, ratio, expected):
    work_id, _ = book
    set_progress(work_id, locator=locator, text_anchor=anchor, ratio=ratio)
    data = client.get(f"/api/reader/{work_id}/resume-text").json()
    assert data["spine"] == expected


def test_cached_section_keeps_current_progress(client, book):
    work_id, _ = book
    first = client.get(f"/api/reader/{work_id}/resume-text").json()
    set_progress(work_id, locator="epubcfi(/6/4!/4/4/1:12)", text_anchor="Другое место", ratio=.6)
    second = client.get(f"/api/reader/{work_id}/resume-text").json()
    assert first["html"] == second["html"]
    assert second["locator"] == "epubcfi(/6/4!/4/4/1:12)"
    assert second["text_anchor"] == "Другое место"


def test_pdf_without_conversion_and_ready_epub(client, book, tmp_path, monkeypatch):
    from backend.app.routers import reader
    warnings = []
    monkeypatch.setattr(reader.log, "warning", lambda message, *args, **kw: warnings.append(message % args))
    work_id, epub = book
    pdf = tmp_path / "original.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    with Session(engine) as s:
        work = s.get(Work, work_id)
        work.file_path, work.file_format = str(pdf), "pdf"
        s.add(work)
        s.commit()
    response = client.get(f"/api/reader/{work_id}/resume-text?fmt=epub")
    assert response.status_code == 404
    assert "EPUB" in response.json()["detail"]
    assert any(f"work={work_id}" in line for line in warnings)
    with Session(engine) as s:
        work = s.get(Work, work_id)
        work.converted_path, work.converted_status = str(epub), "ready"
        s.add(work)
        s.commit()
    assert client.get(f"/api/reader/{work_id}/resume-text?fmt=epub").json()["spine"] == 1
    assert client.get(f"/api/reader/{work_id}/resume-text?fmt=pdf").status_code == 404


def test_calibre_uses_local_cache(client, book, monkeypatch):
    from backend.calibre import sync
    work_id, path = book
    with Session(engine) as s:
        work = s.get(Work, work_id)
        work.site, work.file_path, work.calibre_id = "calibre", "", 42
        s.add(work)
        s.commit()
    calls = []
    monkeypatch.setattr(sync, "ensure_cached", lambda wid: calls.append(wid) or path)
    assert client.get(f"/api/reader/{work_id}/resume-text").status_code == 200
    assert calls == [work_id]
