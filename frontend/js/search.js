// Поиск по книге — по мере ввода.
//
// Ищем сами по кэшу нормализованного текста секций (core/text-search.js):
// foliate view.search() на каждый запрос заново разбирает все секции и
// сравнивает Intl.Collator-ом посимвольно, и при наборе по букве это секунды
// на каждую букву. Здесь первая буква прогревает кэш, дальше каждый запрос —
// indexOf по готовым строкам. view.search() остаётся только для подсветки
// совпадений в той секции, что сейчас на экране (одна секция — это быстро).
import { $, escapeHtml } from './core/dom.js'
import { view } from './core/state.js'
import { logErr } from './core/log.js'
import { closePanels } from './navigation.js'
import { navigate } from './jumps.js'
import { textWalker } from '../vendor/foliate-js/text-walker.js'
import { normalizeStrs, normalizeQuery, findInSection } from './core/text-search.js'
import { textPackEligible, textPackFor } from './core/text-packs.js'

const DEBOUNCE_MS = 220
const MIN_LIVE_LEN = 2   // одну букву ищем только по Enter: тысячи совпадений бесполезны
const MAX_SHOWN = 300    // больше строк в списке не рисуем, считаем дальше

// ---------- кэш текста секций, отдельно для каждой открытой книги ----------
const caches = new WeakMap() // book → { sections: Map<i, Promise<entry|null>>, labels }

function bookCache(book) {
  let c = caches.get(book)
  if (!c) { c = { sections: new Map(), packed: new Map(), labels: null }; caches.set(book, c) }
  return c
}

function documentText(doc) {
  const { value } = textWalker(doc, function* (strs, makeRange) { yield { strs, makeRange } }).next()
  if (!value) return null
  const raw = value.strs.join('')
  return { sec: normalizeStrs(value.strs), raw, makeRange: value.makeRange }
}

function sectionText(book, i) {
  const c = bookCache(book)
  let p = c.sections.get(i)
  if (!p) {
    p = (async () => {
      const s = book.sections[i]
      if (!s?.createDocument) return null
      return documentText(await s.createDocument())
    })().catch((e) => {
      // Битая секция не должна ронять весь поиск: пишем в лог и считаем её пустой.
      logErr(`поиск: секция ${i} не открылась`, e)
      return null
    })
    c.sections.set(i, p)
  }
  return p
}

// Подписи глав для строк результатов: индекс секции → ближайший пункт оглавления.
async function sectionLabels(book) {
  const c = bookCache(book)
  if (c.labels) return c.labels
  const byIndex = new Map()
  const flat = []
  const walk = (items) => { for (const it of items || []) { flat.push(it); walk(it.subitems) } }
  walk(book.toc)
  for (const it of flat) {
    if (!it.href) continue
    try {
      const r = await book.resolveHref?.(it.href)
      if (r && Number.isInteger(r.index) && !byIndex.has(r.index)) byIndex.set(r.index, it.label || '')
    } catch (e) {
      // Пункт оглавления без цели: подпись возьмётся у предыдущей главы.
      logErr('поиск: пункт оглавления не разрешился', e)
    }
  }
  const labels = []
  let last = ''
  for (let i = 0; i < book.sections.length; i++) {
    if (byIndex.has(i)) last = byIndex.get(i)
    labels.push(String(last).trim())
  }
  c.labels = labels
  return labels
}

const tick = () => new Promise((r) => setTimeout(r, 0))

// Секции по сети (EPUB по Range) грузятся по одной на запрос: по очереди это
// круговая задержка на каждую главу, на телефоне десятки секунд на книгу.
// Держим впереди AHEAD загрузок одновременно; результат всё равно в кэше.
const AHEAD = 6
function sectionAhead(book, i) {
  for (let k = i; k < Math.min(book.sections.length, i + AHEAD); k++) sectionText(book, k)
  return sectionText(book, i)
}

// Прогрев кэша, пока человек только открыл панель и печатает.
let warming = null
function prewarm() {
  const book = view?.book
  if (!book || warming === book) return
  warming = book
  ;(async () => {
    // У дописанной EPUB не запускаем обход только от открытия панели: пакет
    // ещё может скачиваться. Если к запросу его нет, runSearch сделает fallback.
    if (textPackEligible(book)) return
    sectionLabels(book).catch((e) => logErr('поиск: оглавление', e))
    for (let i = 0; i < book.sections.length; i++) {
      if (view?.book !== book) return // книгу закрыли — бросаем
      await sectionAhead(book, i)
      await tick()
    }
  })().catch((e) => logErr('поиск: прогрев', e))
}

// ---------- сам поиск ----------
let searchSeq = 0
let active = null // { terms, book } — что подсвечивать в видимой секции

async function runSearch(q) {
  const seq = ++searchSeq
  const results = $('#search-results')
  const meta = $('#search-meta')
  results.innerHTML = ''
  const book = view?.book
  if (!book) return
  const terms = q.split('|').map((t) => t.trim()).filter(Boolean)
  const needles = terms.map(normalizeQuery).filter(Boolean)
  if (!needles.length) {
    active = null
    view.clearSearch?.()
    meta.textContent = ''
    return
  }
  active = { terms, book }
  const isMulti = needles.length > 1
  const total = book.sections.length
  const pack = await textPackFor(book)
  if (seq !== searchSeq) return
  active.pack = !!pack
  const warn = !pack && book.rangeMode ? 'Поиск загружает всю книгу… ' : ''
  const labels = await sectionLabels(book).catch(e => { logErr('поиск: подписи глав', e); return [] })
  if (seq !== searchSeq) return
  let count = 0
  let shown = 0
  let lastPaint = 0
  for (let i = 0; i < total; i++) {
    let entry
    if (pack) {
      const cached = bookCache(book).packed
      if (!cached.has(i)) {
        const raw = pack.sections[i].text
        cached.set(i, { sec: normalizeStrs([raw]), raw })
      }
      entry = cached.get(i)
    } else entry = await sectionAhead(book, i)
    if (seq !== searchSeq) return
    if (entry) {
      for (let t = 0; t < needles.length; t++) {
        const hits = findInSection(entry.sec, entry.raw, needles[t], MAX_SHOWN - shown + 1)
        const exact = hits.length > MAX_SHOWN - shown
          ? findInSection(entry.sec, entry.raw, needles[t]).length // считаем все, рисуем часть
          : hits.length
        count += exact
        for (const [ordinal, h] of hits.entries()) {
          if (shown >= MAX_SHOWN) break
          const lbl = (labels[i] || '') + (isMulti ? ` [${terms[t]}]` : '')
          results.append(searchResult(lbl, book, i, entry, h,
            pack ? { needle: needles[t], ordinal, count: exact } : null))
          shown++
        }
      }
    }
    // Обновлять подпись и отдавать поток браузеру не на каждой секции, а раз
    // в ~50 мс: ввод не тормозит, а секции из кэша идут подряд без пауз.
    const now = performance.now()
    if (now - lastPaint > 50) {
      lastPaint = now
      meta.textContent = warn + `Поиск… ${Math.round(((i + 1) / total) * 100)}% · найдено ${count}`
      await tick()
      if (seq !== searchSeq) return
    }
  }
  meta.textContent = !count ? 'Ничего не найдено'
    : count > shown ? `Найдено: ${count} (показаны первые ${shown} — уточните запрос)`
      : `Найдено: ${count}`
  highlightVisible()
}

function searchResult(label, book, index, entry, hit, packed) {
  const ex = hit.excerpt
  const a = document.createElement('a')
  a.className = 'search-result'; a.href = '#'
  a.innerHTML =
    (label ? `<span class="sr-label">${escapeHtml(label)}</span>` : '') +
    `<span class="sr-ex">${escapeHtml(ex.pre)}<mark>${escapeHtml(ex.match)}</mark>${escapeHtml(ex.post)}</span>`
  a.addEventListener('click', (ev) => {
    ev.preventDefault()
    if (view?.book !== book) return
    const reader = view
    // В историю попадает исходная позиция, до загрузки целевой секции.
    navigate('search', async () => {
      let rangeEntry = entry, rangeHit = hit
      if (packed) {
        // Рендерер загружает только выбранную секцию. Ищем в её настоящем
        // DOM: в том числе после HTML fallback foliate для невалидного XHTML.
        await reader.goTo(index)
        if (view !== reader || reader.book !== book) return
        const doc = reader.renderer.getContents().find(c => c.index === index)?.doc
        const dom = doc && documentText(doc)
        if (!dom) throw new Error(`секция ${index} недоступна`)
        const hits = findInSection(dom.sec, dom.raw, packed.needle)
        let target = hits[packed.ordinal]
        if (hits.length < packed.count) {
          console.warn(`поиск: spine=${index}, в DOM ${hits.length} вхождений вместо ${packed.count}; выбираю по контексту`)
          target = closestByContext(hits, hit)
        }
        if (!target) throw new Error(`в DOM секции ${index} нет найденного текста`)
        rangeEntry = dom
        rangeHit = target
      }
      const { startIndex, startOffset, endIndex, endOffset } = rangeHit.range
      const cfi = reader.getCFI(index, rangeEntry.makeRange(startIndex, startOffset, endIndex, endOffset))
      return packed ? reader.select(cfi) : reader.goTo(cfi)
    }).catch((e) => logErr(`переход к найденному spine=${index} не удался`, e))
    closePanels()
  })
  return a
}

function closestByContext(hits, original) {
  const clean = s => normalizeQuery(s.replace(/…/g, ''))
  const pre = clean(original.excerpt.pre), post = clean(original.excerpt.post)
  let best = null, bestScore = -1
  for (const hit of hits) {
    const a = clean(hit.excerpt.pre), b = clean(hit.excerpt.post)
    let left = 0, right = 0
    while (left < Math.min(pre.length, a.length) && pre.at(-left - 1) === a.at(-left - 1)) left++
    while (right < Math.min(post.length, b.length) && post[right] === b[right]) right++
    if (left + right > bestScore) { best = hit; bestScore = left + right }
  }
  return best
}

// Подсветка совпадений в секции на экране — силами foliate (он же снимет её
// при clearSearch и перерисует при перелистывании внутри секции).
let hlSeq = 0
let hlIndex = -1
async function highlightVisible() {
  const v = view
  if (!v || !active || active.book !== v.book) return
  const index = v.lastLocation?.section?.current
  if (!Number.isInteger(index)) return
  hlIndex = index
  const my = ++hlSeq
  try {
    // У пакета подсвечиваем уже открытый DOM: повторный createDocument даже
    // для видимой главы мог бы снова запросить её байты по Range.
    const doc = active.pack ? v.renderer.getContents().find(c => c.index === index)?.doc : null
    if (active.pack && !doc) return
    // Список ищет по нормализованной строке; foliate — по сырой. Без схлопывания
    // «ARCHITECTURAL   THINKING» находился в списке, но не подсвечивался.
    const query = active.terms[0].replace(/\s+/g, ' ')
    for await (const r of v.search({ query, index, document: doc })) {
      if (my !== hlSeq || r === 'done') break
    }
  } catch (e) {
    logErr('поиск: подсветка не удалась', e)
  }
}

const watched = new WeakSet()
function watchRelocate() {
  const v = view
  if (!v || watched.has(v)) return
  watched.add(v)
  v.addEventListener('relocate', () => {
    const idx = v.lastLocation?.section?.current
    if (active && idx !== hlIndex) highlightVisible()
  })
}

// ---------- ввод ----------
let timer = null
function schedule(now) {
  clearTimeout(timer)
  const q = $('#search-input').value.trim()
  if (!view) return
  watchRelocate()
  prewarm()
  if (!now && q && normalizeQuery(q).replace(/\|/g, '').length < MIN_LIVE_LEN) {
    searchSeq++ // старый поиск по более длинной строке больше не нужен
    $('#search-meta').textContent = 'Наберите ещё букву — или Enter'
    return
  }
  const run = () => runSearch(q).catch((e) => {
    logErr('поиск не удался', e)
    $('#search-meta').textContent = 'Ошибка поиска: ' + (e?.message || '')
  })
  if (now) run()
  else timer = setTimeout(run, DEBOUNCE_MS)
}

$('#search-form').addEventListener('submit', (e) => { e.preventDefault(); schedule(true) })
$('#search-input').addEventListener('input', () => schedule(false))
$('#search-btn')?.addEventListener('click', () => { if (view) { watchRelocate(); prewarm() } })

// Открыли другую книгу — прошлый запрос к ней не относится.
document.addEventListener('reader-opening', () => {
  searchSeq++; active = null; hlIndex = -1; clearTimeout(timer)
})
