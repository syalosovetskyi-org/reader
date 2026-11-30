"""Тёмная тема: светлые подложки вёрстки книги и режимы «Картинки в тёмной теме».

Серж 30.11: врезка «Disclaimer» со светлым фоном в тёмной теме — серое по серому,
а смена «Картинки в тёмной теме» ничего не меняла («Как в теме» и «Приглушить»
давали один фильтр, подложки не трогались вовсе).
Run: python tests/browser/dark_boxes.py (Playwright, из корня репозитория)
"""
import asyncio, threading
from resume_cache import QuietHandler, ThreadingHTTPServer
from playwright.async_api import async_playwright

JS = '''async () => {
  const {prefs}=await import('/js/core/prefs.js'); prefs.fontFamily='system';
  const {applyViewStyles}=await import('/js/reader-core.js');
  const out={};
  for (const [theme, mode] of [['night','theme'],['night','dim'],['night','original'],['day','theme']]) {
    document.documentElement.dataset.theme=theme; prefs.theme=theme; prefs.imageMode=mode;
    let css; applyViewStyles({renderer:{setAttribute(){},getAttribute(){},setStyles(s){css=s}}});
    const frame=document.createElement('iframe'); document.body.append(frame);
    const doc=frame.contentDocument;
    doc.open(); doc.write('<style>.box{background:#ccc;border:1px solid #369} td{background:white}</style>'
      +'<div class="box" id="box"><h2>Disclaimer</h2><p id="p">text</p></div>'
      +'<table><tr><td id="td">cell</td></tr></table><pre id="pre">code</pre>'
      +'<img id="img" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">'); doc.close();
    const st=doc.createElement('style'); st.textContent=css; doc.head.append(st);
    const cs=id=>frame.contentWindow.getComputedStyle(doc.getElementById(id));
    out[theme+'/'+mode]={box:cs('box').backgroundColor, td:cs('td').backgroundColor,
      pre:cs('pre').backgroundColor, img:cs('img').filter, border:cs('box').borderTopColor};
    frame.remove();
  }
  return out;
}'''

async def main():
    s = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    async with async_playwright() as p:
        b = await p.chromium.launch(args=['--no-sandbox'])
        page = await b.new_page()
        await page.route('**/api/**', lambda r: r.fulfill(json=[]))
        await page.goto(f'http://127.0.0.1:{s.server_port}/')
        r = await page.evaluate(JS)
        await b.close()
    s.shutdown()
    clear = 'rgba(0, 0, 0, 0)'
    for k in ('night/theme', 'night/dim'):
        assert r[k]['box'] == clear and r[k]['td'] == clear, (k, r[k])
        assert r[k]['pre'] != clear, ('код сохраняет подложку темы', r[k])
        assert r[k]['border'] == 'rgb(51, 102, 153)', ('рамка врезки остаётся', r[k])
    assert r['night/theme']['img'] != r['night/dim']['img'] != 'none', r
    assert r['night/original']['box'] == 'rgb(204, 204, 204)' and r['night/original']['img'] == 'none', r
    assert r['day/theme']['box'] == 'rgb(204, 204, 204)' and r['day/theme']['img'] == 'none', r
    print('dark_boxes: ok', {k: v['img'] for k, v in r.items()})

asyncio.run(main())
