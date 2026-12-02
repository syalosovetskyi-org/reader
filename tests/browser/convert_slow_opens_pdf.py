"""Долгая конвертация PDF → EPUB не держит человека на пустом экране.

Сервер отвечает «pending» бесконечно (загруженный VPS, очередь конвертаций).
Читалка должна через ~12 с открыть оригинальный PDF, а не ждать 4 минуты.
Run: python tests/browser/convert_slow_opens_pdf.py
"""
import asyncio
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
WORK = dict(id=1, title='Медленный PDF', author='Тест', file_format='pdf', site='calibre',
            chapters_count=0, content_updated_at='2026-12-01T00:00:00')


def pdf(count=3):
    stream = b'BT /F1 24 Tf 72 700 Td (Hello) Tj ET'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               ('<< /Type /Pages /Kids [' + ' '.join(f'{3+i*2} 0 R' for i in range(count)) + f'] /Count {count} >>').encode()]
    for i in range(count):
        objects += [f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents {4+i*2} 0 R >>'.encode(),
                    b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream']
    data, offsets = bytearray(b'%PDF-1.4\n'), [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    start = len(data)
    data += f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode()
    data += b''.join(f'{n:010} 00000 n \n'.encode() for n in offsets[1:])
    return bytes(data) + f'trailer\n<< /Root 1 0 R /Size {len(offsets)} >>\nstartxref\n{start}\n%%EOF'.encode()


class QuietHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / 'frontend'), **kwargs)

    def log_message(self, *args):
        pass


async def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    data = pdf()
    pending = {'status': 'pending', 'ready': False, 'error': '', 'source_format': 'pdf', 'convertible': True}
    seen = {'convert_post': 0, 'file': 0}
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--no-sandbox'])
        ctx = await browser.new_context(viewport={'width': 900, 'height': 900}, service_workers='block')
        await ctx.add_init_script("localStorage.setItem('reader.prefs', JSON.stringify({v:3, theme:'day', fontFamily:'system', fontScale:1, marginLevel:2, columns:1, flow:'paginated'}))")

        async def api(route):
            req = route.request
            path = req.url.split('/api/', 1)[1].split('?')[0]
            if path == 'reader/1/convert':
                if req.method == 'POST':
                    seen['convert_post'] += 1
                await route.fulfill(json=pending); return
            if path == 'reader/1/file':
                seen['file'] += 1
                headers = {'Content-Type': 'application/pdf', 'X-Book-Format': 'pdf', 'X-Book-SHA1': 'slow',
                           'Accept-Ranges': 'bytes', 'Content-Length': str(len(data))}
                if req.method == 'HEAD':
                    await route.fulfill(status=200, headers=headers, body=b''); return
                rng = req.headers.get('range')
                if rng:
                    b, e = rng.removeprefix('bytes=').split('-')
                    b = int(b); e = min(int(e or len(data) - 1), len(data) - 1)
                    headers.update({'Content-Range': f'bytes {b}-{e}/{len(data)}', 'Content-Length': str(e - b + 1)})
                    await route.fulfill(status=206, headers=headers, body=data[b:e + 1]); return
                await route.fulfill(status=200, headers=headers, body=data); return
            payload = {}
            if path == 'library/1': payload = WORK
            elif path == 'library': payload = [WORK]
            elif path == 'progress/1': payload = {'ratio': 0, 'locator': '', 'text_anchor': ''}
            elif path.endswith('/history') or path in ('monitored', 'calibre/books', 'bookmarks/1', 'highlights/1', 'progress/finished'): payload = []
            elif path == 'ingest/jobs': payload = {'active': 0, 'jobs': []}
            await route.fulfill(json=payload)
        await ctx.route('**/api/**', api)
        page = await ctx.new_page()
        t0 = time.monotonic()
        await page.goto(url + '/?open=1')
        for _ in range(600):  # до 60 с: ждём, пока читалка доберётся до самого файла
            if seen['file']:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_function("async () => (await import('/js/core/state.js')).view?.book", timeout=30000)
        took = time.monotonic() - t0
        assert seen['convert_post'] >= 1, 'конвертацию даже не запросили'
        assert seen['file'] >= 1, 'PDF не запрошен'
        assert took < 25, f'PDF открылся только через {took:.0f} с'
        print(f'convert_slow_opens_pdf: ok, PDF открыт через {took:.1f} с при вечной конвертации')
        await browser.close()
    server.shutdown()


asyncio.run(main())
