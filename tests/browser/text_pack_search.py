"""Поиск по пакету без Range; точное n-е вхождение; прежний обход для wip.

Запуск: python tests/browser/text_pack_search.py
Только локальная статика и page.route, каждый Range /file задержан на 2 с.
"""
import asyncio
import hashlib
import io
import json
import threading
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
CHAPTERS = 6
QUERY = 'architectural thinking'


def epub():
    out, sections = io.BytesIO(), []
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip')
        z.writestr('META-INF/container.xml', '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr('book.opf', '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
                   '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="uid">text-pack</dc:identifier>'
                   '<dc:title>Пакет</dc:title><dc:language>ru</dc:language></metadata><manifest>'
                   '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                   + ''.join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(CHAPTERS))
                   + '</manifest><spine>' + ''.join(f'<itemref idref="c{i}"/>' for i in range(CHAPTERS)) + '</spine></package>')
        z.writestr('nav.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                   '<head><title>Главы</title></head><body><nav epub:type="toc"><ol>'
                   + ''.join(f'<li><a href="c{i}.xhtml">Глава {i}</a></li>' for i in range(CHAPTERS))
                   + '</ol></nav></body></html>')
        for i in range(CHAPTERS):
            # Каждая секция больше окна Range-кэша: тест не может случайно
            # получить всю книгу при чтении каталога ZIP/первой главы.
            body = f'<p>Первая метка {i}: <em>architectural thinking</em>.</p>'
            body += ''.join(f'<p>Абзац {j}. ' + 'Обычный текст для страниц. ' * 45 + '</p>' for j in range(90))
            body += f'<p>Вторая метка {i}: archi<em>tectural thinking</em>.</p>'
            z.writestr(f'c{i}.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Глава</title></head>'
                       f'<body>{body}</body></html>')
            sections.append({'spine': i, 'text': ''.join(ET.fromstring(f'<body>{body}</body>').itertext())})
    data = out.getvalue()
    return data, {'sha1': hashlib.sha1(data).hexdigest(), 'sections': sections}


class QuietHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / 'frontend'), **kwargs)

    def log_message(self, *args):
        pass  # Логи локальной статики не нужны; ошибки браузера проверяются ниже.


async def run(browser, url, mode):
    data, pack = epub()
    revision = pack['sha1']
    expected_count = 13 if mode == 'context' else 12
    target_result = 10 if mode == 'context' else 9
    if mode == 'context':
        # Эмулируем расхождение DOM и пакета: третье по пакету вхождение
        # должно стать вторым в DOM, по контексту, с объясняющим warning.
        pack['sections'][4]['text'] = 'Лишняя метка: architectural thinking. ' + pack['sections'][4]['text']
    work = dict(id=1, title='Пакет', author='Тест', file_format='epub',
                write_status='wip' if mode == 'wip' else 'done', chapters_count=CHAPTERS)
    ranges, packets, errors, warnings = [], [], [], []
    phase = 'opening'
    context = await browser.new_context(viewport={'width': 1200, 'height': 900}, service_workers='block')
    await context.add_init_script("""
      localStorage.setItem('reader.prefs', JSON.stringify({v:3, theme:'day', fontFamily:'system',
        fontScale:1, marginLevel:2, columns:1, flow:'paginated'}));
      document.addEventListener('reader-opened', () => { window.bookOpened = true });
    """)
    page = await context.new_page()
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('console', lambda m: warnings.append(m.text) if m.type == 'warning' else None)

    async def api(route):
        request = route.request
        path = urlparse(request.url).path.removeprefix('/api/')
        if path == 'reader/1/file':
            value = request.headers.get('range')
            headers = {'Content-Type': 'application/epub+zip', 'X-Book-Format': 'epub', 'X-Book-SHA1': revision}
            if value:
                start, end = map(int, value.removeprefix('bytes=').split('-'))
                end = min(end, len(data) - 1)
                ranges.append((phase, start, end))
                await asyncio.sleep(2)
                await route.fulfill(status=206, body=data[start:end + 1], headers={
                    **headers, 'Content-Range': f'bytes {start}-{end}/{len(data)}'})
            else:
                await route.fulfill(body=data, headers=headers)
            return
        if path == 'reader/1/text-pack':
            packets.append(request.url)
            assert mode != 'wip', 'wip не должен запрашивать пакет'
            assert await page.evaluate('!!window.bookOpened'), 'пакет скачивается только после открытия'
            assert f'rev={revision}' in request.url, 'immutable URL должен содержать текущую редакцию'
            if mode == 'missing':
                await route.fulfill(status=404, json={'detail': 'пакет ещё не готов'})
            else:
                await route.fulfill(json=pack)
            return
        if path == 'reader/1/resume-text':
            await route.fulfill(status=404, json={'detail': 'без превью в этом тесте'})
            return
        payload = {}
        if path == 'library/1': payload = work
        elif path == 'library': payload = [work]
        elif path == 'progress/1': payload = {'ratio': 0, 'locator': '', 'text_anchor': '', 'book_rev': revision}
        elif path == 'progress': payload = {}
        elif path.endswith('/history') or path in ('monitored', 'calibre/books', 'bookmarks/1', 'highlights/1', 'progress/finished'): payload = []
        elif path == 'ingest/jobs': payload = {'active': 0, 'jobs': []}
        elif path == 'reader/1/toc': payload = {'items': []}
        await route.fulfill(json=payload)

    await context.route('**/api/**', api)
    if mode == 'cache':
        await page.goto(url, wait_until='domcontentloaded')
        await page.evaluate("""async pack => {
          const cache = await caches.open('reader-text-packs-v1');
          await cache.put(`/api/reader/1/text-pack?fmt=epub&rev=${pack.sha1}`,
            new Response(JSON.stringify(pack), {headers:{'Content-Type':'application/json'}}));
        }""", pack)
    await page.goto(url + '/?open=1', wait_until='domcontentloaded')
    await page.wait_for_function('!!window.bookOpened', timeout=120000)
    await page.evaluate("async () => { window.rs = await import('/js/core/state.js'); window.tp = await import('/js/core/text-packs.js') }")
    if mode in ('memory', 'cache', 'context'):
        await page.wait_for_function('async () => !!(await tp.textPackFor(rs.view.book))', timeout=15000)
        assert len(packets) == (0 if mode == 'cache' else 1), packets
    elif mode == 'missing':
        for _ in range(100):
            if any('text-pack download' in w for w in warnings):
                break
            await page.wait_for_timeout(50)
        assert any('text-pack download' in w and '404' in w for w in warnings), warnings

    await page.evaluate("""() => {
      window.sectionReads = []; window.sectionLoads = []; window.highlightJobs = 0;
      rs.view.book.sections.forEach((s, i) => {
        const original = s.createDocument;
        s.createDocument = async () => { sectionReads.push(i); return original.call(s) };
        const load = s.load;
        s.load = async () => { sectionLoads.push(i); return load.call(s) };
      });
      const original = rs.view.search.bind(rs.view);
      rs.view.search = async function* (opts) {
        highlightJobs++;
        try { yield* original(opts) } finally { highlightJobs-- }
      };
    }""")
    phase = 'search'
    await page.click('#search-btn')
    await page.fill('#search-input', 'ARCHITECTURAL   THINKING')
    await page.dispatch_event('#search-form', 'submit')
    await page.wait_for_function("count => document.querySelector('#search-meta').textContent === `Найдено: ${count}`",
                                 arg=expected_count, timeout=120000)
    await page.wait_for_function('highlightJobs === 0', timeout=30000)
    results = await page.locator('#search-results .search-result').all_text_contents()
    assert len(results) == expected_count, results
    assert results[target_result].startswith('Глава 4') and 'Вторая метка 4' in results[target_result], results[target_result]
    assert 'Поиск загружает всю книгу' not in await page.locator('#search-meta').text_content()
    if mode in ('memory', 'cache', 'context'):
        assert not [r for r in ranges if r[0] == 'search'], ranges
        assert await page.evaluate('sectionReads') == [], 'пакет не читает секции'
        phase = 'click'
        await page.locator('#search-results .search-result').nth(target_result).click()
        await page.wait_for_function("rs.view.lastLocation?.section?.current === 4", timeout=30000)
        await page.wait_for_function("""() => {
          const doc = rs.view.renderer.getContents().find(c => c.index === 4)?.doc;
          return doc?.getSelection()?.toString() === 'architectural thinking';
        }""", timeout=30000)
        selection = await page.evaluate("""() => {
          const doc = rs.view.renderer.getContents().find(c => c.index === 4).doc;
          const range = doc.getSelection().getRangeAt(0);
          return {text: range.toString(), paragraph: range.startContainer.parentElement.closest('p').textContent};
        }""")
        assert selection == {'text': QUERY, 'paragraph': 'Вторая метка 4: architectural thinking.'}, selection
        assert await page.evaluate('sectionReads') == [], 'повторный createDocument не нужен'
        loads = await page.evaluate('sectionLoads')
        # Секция 0 уже на экране: её повторный load идёт из памяти, без Range.
        # Важно, что из новых секций грузится только целевая.
        assert set(loads) - {0} == {4}, ('клик загружает только целевую секцию', loads, ranges)
        assert [r for r in ranges if r[0] == 'click'], 'целевая секция действительно догружается'
        await page.wait_for_function("!!rs.view.renderer.getContents().find(c => c.index === 4)?.overlayer?.element?.querySelector('rect,path,g *')", timeout=10000)
        if mode == 'context':
            assert any('spine=4' in w and 'в DOM 2' in w and 'вместо 3' in w for w in warnings), warnings
    else:
        assert set(await page.evaluate('sectionReads')) == set(range(CHAPTERS)), 'прежний обход всех секций'
        assert [r for r in ranges if r[0] == 'search'], 'прежний поиск читает секции по Range'
        if mode == 'wip':
            assert packets == [], packets
    assert not errors, errors
    print(json.dumps({'mode': mode, 'results': len(results), 'ranges_during_search':
                      len([r for r in ranges if r[0] == 'search']), 'pack_requests': len(packets)}, ensure_ascii=False))
    await context.close()


async def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--no-sandbox'])
            try:
                for mode in ('memory', 'cache', 'context', 'wip', 'missing'):
                    await run(browser, f'http://127.0.0.1:{server.server_port}', mode)
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    asyncio.run(main())
