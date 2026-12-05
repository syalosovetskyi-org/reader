"""Выбранный в «Aa» шрифт применяется, даже если книга задаёт свой на блоках.

Software Architecture: The Hard Parts: serif на div главы, и смена шрифта
ничего не меняла (05.12). Код остаётся моноширинным.
Run with Playwright installed: python tests/browser/font_family.py
"""
import asyncio
import io
import threading
import zipfile
import struct
import zlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
CHAPTERS = 2
WORK = dict(id=1, title='Поиск', author='Тест', file_format='epub',
            chapters_count=CHAPTERS, content_updated_at='2026-11-22T00:00:00')


def _png(w=60, h=90):
    raw = b''.join(b'\x00' + b'\x80\x20\x20' * w for _ in range(h))
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


PNG = _png()


def epub():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip')
        z.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
        z.writestr('book.opf', '''<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="uid">test-search</dc:identifier><dc:title>Поиск</dc:title><dc:language>ru</dc:language></metadata><manifest><item id="img" href="cover.png" media-type="image/png"/><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>''' + ''.join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(CHAPTERS)) + '''</manifest><spine>''' + ''.join(f'<itemref idref="c{i}"/>' for i in range(CHAPTERS)) + '</spine></package>')
        z.writestr('nav.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Главы</title></head><body><nav epub:type="toc"><ol>' + ''.join(f'<li><a href="c{i}.xhtml">Глава {i}</a></li>' for i in range(CHAPTERS)) + '</ol></nav></body></html>')
        z.writestr('cover.png', PNG)
        for i in range(CHAPTERS):
            if i == 0:
                z.writestr('c0.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Serif</title><style>#sbo div{font-family:serif} #sbo p.x{font-family:Georgia,serif} #sbo h1{font-family:fantasy} #sbo code{font-family:monospace}</style></head><body><div id="sbo"><div><h1>Head</h1><p>Plain text in a serif block.</p><p class="x">Own font. <code>code <b>b</b></code></p></div></div></body></html>')
                continue
            body = ''.join(f'<p>Chapter {i}, paragraph {j:03d}. ' + 'Plain English text for many pages. ' * 6 + '</p>' for j in range(300))
            if i == 4:
                body += '<p>Тут Ёлка и <i>Каб</i>ба­ла, а ещё Метатрон.</p>'
            if i == 1:
                body += '<p>Тут елка без точек и КАББАЛА заглавными.</p>'
            z.writestr(f'c{i}.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Глава {i}</title></head><body>{body}</body></html>')
    return buf.getvalue()


class QuietHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / 'frontend'), **kwargs)

    def log_message(self, *args):
        pass


async def run(theme):
    server = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    data = epub()
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--no-sandbox'])
        ctx = await browser.new_context(viewport={'width': 1400, 'height': 900}, service_workers='block')
        await ctx.add_init_script("localStorage.setItem('reader.prefs', JSON.stringify({v:3, theme:'%s', fontFamily:'system', fontScale:1, marginLevel:2, columns:1, flow:'paginated'}))" % theme)
        async def api(route):
            path = route.request.url.split('/api/', 1)[1].split('?')[0]
            if path == 'reader/1/file':
                await route.fulfill(body=data, content_type='application/epub+zip', headers={'X-Book-Format': 'epub'}); return
            payload = {}
            if path == 'library/1': payload = WORK
            elif path == 'library': payload = [WORK]
            elif path == 'progress/1': payload = {'ratio': 0, 'locator': '', 'text_anchor': ''}
            elif path.endswith('/history') or path in ('monitored', 'calibre/books', 'bookmarks/1', 'highlights/1', 'progress/finished'): payload = []
            elif path == 'ingest/jobs': payload = {'active': 0, 'jobs': []}
            await route.fulfill(json=payload)
        await ctx.route('**/api/**', api)
        page = await ctx.new_page()
        await page.goto(url + '/?open=1')
        await page.wait_for_function("async () => (await import('/js/core/state.js')).view?.lastLocation?.cfi")
        await page.wait_for_timeout(1500)
        fonts = """async () => { const d = (await import('/js/core/state.js')).view.renderer.getContents()[0].doc
          const f = q => d.defaultView.getComputedStyle(d.querySelector(q)).fontFamily
          return { p: f('p'), own: f('p.x'), h1: f('h1'), code: f('code'), inner: f('code b') } }"""
        for value, name in (('rubik', 'Rubik'), ('noto-sans', 'Noto Sans')):
            await page.evaluate("v => { const s = document.querySelector('#font-family'); s.value = v; s.dispatchEvent(new Event('change', {bubbles: true})) }", value)
            await page.wait_for_timeout(800)
            got = await page.evaluate(fonts)
            for k in ('p', 'own', 'h1'):
                assert name in got[k], (value, k, got)
            assert got['code'] == got['inner'] == 'monospace', got
        print(f'{theme}: шрифт меняется, код моноширинный', flush=True)
        await browser.close()
    server.shutdown()


async def main():
    for t in ('day',):
        await run(t)
    print('font_family: ok')


asyncio.run(main())
