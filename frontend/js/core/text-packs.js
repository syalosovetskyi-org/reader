// Пакет привязан к фактически открытому EPUB, включая EPUB-версию PDF.
export const TEXT_PACK_CACHE = 'reader-text-packs-v1'
const books = new WeakMap()
let writes = Promise.resolve()

export const textPackEligible = book => !!books.get(book)?.eligible

const keyFor = ({ id, rev }) => `/api/reader/${id}/text-pack?fmt=epub&rev=${encodeURIComponent(rev)}`
function valid(pack, state, book) {
  return pack?.sha1 === state.rev && Array.isArray(pack.sections)
    && pack.sections.length === book.sections.length
    && pack.sections.every((s, i) => s.spine === i && typeof s.text === 'string')
}

function store(state, pack) {
  const update = async () => {
    const cache = await caches.open(TEXT_PACK_CACHE)
    const key = new URL(keyFor(state), location.href).href
    // Одна редакция каждой книги; время последнего чтения хранится в ответе.
    await cache.put(key, new Response(JSON.stringify(pack), { headers: {
      'Content-Type': 'application/json', 'X-Text-Pack-Used': String(Date.now()),
    } }))
    const entries = await Promise.all((await cache.keys()).map(async req => ({
      req, used: Number((await cache.match(req))?.headers.get('X-Text-Pack-Used')) || 0,
    })))
    const old = entries.filter(e => e.req.url !== key)
    const sameBook = new URL(key).pathname
    for (const e of old.filter(e => new URL(e.req.url).pathname === sameBook)) await cache.delete(e.req)
    const others = old.filter(e => new URL(e.req.url).pathname !== sameBook).sort((a, b) => b.used - a.used)
    for (const e of others.slice(9)) await cache.delete(e.req)
  }
  // Вкладки делят один Cache Storage. Web Locks сериализует изменение LRU;
  // без него остаётся очередь текущей вкладки и безопасные cache.delete.
  const task = () => globalThis.navigator?.locks?.request
    ? navigator.locks.request(TEXT_PACK_CACHE, update) : update()
  writes = writes.then(task).catch(e => console.warn(`text-pack cache work=${state.id}:`, e))
  return writes
}

// Только память/Cache Storage. Поиск никогда не инициирует скачивание пакета.
export async function textPackFor(book) {
  const state = books.get(book)
  if (!state?.eligible) return null
  if (state.pack) {
    store(state, state.pack) // Поиск в уже открытой книге тоже обновляет LRU.
    return state.pack
  }
  if (!state.read) state.read = (async () => {
    try {
      const cache = await caches.open(TEXT_PACK_CACHE)
      const hit = await cache.match(keyFor(state))
      if (!hit) return null
      const pack = await hit.json()
      if (!valid(pack, state, book)) throw new Error('редакция или spine пакета не совпадают с книгой')
      state.pack = pack
      await store(state, pack) // touch LRU
      return pack
    } catch (e) {
      console.warn(`text-pack read work=${state.id}:`, e)
      return null
    }
  })().finally(() => { state.read = null })
  return state.read
}

// Вызывается после открытия и раскладки книги, когда сеть уже можно занимать.
export function warmTextPack(work, fmt, rev, book, { signal, current }) {
  const state = { id: work.id, rev, eligible: work.write_status !== 'wip' && fmt === 'epub' && !!rev }
  books.set(book, state)
  if (!state.eligible) return
  ;(async () => {
    if (await textPackFor(book) || !current()) return
    const response = await fetch(keyFor(state), { priority: 'low', signal })
    if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`)
    const pack = await response.json()
    if (!valid(pack, state, book)) throw new Error('редакция или spine пакета не совпадают с книгой')
    if (!current()) return
    state.pack = pack
    await store(state, pack)
  })().catch(e => {
    // Отмена при закрытии книги ожидаема; остальные отказы оставляют поиск по секциям.
    if (e.name !== 'AbortError') console.warn(`text-pack download work=${work.id}:`, e)
  })
}
