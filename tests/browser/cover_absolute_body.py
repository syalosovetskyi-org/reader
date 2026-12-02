"""Обложка с body{position:absolute;width:100%;display:table} видна на первой странице.

В «Страницах» html растянут на все колонки главы, и «100%» у абсолютного body —
вся ширина главы: картинка центровалась на сотой странице, первая была пустой
(Software Architecture: The Hard Parts, 02.12).
Run with Playwright installed: python tests/browser/cover_absolute_body.py

Было: Перевод видимого текста в живом Chromium + foliate. Прод не трогается.
Run with Playwright installed: python tests/browser/translate_visible.py

foliate растягивает iframe главы на всю главу, и «видимое» по окну iframe было
всей главой: в /api/translate уходило 300 абзацев, сервер отвечал 413.
1. В обоих режимах («Страницы», «Лента») запрос — один экран, не глава,
   и в пределах потолков сервера (80 абзацев, 40 000 знаков).
2. Первый запрос — начало главы; абзац на экране подменён переводом.
3. Листание вперёд переводит то, что доехало до экрана.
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
                z.writestr('c0.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Cover</title><style>body{display:table;position:absolute;margin:0!important;height:100%;width:100%;}#Cover{display:table-cell;vertical-align:middle;text-align:center;}img{height:90vh;margin-left:auto;margin-right:auto;}</style></head><body><div id="Cover"><img src="cover.png" alt="cover"/></div></body></html>')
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
        info = await page.evaluate("""async () => { const v = (await import('/js/core/state.js')).view
          const c = v.renderer.getContents()[0]; const img = c.doc.querySelector('img'); const r = img.getBoundingClientRect()
          return { index: c.index, x: r.x, w: r.width, page: v.renderer.page, start: v.renderer.start, size: v.renderer.size, pages: v.renderer.pages } }""")
        assert info['index'] == 0, info
        # Картинка должна быть в видимом окне первой страницы, а не на N-й.
        # x — в координатах документа; у foliate перед ним страница-отступ (page 1 = [0, size)).
        lo = (info['page'] - 1) * info['size']
        assert lo <= info['x'] < lo + info['size'], info
        assert info['pages'] <= 4, ('обложка растянута на страницы', info)
        print(f'{theme}: обложка на первой странице, x={info["x"]:.0f}, страниц {info["pages"]}', flush=True)
        await browser.close()
    server.shutdown()


async def main():
    for t in ('day', 'phosphor'):
        await run(t)
    print('cover_absolute_body: ok')


asyncio.run(main())
