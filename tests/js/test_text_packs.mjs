// Cache Storage: редакция, wip, скачивание после открытия и LRU на 10 книг.
import assert from 'node:assert/strict'
import { warmTextPack, textPackFor, TEXT_PACK_CACHE } from '../../frontend/js/core/text-packs.js'

globalThis.location = { href: 'https://reader.test/' }
const entries = new Map(), requests = [], warnings = []
const key = value => new URL(value.url || value, location.href).href
const cache = {
  async match(value) { return entries.get(key(value))?.clone() },
  async put(value, response) { entries.set(key(value), response.clone()) },
  async delete(value) { return entries.delete(key(value)) },
  async keys() { return [...entries.keys()].map(url => new Request(url)) },
}
globalThis.caches = { async open(name) { assert.equal(name, TEXT_PACK_CACHE); return cache } }
const packFor = rev => ({ sha1: rev, sections: [{ spine: 0, text: 'Текст книги' }] })
globalThis.fetch = async (url, opts) => {
  requests.push({ url, opts })
  return new Response(JSON.stringify(packFor(new URL(url, location.href).searchParams.get('rev'))))
}
const oldWarn = console.warn, oldNow = Date.now
console.warn = (...args) => warnings.push(args.join(' '))
let now = 0
Date.now = () => ++now
const tick = () => new Promise(resolve => setImmediate(resolve))
const book = () => ({ sections: [{}] })
async function opened(id, rev = 'rev1', status = 'done', fmt = 'epub', current = true) {
  const b = book()
  warmTextPack({ id, write_status: status }, fmt, rev, b, { current: () => current })
  await tick()
  return b
}

try {
  for (let id = 1; id <= 11; id++) {
    const b = await opened(id)
    assert.deepEqual(await textPackFor(b), packFor('rev1'))
  }
  assert.equal(entries.size, 10)
  assert.ok(![...entries.keys()].some(url => new URL(url).pathname === '/api/reader/1/text-pack'))
  assert.ok(requests.every(r => r.opts.priority === 'low'))

  const before = requests.length
  // Новый объект книги получает пакет из Cache Storage и поднимает его в LRU.
  const cached = await opened(2)
  assert.deepEqual(await textPackFor(cached), packFor('rev1'))
  assert.equal(requests.length, before)
  await opened(12)
  assert.equal(entries.size, 10)
  assert.ok([...entries.keys()].some(url => new URL(url).pathname === '/api/reader/2/text-pack'))
  assert.ok(![...entries.keys()].some(url => new URL(url).pathname === '/api/reader/3/text-pack'))

  const revised = await opened(2, 'rev2')
  assert.deepEqual(await textPackFor(revised), packFor('rev2'))
  assert.equal([...entries.keys()].filter(url => new URL(url).pathname === '/api/reader/2/text-pack').length, 1)
  assert.ok([...entries.keys()].some(url => url.includes('/2/text-pack?fmt=epub&rev=rev2')))

  const noFetch = requests.length
  assert.equal(await textPackFor(await opened(2, 'rev2', 'wip')), null)
  assert.equal(await textPackFor(await opened(20, 'rev1', 'done', 'pdf')), null)
  assert.equal(await textPackFor(await opened(20, 'rev1', 'done', 'epub', false)), null)
  assert.equal(requests.length, noFetch)

  // Повреждённая/чужая редакция в Cache Storage не попадает в поиск.
  await cache.put('/api/reader/25/text-pack?fmt=epub&rev=rev1', new Response(JSON.stringify(packFor('old'))))
  const repaired = await opened(25)
  assert.deepEqual(await textPackFor(repaired), packFor('rev1'))
  assert.ok(warnings.some(w => w.includes('work=25') && w.includes('редакция')))

  // Отказ сети оставляет fallback и видимый warning, без unhandled rejection.
  globalThis.fetch = async () => new Response('пакет готовится', { status: 404 })
  const missing = await opened(30)
  assert.equal(await textPackFor(missing), null)
  assert.ok(warnings.some(w => w.includes('work=30') && w.includes('404')))
} finally {
  console.warn = oldWarn
  Date.now = oldNow
}
console.log('test_text_packs: ok')
