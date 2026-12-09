// Кто вошёл (serg/tasks#3615). Идентичность ставит nginx (X-Reader-User), фронт
// её не передаёт — он только спрашивает GET /api/me, чтобы:
//  1) спрятать разделы владельца (класс html.not-owner, см. theme.css);
//  2) не показать чужое после смены пользователя в том же браузере: снимки
//     библиотеки в localStorage, ответы API в Cache Storage service worker'а,
//     сохранённые офлайн книги и пакеты текста — всё это ключевано по книге, а
//     не по человеку. При смене email всё пользовательское стирается ДО первого
//     рендера (модуль с top-level await грузится первым из app.js).
// Офлайн (/api/me не ответил) — оставляем как есть: проверить некому, а стереть
// офлайн-книги без сети значило бы лишить человека чтения.
import { logErr } from './log.js'

const USER_KEY = 'reader.user.v1'
// Настройки устройства, а не данные человека — переживают смену пользователя.
const KEEP_LS = new Set([
  USER_KEY, 'reader.device.v1', 'reader.prefs', 'reader.pdfZoom.v1',
  'reader:pdf-as-epub', 'reader:vpdebug', 'reader:dlCollapsed',
])

export let me = null

async function purgeUserData() {
  try {
    for (const k of Object.keys(localStorage)) {
      if (!KEEP_LS.has(k)) localStorage.removeItem(k)
    }
  } catch (e) { logErr('user switch: localStorage', e) }
  try {
    if (self.caches) {
      for (const name of await caches.keys()) {
        // Оболочка (html/js/css) одна на всех; всё остальное — данные человека.
        if (!name.startsWith('reader-shell')) await caches.delete(name)
      }
    }
  } catch (e) { logErr('user switch: Cache Storage', e) }
  try {
    if (self.indexedDB && indexedDB.databases) {
      for (const db of await indexedDB.databases()) {
        if (db.name) indexedDB.deleteDatabase(db.name)
      }
    }
  } catch (e) { logErr('user switch: IndexedDB', e) }
}

async function init() {
  let resp
  try {
    resp = await fetch('/api/me', { cache: 'no-store', credentials: 'same-origin' })
  } catch (e) {
    logErr('/api/me недоступен (офлайн?)', e)
    return
  }
  if (!resp.ok) {
    logErr('/api/me', new Error(`HTTP ${resp.status}`))
    return
  }
  me = await resp.json()
  document.documentElement.classList.toggle('not-owner', !me.is_owner)
  document.documentElement.classList.toggle('no-calibre', !me.calibre)
  let prev = null
  try { prev = localStorage.getItem(USER_KEY) } catch (e) { logErr('user key read', e) }
  // prev пуст — браузер ещё не помечен (первый заход после выкатки). Данные в
  // нём, если есть, — владельца (до разделения читалка была только его), так что
  // для владельца их сохраняем, а для другого пользователя стираем.
  if ((prev && prev !== me.email) || (!prev && !me.is_owner)) await purgeUserData()
  try { localStorage.setItem(USER_KEY, me.email) } catch (e) { logErr('user key write', e) }
}

await init()
