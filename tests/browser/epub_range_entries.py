"""Запись EPUB читается одним запросом, а не кусками по 64 КБ.

Глава 2 «Fundamentals of Software Architecture» — 10 PNG на 4,9 МБ; foliate грузит
их по очереди, и кусками по 64 КБ на телефоне глава не открывалась больше минуты
(05.12.2026). Проверяем байты записей (меньше и больше лимита в 8 МБ, stored и
deflate) и число запросов.
Run with Playwright installed: python tests/browser/epub_range_entries.py
"""
import hashlib, io, os, zipfile
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
entries = {'small.png': os.urandom(2_000_000), 'big.png': os.urandom(9_500_000),
            'text.xhtml': b'<p>abc</p>' * 300_000}
buf = io.BytesIO()
with zipfile.ZipFile(buf, 'w') as z:
    z.writestr('mimetype', 'application/epub+zip')
    for name, data in entries.items():
        z.writestr(name, data, zipfile.ZIP_DEFLATED if name.endswith('xhtml') else zipfile.ZIP_STORED)
data = buf.getvalue()
ranges = []

def serve(route):
    path = urlparse(route.request.url).path
    if path == '/book.epub':
        begin, end = map(int, route.request.headers['range'].removeprefix('bytes=').split('-'))
        end = min(end, len(data) - 1)
        ranges.append((begin, end))
        route.fulfill(status=206, body=data[begin:end + 1], headers={
            'Content-Range': f'bytes {begin}-{end}/{len(data)}', 'Content-Type': 'application/epub+zip'})
        return
    file = ROOT / path.lstrip('/')
    if file.is_file():
        route.fulfill(path=str(file), content_type='text/javascript' if file.suffix in ('.js', '.mjs') else 'application/wasm')
    else:
        route.fulfill(content_type='text/html', body='<!doctype html>')

with sync_playwright() as p:
    browser = p.chromium.launch(args=['--no-sandbox'])
    page = browser.new_page()
    page.route('http://localhost/**', serve)
    page.goto('http://localhost/t')
    got = page.evaluate('''async size => {
        const { HttpRangeReader } = await import('/frontend/js/core/book-range.js')
        const { ZipReader, BlobWriter, configure } = await import('/frontend/vendor/foliate-js/vendor/zip.js')
        configure({ useWebWorkers: false })
        const zip = new ZipReader(new HttpRangeReader('/book.epub', size))
        const out = {}
        for (const e of await zip.getEntries()) {
            if (e.filename === 'mimetype') continue
            const before = window.__n = (window.__n || 0)
            const bytes = new Uint8Array(await (await e.getData(new BlobWriter())).arrayBuffer())
            const h = await crypto.subtle.digest('SHA-1', bytes)
            out[e.filename] = [...new Uint8Array(h)].map(b => b.toString(16).padStart(2, '0')).join('')
        }
        return out
    }''', len(data))
    browser.close()

for name, blob in entries.items():
    assert got[name] == hashlib.sha1(blob).hexdigest(), name
# Данные: 2 МБ одним запросом, 9,5 МБ двумя (> 8 МБ). Текст сжимается в
# несколько КБ и приходит вместе со своим заголовком — без отдельного запроса.
big = [r for r in ranges if r[1] - r[0] + 1 > 65536]
assert len(big) == 3, ranges
off = {i.filename: i.header_offset for i in zipfile.ZipFile(io.BytesIO(data)).infolist()}
assert sum(1 for r in ranges if r[0] <= off['text.xhtml'] + 40 <= r[1]) == 1, ranges
assert len(ranges) <= 9, ranges
print(f'epub_range_entries: ok, {len(ranges)} запросов')
