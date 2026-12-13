"""Playwright. Аргумент PDF включает замеры с JPEG, без JPEG и через Range."""
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from backend.app import pdf_pages, pdf_previews
from pdf_fixture import sample_pdf

FIRST = '''view.renderer.getContents().some(x => x.index === 0 && !x.doc?.querySelector("#pdf-preview")
    && x.doc?.querySelector("#canvas > img, #canvas > canvas"))'''


def check_cold_open(page, mode, release):
    page.add_init_script("""if (window === top) {
        localStorage.setItem('reader.prefs', JSON.stringify({v:3, flow:'scrolled', pdfCrop:false}))
        window.events = []
        for (const type of ['reader-opening', 'reader-opened'])
            document.addEventListener(type, e => events.push([type, e.detail.view?.isFixedLayout]))
    }""")
    page.goto("http://localhost/?fmt=pdf#read/1")
    page.evaluate("async () => { window.state = await import('/js/core/state.js') }")
    page.wait_for_function("state.view?.renderer?.getContents().some(c => c.index === 0)")
    page.evaluate("window.view = state.view")
    if mode == "preview":
        page.wait_for_function("""view.renderer.getContents().some(c => c.index === 0 &&
            c.doc?.querySelector('#pdf-preview')?.naturalWidth)""")
    else:
        page.wait_for_function(FIRST)
    # Вторая страница ещё недоступна, а с JPEG ждёт ответа и первая.
    page.wait_for_function("events.some(([type]) => type === 'reader-opened')", timeout=5000)
    assert page.evaluate("view.renderer.scrolled")
    assert page.locator("#pdf-zoom").is_visible()
    assert page.locator("#pdf-zoom-val").text_content() == "По ширине"
    release()
    page.wait_for_function(FIRST)
    page.wait_for_function("""view.renderer.getContents().some(c => c.index === 1 &&
        c.doc?.querySelector('#canvas > img, #canvas > canvas'))""")
    assert page.evaluate("events") == [["reader-opening", None], ["reader-opened", True]]
    assert page.locator("#pdf-zoom").is_visible()
    print("cold open", mode, "По ширине", flush=True)


def measure(browser, mode, data, dest, result, synthetic, cold=False):
    signal.alarm(180)
    page = browser.new_page(viewport={"width": 1200, "height": 900}, service_workers="block")
    page.set_default_timeout(60000)
    errors, transfers = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda m: print(m.type, m.text[:240]) if m.type in ("error", "warning")
            and not m.text.startswith("An iframe which has both") else None)
    rev = result["sha1"]
    held = []
    blocked = cold
    work = dict(id=1, title="PDF", author="Тест", file_format="pdf", chapters_count=1)

    def release():
        nonlocal blocked
        blocked = False
        for route in held:
            serve(route)

    def serve(route):
        request = route.request
        url = urlparse(request.url)
        path = url.path
        headers = {"Content-Type": "application/pdf", "ETag": '"x"', "X-Book-SHA1": rev,
                   "Content-Length": str(len(data)), "Accept-Ranges": "bytes"}
        if path == "/api/reader/1/file":
            if request.method == "HEAD":
                route.fulfill(status=200, headers=headers, body=b"")
                return
            value = request.headers.get("range")
            assert value, "Скачивается полный файл"
            start, end = map(int, value.removeprefix("bytes=").split("-"))
            end = min(end, len(data) - 1)
            body = data[start:end+1]
            transfers.append(("range", len(body)))
            headers.update({"Content-Range": f"bytes {start}-{end}/{len(data)}", "Content-Length": str(len(body))})
            route.fulfill(status=206, headers=headers, body=body)
        elif path == "/api/reader/1/pdf-pages":
            assert parse_qs(url.query)["sha1"] == [rev]
            payload = result if mode in ("preview", "ready", "missing-page") else {"status": mode, "sha1": rev}
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            transfers.append(("metadata", len(body)))
            route.fulfill(content_type="application/json", body=body)
        elif path.startswith("/api/reader/1/pdf-page/"):
            assert parse_qs(url.query)["sha1"] == [rev]
            if path.endswith(".jpg"):
                image = dest / path.split("/")[-1]
                if mode != "preview" or not image.exists():
                    body = json.dumps({"status": "pending", "page": int(image.stem)}).encode()
                    transfers.append(("preview-pending", len(body)))
                    route.fulfill(status=202, content_type="application/json", body=body)
                    return
                body = image.read_bytes()
                transfers.append((image.name, len(body)))
                route.fulfill(content_type="image/jpeg", headers={"X-Book-SHA1": rev}, body=body)
                return
            n = int(path.split("/")[-1])
            if blocked and (mode == "preview" or n != 1):
                held.append(route)
                return
            if mode == "missing-page":
                transfers.append(("missing", 0))
                route.fulfill(status=404, body=b"")
                return
            body = (dest / f"{n}.pdf").read_bytes()
            transfers.append((n, len(body)))
            route.fulfill(content_type="application/pdf", headers={"X-Book-SHA1": rev}, body=body)
        elif cold and path.startswith("/api/"):
            payload = {"/api/library/1": work, "/api/library": [work],
                       "/api/progress/1": {"ratio": 0, "locator": "", "text_anchor": ""},
                       "/api/reader/1/toc": {"items": []}, "/api/ingest/jobs": {"active": 0, "jobs": []}}
            empty = [] if path.endswith(("/history", "/finished", "/monitored", "/books", "/tags",
                                         "/bookmarks/1", "/highlights/1")) else {}
            route.fulfill(json=payload.get(path, empty))
        elif cold:
            file = ROOT / "frontend" / (path.lstrip("/") or "index.html")
            route.fulfill(path=str(file), content_type=mimetypes.guess_type(file)[0])
        else:
            file = ROOT / path.lstrip("/")
            if file.is_file():
                route.fulfill(path=str(file), content_type="text/javascript" if file.suffix in (".js", ".mjs") else "text/plain")
            else:
                route.fulfill(content_type="text/html", body="<!doctype html><style>html,body{margin:0;height:100%}foliate-view{display:block;height:100%}</style>")

    page.route("http://localhost/**", serve)
    if cold:
        check_cold_open(page, mode, release)
        assert not any(key == "range" for key, _ in transfers)
        assert not errors, errors
        page.close()
        return
    page.goto("http://localhost/x")
    page.evaluate("""async () => {
        window.state = await import('/frontend/js/core/state.js')
        window.progress = await import('/frontend/js/progress-bar.js')
        window.indexRequests = 0
        const send = Worker.prototype.postMessage
        Worker.prototype.postMessage = function(message, ...args) {
            if (message.action === 'GetPageIndex') indexRequests++
            return send.call(this, message, ...args)
        }
    }""")
    start = time.monotonic()
    timings = page.evaluate("""async testPreview => {
        window.started = performance.now()
        await caches.delete('reader-pdf-chunks-v1')
        await import('/frontend/vendor/foliate-js/view.js')
        const {makePDF} = await import('/frontend/vendor/foliate-js/pdf.js?v=20261213-4&defer')
        const s = performance.now()
        const url = '/api/reader/1/file?original=1'
        const response = await fetch(url, {method: 'HEAD'})
        window.book = await makePDF({url, response, sha1: response.headers.get('X-Book-SHA1'),
            pagesURL:'/api/reader/1/pdf-pages'})
        const make = performance.now() - s
        window.view = document.createElement('foliate-view')
        document.body.append(view)
        await view.open(book)
        if (testPreview) await book.setPDFOptions({
            theme:'night', bg:'#15171a', fg:'#ddd', imageMode:'dim',
            pdfCrop:true, cropData:{status:'ready', book:[.1,.1,.9,.9], pages:[]},
        })
        state.setView(view)
        progress.buildChapterMarks()
        const open = performance.now() - s
        view.goTo(0)
        return {make, open, toc:book.toc.length, lastSize:book.sections.at(-1).getCachedSize()}
    }""", synthetic and mode == "preview")
    if mode == "preview":
        visible = page.wait_for_function("""() => {
            const doc = view.renderer.getContents().find(x => x.index === 0)?.doc
            const img = doc?.getElementById('pdf-preview')
            if (!img?.complete || !img.naturalWidth || !img.checkVisibility()) return false
            const rect = img.getBoundingClientRect()
            if (rect.width <= 0 || rect.height <= 0) return false
            window.previewNode = img
            // Проверяем каждый кадр до подмены. Медленный рендер не должен
            // на время оставить читателю пустой iframe.
            window.gap = false
            const watch = () => {
                if (img.isConnected && img.checkVisibility({opacityProperty:true,visibilityProperty:true}))
                    requestAnimationFrame(watch)
                else if (!doc.querySelector('#canvas > img, #canvas > canvas')
                        ?.checkVisibility({opacityProperty:true,visibilityProperty:true}))
                    window.gap = true
            }
            requestAnimationFrame(watch)
            // Пока Playwright возвращает результат в Python, фоновый PDF
            // может уже уйти в сеть. Снимаем завершённые GET в самом кадре.
            const bodies = performance.getEntriesByType('resource').filter(entry =>
                new URL(entry.name).pathname.startsWith('/api/reader/1/') && entry.encodedBodySize > 0)
            return {ms:performance.now()-started, bytes:bodies.map(entry => entry.encodedBodySize),
                left:rect.x, width:rect.width,
                filter:img.style.filter, hidden:doc.querySelector('#layers').style.visibility}
        }""", timeout=15000).json_value()
    else:
        page.wait_for_function(FIRST)
    elapsed = time.monotonic() - start
    initial = transfers.copy()
    if mode == "preview":
        elapsed = visible["ms"] / 1000
        initial = transfers[:len(visible["bytes"])]
        assert [size for _, size in initial] == visible["bytes"], (initial, visible)
    downloaded = sum(size for _, size in initial)
    print(mode, timings, f"first {elapsed:.3f}s, {downloaded} bytes, {len(initial)} GET", initial[:15], flush=True)
    assert page.evaluate("indexRequests") == 0
    assert timings["toc"] == len(result["toc"]) > 0
    if mode == "preview":
        assert downloaded <= 2_000_000 and [key for key, _ in initial] == ["metadata", "1.jpg"]
        if synthetic:
            assert visible["ms"] <= 2000, visible
            assert "invert" in visible["filter"] and visible["hidden"] == "hidden", visible
            assert abs(visible["left"] + visible["width"] * .1) < 1, visible
        page.wait_for_function(FIRST)
        vector = page.evaluate("""() => {
            const doc = previewNode.ownerDocument
            return {ms:performance.now()-started, replaced:!previewNode.isConnected, gap:window.gap,
                    visible:doc.querySelector('#canvas > img, #canvas > canvas').checkVisibility(),
                    text:doc.querySelector('.textLayer').textContent.includes('Page 1'),
                    links:doc.querySelectorAll('.annotationLayer a[href]').length}
        }""")
        print("preview", visible, "vector", vector, flush=True)
        assert vector["replaced"] and vector["visible"] and not vector["gap"]
        if synthetic:
            assert vector["ms"] - visible["ms"] >= 500, vector
            assert vector["text"] and vector["links"] >= 2
        assert not any(key == "range" for key, _ in transfers)
    elif mode == "ready":
        assert timings["lastSize"] == {key: result["pages"][-1][key] for key in ("width", "height")}
        assert downloaded <= 2_000_000 and [key for key, _ in transfers] == ["metadata", "preview-pending", 1]
    else:
        assert any(key == "range" for key, _ in transfers)
        assert downloaded < len(data) / 2
        if mode == "missing-page":
            assert ("missing", 0) in transfers
    if synthetic:
        page.wait_for_function('view.renderer.getContents().some(x => x.doc?.querySelector(".annotationLayer a[href]"))')
        assert page.evaluate('view.renderer.getContents().some(x => x.doc?.querySelector(".textLayer")?.textContent.includes("Page 1"))')
        if mode in ("preview", "ready"):
            assert page.evaluate("""() => {
                const doc = view.renderer.getContents().find(x => x.index === 0).doc
                return doc.querySelector('.annotationLayer a[href="https://example.org/"]')
                    && doc.querySelector('.annotationLayer a[href="[1]"]') !== null
            }""")
            assert "Page 2" in page.evaluate('book.sections[1].createDocument().then(doc => doc.body.textContent)')
        if mode == "ready":
            page.set_viewport_size({"width": 601, "height": 700})
            page.evaluate("view.renderer.setAttribute('zoom', 'fit-width')")
            for flow in ["paginated", "scrolled"]:
                page.evaluate("flow => view.renderer.setAttribute('flow', flow)", flow)
                page.wait_for_function(FIRST)
                page.wait_for_function("view.renderer.clientWidth < view.renderer.offsetWidth")
                page.wait_for_timeout(300)
                widths = page.evaluate("[view.renderer.scrollWidth, view.renderer.clientWidth]")
                assert widths[0] == widths[1], (flow, widths)
            page.evaluate("view.renderer.setAttribute('zoom', '2')")
            page.wait_for_function("view.renderer.scrollWidth > view.renderer.clientWidth")
            page.evaluate("view.renderer.setAttribute('zoom', 'fit-page')")
        page.evaluate("view.goTo(book.toc[0].subitems[0].href)")
        page.wait_for_function("view.renderer.index === 1")
        if mode in ("preview", "ready"):
            assert page.evaluate("indexRequests") == 0
            assert not any(key == "range" for key, _ in transfers)
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    signal.alarm(180)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        synthetic = len(sys.argv) == 1
        if synthetic:
            src = root / "synthetic.pdf"
            src.write_bytes(sample_pdf(heavy=True))
        else:
            src = Path(sys.argv[1])
        data = src.read_bytes()
        dest = root / "pages"
        start = time.monotonic()
        result = pdf_pages.build(src, hashlib.sha1(data, usedforsecurity=False).hexdigest(), dest)
        print(f"qpdf {result['count']} pages in {time.monotonic()-start:.3f}s", flush=True)
        start = time.monotonic()
        pdf_previews.render(dest, 1, result["pages"][0])
        assert (dest / "1.jpg").is_file()
        print(f"JPEG 1 in {time.monotonic()-start:.3f}s", flush=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=os.environ.get("CHROME_BIN"),
                                        args=["--no-sandbox"], ignore_default_args=["--hide-scrollbars"])
            modes = ("preview", "ready", "pending", "error", "missing-page") if synthetic else ("preview", "ready", "pending")
            if synthetic:
                measure(browser, "preview", data, dest, result, synthetic, cold=True)
                measure(browser, "ready", data, dest, result, synthetic, cold=True)
            for mode in modes:
                measure(browser, mode, data, dest, result, synthetic)
            browser.close()
