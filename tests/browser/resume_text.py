"""Серверный текст раньше медленных Range, точная передача и запрет PUT.

Запуск: python tests/browser/resume_text.py. Только локальная статика и page.route.
"""
import asyncio
import hashlib
import json
import threading
from urllib.parse import urlparse
from http.server import ThreadingHTTPServer

from playwright.async_api import async_playwright
from resume_cache import QuietHandler, WORK, epub


async def run(flow="paginated", move=False, fail=False):
    server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    data = epub()
    revision = hashlib.sha1(data).hexdigest()
    anchor = "Глава 1, абзац 20. Сохраняем место чтения и готовим соседние страницы заранее."
    progress = dict(ratio=.45, locator="epubcfi(/6/4!/4/42/1:0)", text_anchor=anchor,
                    chapter="Глава 1", book_rev=revision, file_format="epub", saved_at=1796460000000)
    import zipfile
    import io
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        html = book.read("c1.xhtml").decode().split("<body>")[1].split("</body>")[0]
    puts, ranges, errors, warnings = [], [], [], []
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        context = await browser.new_context(viewport={"width": 412, "height": 915}, service_workers="block")
        await context.add_init_script("localStorage.setItem('reader.prefs', " + json.dumps(json.dumps(
            dict(v=3, theme="night", fontFamily="system", fontScale=1, marginLevel=2, columns=1, flow=flow))) + ")")
        await context.add_init_script('''
          window.resumeTargets = [];
          const define = customElements.define.bind(customElements);
          customElements.define = (name, element, options) => {
            if (name === 'foliate-view') for (const method of ['init', 'goTo']) {
              const original = element.prototype[method];
              element.prototype[method] = function(target) {
                if (this === window.rs?.view) window.resumeTargets.push(
                  method === 'init' ? target.lastLocation : target);
                return original.call(this, target);
              };
            }
            return define(name, element, options);
          };
        ''')

        async def route_api(route):
            request = route.request
            path = urlparse(request.url).path.removeprefix("/api/")
            if path == "reader/1/file":
                value = request.headers.get("range")
                if not value:
                    # Полная копия начинает собираться после передачи живому view.
                    assert await page.evaluate("!rc.resumePosition() && !!rs.view?.lastLocation?.cfi")
                    await route.fulfill(body=data, headers={"Content-Type": "application/epub+zip",
                        "X-Book-Format": "epub", "X-Book-SHA1": revision})
                    return
                begin, end = map(int, value.removeprefix("bytes=").split("-"))
                end = min(end, len(data) - 1)
                ranges.append([begin, end, False])
                item = ranges[-1]
                await asyncio.sleep(3)
                await route.fulfill(status=206, body=data[begin:end + 1], headers={
                    "Content-Type": "application/epub+zip", "X-Book-Format": "epub",
                    "X-Book-SHA1": revision, "Content-Range": f"bytes {begin}-{end}/{len(data)}"})
                item[2] = True
                return
            if path == "reader/1/resume-text":
                if fail:
                    await route.fulfill(status=404, json={"detail": "тестовый отказ превью"})
                else:
                    await route.fulfill(json={**progress, "spine": 1, "href": "c1.xhtml", "sha1": revision,
                                              "html": html})
                return
            if path == "progress/1" and request.method == "PUT":
                puts.append(request.post_data_json)
            payload = {}
            if path == "library/1": payload = WORK
            elif path == "library": payload = [WORK]
            elif path == "progress/1": payload = progress
            elif path == "progress": payload = {"1": progress}
            elif path.endswith("/history") or path in ("monitored", "calibre/books", "bookmarks/1", "highlights/1"): payload = []
            elif path == "ingest/jobs": payload = {"active": 0, "jobs": []}
            elif path == "reader/1/toc": payload = {"items": []}
            await route.fulfill(json=payload)

        await context.route("**/api/**", route_api)
        page = await context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: warnings.append(m.text) if m.type == "warning" else None)
        await page.goto(f"http://127.0.0.1:{server.server_port}/?open=1", wait_until="domcontentloaded")
        await page.evaluate("async () => { window.rs = await import('/js/core/state.js'); window.rc = await import('/js/core/resume-cache.js') }")
        elapsed = None
        if not fail:
            await page.wait_for_selector("#view-host[data-resume-visible=true] .resume-text", timeout=2000)
            elapsed = await page.evaluate("performance.now()")
            assert elapsed < 3000, elapsed
            assert not any(item[2] for item in ranges), ranges
            assert await page.evaluate("() => { const d=document.querySelector('.resume-text iframe').contentDocument; const p=[...d.querySelectorAll('p')].find(p=>p.textContent.startsWith('Глава 1, абзац 20.')); const r=p.getBoundingClientRect(); return r.top >= -1 && r.top < innerHeight }")
            assert not puts, puts
            # Проверяем защиту и на уходе вкладки в фон до готовности книги.
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            assert not puts, puts
            target = anchor
            if move:
                if flow == "scrolled":
                    await page.locator(".resume-text").hover()
                    await page.mouse.wheel(0, 1100)
                    await page.wait_for_timeout(250)
                else:
                    await page.click("#next-btn")
                    await page.wait_for_timeout(250)
                target = await page.evaluate("rc.resumePosition().text_anchor")
                assert target and not target.startswith("Глава 1, абзац 20."), target
                assert not puts, puts
        else:
            target = anchor
        await page.wait_for_function("() => !rc.resumePosition() && rs.view?.lastLocation?.cfi", timeout=120000)
        await page.wait_for_timeout(1300)
        same_paragraph = await page.evaluate('''target => {
          const loc = rs.view.lastLocation;
          const doc = loc.range.startContainer.ownerDocument;
          const p = [...doc.querySelectorAll('p')].find(p =>
            p.textContent.replace(/\\s+/g, ' ').trim().startsWith(target));
          return !!p && loc.range.intersectsNode(p);
        }''', target)
        assert same_paragraph, (target, await page.evaluate("rs.view.lastLocation.range.toString()"))
        assert await page.evaluate("rs.view.lastLocation.section.current") == 1
        if not move:
            assert not puts, puts
            # Цель при неподвижном превью — исходный CFI, вплоть до смещения.
            assert await page.evaluate("resumeTargets[0]") == progress["locator"]
        if fail:
            assert any("resume-text" in w and "тестовый отказ" in w for w in warnings), warnings
        if move:
            assert puts, "действие пользователя должно сохраниться после передачи"
            assert puts[-1]["locator"] and puts[-1]["text_anchor"]
        assert not errors, errors
        print(json.dumps({"flow": flow, "moved": move, "fallback": fail,
                          "preview_ms": round(elapsed) if elapsed else None,
                          "range_requests": len(ranges), "puts": len(puts), "handoff": True}, ensure_ascii=False))
        await browser.close()
    server.shutdown()


if __name__ == "__main__":
    asyncio.run(run())
    asyncio.run(run(move=True))
    asyncio.run(run("scrolled", move=True))
    asyncio.run(run(fail=True))
