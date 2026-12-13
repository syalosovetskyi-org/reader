// SW должен различать версии модулей и сохранять полный URL в офлайн-кэше.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
const handlers = {}
const shell = 'reader-shell-v19'
const entries = new Map()
const removed = []
let offline = false
const cache = {
  put: async (req, resp) => entries.set(req.url, resp),
  match: async req => entries.get(req.url),
}
const self = {
  location: { origin: 'https://reader.test' },
  clients: { claim: async () => {} },
  addEventListener: (name, fn) => { handlers[name] = fn },
}
const context = vm.createContext({ self, URL, Response, setTimeout, clearTimeout,
  caches: { open: async name => { assert.equal(name, shell); return cache },
    keys: async () => ['reader-shell-v12', shell, 'reader-books-v1', 'reader-recent-books-v1', 'reader-pdf-chunks-v1'],
    delete: async name => removed.push(name) },
  fetch: async req => {
    if (offline) throw Error('нет сети')
    return { ok: true, status: 200, type: 'basic', redirected: false,
      url: req.url, clone() { return this } }
  },
})
vm.runInContext(readFileSync(new URL('../../frontend/sw.js', import.meta.url), 'utf8'), context)
let activation
handlers.activate({ waitUntil: promise => { activation = promise } })
await activation
assert.deepEqual(removed, ['reader-shell-v12'])
async function request(path) {
  let response
  handlers.fetch({ request: { url: 'https://reader.test' + path, method: 'GET', mode: 'cors' },
    respondWith: promise => { response = promise } })
  return await response
}
const links = '/js/core/reader-links.js'
const online = await request(links)
offline = true
assert.equal(await request(links), online)
offline = false
for (const module of ['pdf.mjs', 'pdf.worker.mjs', 'compat.mjs']) {
  const path = `/vendor/foliate-js/vendor/pdfjs/${module}?v=20261213-1`
  const fresh = await request(path)
  assert.equal(fresh.url, 'https://reader.test' + path)
  offline = true
  assert.equal(await request(path), fresh)
  assert.equal((await request(path.replace('20261213-1', 'old'))).status, 503)
  offline = false
}
console.log('ok: SW версии модулей и удаление старой оболочки')

let rangeResponse
handlers.fetch({ request: { url: 'https://reader.test/api/reader/1/file?original=1', method: 'GET',
  headers: new Headers({Range:'bytes=0-100'}) }, respondWith: promise => { rangeResponse = promise } })
assert.equal((await rangeResponse).url, 'https://reader.test/api/reader/1/file?original=1')
