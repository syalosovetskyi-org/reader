import test from 'node:test'
import assert from 'node:assert/strict'
import { linkify, linkifyDocument, attachReaderLinks } from '../../frontend/js/core/reader-links.js'

function check(text, links) {
  const parts = linkify(text)
  assert.equal(parts.map(p => p.text).join(''), text)
  assert.deepEqual(parts.filter(p => p.href).map(p => p.href), links)
}

test('точный текст, кириллица, несколько ссылок и www', () => {
  const album = 'https://photos.app.goo.gl/LPnBKCEMKVtsmQdK8'
  check('Альбом-гугл 1 - ' + album + ', см. «www.пример.рф/фото»!', [album, 'https://www.пример.рф/фото'])
  check('См. Http://example.org/путь и WWW.EXAMPLE.ORG.', ['Http://example.org/путь', 'https://WWW.EXAMPLE.ORG'])
  check('javascript:alert(1) data:text/plain,abc foo@www.example.org file:///etc/test', [])
})

test('пунктуация и парные скобки', () => {
  const url = 'http://example.org/a_(b(c))?q=x[2]'
  for (const tail of ['.', ',', ';', ':', '!', '?', '»', ')]', '?!).']) check('(' + url + tail, [url])
  check('[https://[::1]]', ['https://[::1]'])
})

test('не заменяет текст внутри ссылки и служебных элементов', () => {
  const nodes = ['a', 'script', 'style', 'textarea'].map(tag => ({
    data: 'https://example.org',
    parentElement: { closest: selector => selector.split(', ').includes(tag) },
  }))
  const doc = { createTreeWalker: () => ({ nextNode: () => nodes.shift() }) }
  globalThis.NodeFilter = { SHOW_TEXT: 4 }
  try {
    linkifyDocument(doc)
    assert.equal(nodes.length, 0)
  } finally { delete globalThis.NodeFilter }
})

test('PDF и EPUB отменяют штатное открытие и разрешают только HTTP(S)', t => {
  const warnings = t.mock.method(console, 'warn', () => {})
  const calls = []
  globalThis.window = { open: (...args) => calls.push(args) }
  t.after(() => { delete globalThis.window })
  for (const format of ['epub', 'pdf']) {
    const view = new EventTarget()
    attachReaderLinks(view, format)
    if (format === 'pdf') view.dispatchEvent(new CustomEvent('load', { detail: { doc: {} } }))
    for (const href_ of ['http://example.org', 'HTTPS://example.org', 'javascript:alert(1)',
      'data:text/html,test', 'file:///tmp/test', 'mailto:test@example.org', 'ftp://example.org', 'https://']) {
      const event = new CustomEvent('external-link', { cancelable: true, detail: { href_ } })
      assert.equal(view.dispatchEvent(event), false)
    }
    assert.deepEqual(calls.splice(0), [
      ['http://example.org', '_blank', 'noopener,noreferrer'],
      ['HTTPS://example.org', '_blank', 'noopener,noreferrer'],
    ])
    const follow = href => view.dispatchEvent(new CustomEvent('link', {
      cancelable: true, detail: { a: { getAttribute: () => href } },
    }))
    for (const href of ['#note', 'chapter.xhtml#note', 'filepos:12', 'kindle:pos:fid:01:off:02']) {
      assert.equal(follow(href), true)
    }
    assert.equal(follow('custom-app:open'), false)
    assert.equal(follow('blob:https://example.org/a'), false)
    assert.equal(calls.length, 0)
  }
  assert.equal(warnings.mock.callCount(), 16)
})

test('CFI внутри и после автоссылки совпадают с исходными смещениями', async t => {
  const CFI = await import('../../frontend/vendor/foliate-js/epubcfi.js')
  globalThis.NodeFilter = { FILTER_ACCEPT: 1, FILTER_REJECT: 2, FILTER_SKIP: 3 }
  t.after(() => { delete globalThis.NodeFilter })
  const doc = { documentElement: { nodeType: 1 }, createRange: () => ({
    setStart(node, offset) { this.startContainer = node; this.startOffset = offset },
    setEnd() {},
  }) }
  function children(parent, ...items) {
    parent.childNodes = items.map(item => Object.assign(
      typeof item === 'string' ? { nodeType: 3, nodeValue: item } : item,
      { parentNode: parent, ownerDocument: doc }))
    return parent.childNodes
  }
  const position = (startContainer, startOffset) => CFI.fromRange({ startContainer, startOffset, collapsed: true })
  const [p] = children(doc.documentElement, { nodeType: 1 })
  const [original] = children(p, 'до www.test.ru после')
  const inside = position(original, 5), after = position(original, 16)
  const [, link, tail] = children(p, 'до ', { nodeType: 1, hasAttribute: k => k === 'data-reader-autolink' }, ' после')
  const [label] = children(link, 'www.test.ru')
  for (const [cfi, node, offset] of [[inside, label, 2], [after, tail, 2]]) {
    assert.equal(position(node, offset), cfi)
    const range = CFI.toRange(doc, CFI.parse(cfi))
    assert.equal(range.startContainer, node)
    assert.equal(range.startOffset, offset)
  }
})
