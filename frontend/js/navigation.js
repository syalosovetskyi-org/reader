// Навигация, панели, жесты/клавиши, полноэкранный, проверка обновлений книги.
import { $, toast } from './core/dom.js'
import { api } from './core/api.js'
import { prefs } from './core/prefs.js'
import { view, currentWork, bookDoc, lastIdx, libWorks, navStack,
         setView, setCurrentWork, setBookDoc, setSelIndex, libMonitored } from './core/state.js'
import { ttsStop } from './tts.js'
import { loadLibrary, updateBookIdentity } from './library.js'
import { openReader, applyViewStyles, disposeReader } from './reader-core.js'
import { isOffline, removeBook, downloadBook } from './core/offline.js'
import { onSelectionChanged, hideSelPopup } from './highlights.js'
import { initProgressBar } from './progress-bar.js'
import { initChrome, attachDoubleTapFullscreen, toggleFullscreen,
         setMoreBadge, setMoreExpanded, updateBookMeta } from './chrome.js'
import { initTranslate, onTranslateDocLoaded } from './translate.js'
import { exitFullscreen, exitMeansBack, takeButtonExit } from './core/fullscreen.js'
import { keyNavAction } from './core/keynav.js'
import { initJumps, navigate } from './jumps.js'
import { renameBook } from './book-identity.js'
import { turnResume } from './core/resume-cache.js'

// ===================== Навигация и панели =====================
// Закрытие читалки → возврат в библиотеку (общая логика для кнопки и popstate).
function closeReader() {
  ttsStop()
  disposeReader()
  // Библиотека не должна остаться в полноэкранном режиме читалки (serg/tasks#902).
  exitFullscreen()
  document.body.classList.remove('reader-open')
  $('#reader').hidden = true
  $('#library').hidden = false
  $('#search-results').innerHTML = ''; $('#search-meta').textContent = ''; $('#search-input').value = ''
  navStack.length = 0
  document.getElementById('reader')?.classList.remove('chrome-hidden')
  setCurrentWork(null); setView(null)
  loadLibrary()
}
$('#back-btn').addEventListener('click', () => {
  // Если открытие книги в истории — откатываемся через history.back(),
  // чтобы кнопка и браузерный «назад» вели себя одинаково (без накопления записей).
  if (history.state && history.state.reader) history.back()
  else closeReader()
})
// Браузерный «назад» из читалки: закрываем читалку, остаёмся на сайте.
window.addEventListener('popstate', () => {
  if (!$('#reader').hidden) closeReader()
})
// Стоим на последней странице текущей главы? Тогда «следующая глава» — то же
// самое, что перелистнуть страницу, и переходом не считается (serg/tasks#3239:
// «нет, если я в конце главы и листаю на следующую страницу в новую главу»).
function atSectionEnd() {
  const r = view?.renderer
  if (!r || view.isFixedLayout) return false
  if (r.scrolled) return r.end >= r.viewSize - 2
  return typeof r.page === 'number' && r.page >= r.pages - 2
}
// Между главами: всегда в НАЧАЛО целевой главы, в любом режиме.
async function gotoChapterStart(dir) {
  if (!view) return
  document.getElementById('reader')?.classList.remove('chrome-hidden')
  if (lastIdx == null) { dir > 0 ? view.next() : view.prev(); return }
  const target = lastIdx + dir
  if (target < 0) return
  const go = async () => {
    try { await view.goTo(String(target)) } catch (e) {
      console.warn('глава ±1: переход по индексу не удался, листаю страницу', e)
      await (dir > 0 ? view.next() : view.prev())
    }
  }
  // С последней страницы вперёд — обычное перелистывание; иначе — переход.
  if (dir > 0 && atSectionEnd()) { await go(); return }
  await navigate('chapter', go)
}
// Шаг листания в «Ленте»: чуть МЕНЬШЕ экрана, чтобы строка, разрезанная краем
// экрана, не терялась: она целиком уезжает наверх следующего экрана. Перекрытие
// ≈ 1.6 строки (читаем реальный line-height книги), с потолком 6–20% высоты.
// В постраничном режиме (колонки) foliate distance игнорирует — там строки не режутся.
function pageStep() {
  const size = view?.renderer?.size || 0
  if (!size) return undefined
  let lh = 0
  try {
    // line-height берём с АБЗАЦА: на body он часто 'normal' (не число), и мы
    // сваливались в грубую оценку fontSize*1.5.
    const win = bookDoc?.defaultView
    const el = bookDoc?.querySelector('p') || bookDoc?.body
    const cs = el && win?.getComputedStyle(el)
    lh = parseFloat(cs?.lineHeight) || (parseFloat(cs?.fontSize) || 0) * 1.5
  } catch { lh = 0 }
  if (!Number.isFinite(lh) || lh <= 0) lh = 0
  const overlap = Math.min(Math.max(lh ? lh * 1.6 : size * 0.1, size * 0.06), size * 0.2)
  return Math.round(size - overlap)
}
function goNext() { if (!turnResume(1)) view?.next(pageStep()) }
function goPrev() { if (!turnResume(-1)) view?.prev(pageStep()) }

$('#prev-btn').addEventListener('click', goPrev)
$('#next-btn').addEventListener('click', goNext)
// Шкала прогресса: перемотка только по зажатию + метки глав (js/progress-bar.js).
// Раньше здесь висел 'input' нативного range — он срабатывал от первого же
// касания, и системный свайп «снизу вверх» уносил позицию чтения.
initProgressBar()
initChrome()
initJumps()
initTranslate()

// Зоны клика по краям — перелистывание.
$('#tap-prev').addEventListener('click', goPrev)
$('#tap-next').addEventListener('click', goNext)

// Внутри iframe координаты относятся ко всей главе, включая скрытые страницы.
function onEdgeClick(e) {
  if (prefs.flow === 'scrolled' || e.defaultPrevented || !e.detail || e.target.closest?.('a, .tap-zone')) return
  const doc = e.currentTarget.ownerDocument || e.currentTarget
  if (doc.getSelection()?.isCollapsed === false) return
  const frame = doc.defaultView.frameElement
  const rect = frame?.getBoundingClientRect()
  const x = frame ? rect.left + e.clientX * rect.width / frame.clientWidth : e.clientX
  if (x < $('#tap-prev').getBoundingClientRect().right) goPrev()
  else if (x > $('#tap-next').getBoundingClientRect().left) goNext()
}
$('#view-host').addEventListener('click', onEdgeClick)

// Клавиатура: стрелки, PageUp/Down, Home/End, пробел и Enter (вниз; с Shift — вверх).
function handleKey(e) {
  if ($('#reader').hidden || !view) return
  // В полях ввода (поиск, заметки) клавиши не перехватываем.
  const t = e.target
  if (e.key === 'Enter' && t?.closest?.('a')) return
  if (t && (t.isContentEditable || /^(input|textarea|select)$/i.test(t.tagName || ''))) return
  const mods = { ctrl: e.ctrlKey || e.metaKey, shift: e.shiftKey, alt: e.altKey, code: e.code }
  // F/А — полный экран; работает и при двух изданиях рядом.
  if (keyNavAction(e.key, mods) === 'fullscreen') {
    if (!e.repeat) toggleFullscreen()
    e.preventDefault()
    return
  }
  // Два издания рядом: клавиши листают половины сами, а не скрытую под ними книгу.
  if (document.body.classList.contains('split-open')) return
  if (view.renderer?.handleScrollKey?.(e)) return
  if (e.defaultPrevented) return
  const action = keyNavAction(e.key, mods)
  if (!action) return
  if (action === 'prev') goPrev()
  else if (action === 'next') goNext()
  else if (action === 'bookStart' || action === 'bookEnd') {
    // Ctrl+Home/End — переход: «Назад» вернёт туда, где читали.
    navigate('edge', () => gotoEdge(action)).catch((err) => console.warn('keynav: край книги', err))
  } else gotoEdge(action)
  e.preventDefault()
}
// Home/End — края ТЕКУЩЕЙ главы, с Ctrl — края КНИГИ (serg/tasks#996).
// anchor 0 — начало секции, 1 — конец: ровно так листает сам foliate (#turnPage
// отдаёт `anchor: prev ? () => 1 : () => 0`).
async function gotoEdge(action) {
  const r = view?.renderer
  const toEnd = action === 'chapterEnd' || action === 'bookEnd'
  const wholeBook = action === 'bookStart' || action === 'bookEnd'
  let index = wholeBook ? null : lastIdx
  if (wholeBook && r) {
    // Нелинейные секции (обложка, колофон) краями книги не считаются — тем же
    // критерием foliate выбирает first/lastSection.
    const secs = r.sections || []
    index = toEnd
      ? secs.findLastIndex(s => s?.linear !== 'no')
      : secs.findIndex(s => s?.linear !== 'no')
  }
  // Индекс неизвестен (relocate ещё не приходил) или renderer не готов —
  // честный фолбэк на прежнее поведение, а не молчаливое «ничего не случилось».
  if (!r || index == null || index < 0) {
    try { await view?.goToFraction(toEnd ? 1 : 0) }
    catch (err) { console.warn('keynav: переход к краю книги не удался', err) }
    return
  }
  try {
    await r.goTo({ index, anchor: () => (toEnd ? 1 : 0) })
  } catch (err) {
    console.warn('keynav: переход к краю главы не удался, иду к краю книги', err)
    try { await view.goToFraction(toEnd ? 1 : 0) }
    catch (err2) { console.warn('keynav: фолбэк тоже не удался', err2) }
  }
}
document.addEventListener('keydown', handleKey)
// Когда фокус внутри книги (iframe), события клавиш ловим и там.
let wheelThrottle = false
function wheelNav(deltaY) {
  if (!view || prefs.flow === 'scrolled') return
  if (wheelThrottle) return
  wheelThrottle = true
  setTimeout(() => { wheelThrottle = false }, 400)
  if (deltaY > 0) goNext(); else goPrev()
}
export function attachKeysToDoc(e) {
  setBookDoc(e.detail.doc)
  setSelIndex(e.detail.index)
  try {
    // Выделение текста → плавающий попап (выделить/перевести/копировать).
    e.detail.doc.addEventListener('pointerup', () => setTimeout(() => onSelectionChanged(e.detail.doc), 10))
    e.detail.doc.addEventListener('selectionchange', () => {
      const s = e.detail.doc.getSelection?.(); if (!s || s.isCollapsed) hideSelPopup()
    })
    e.detail.doc.addEventListener('click', onEdgeClick)
    e.detail.doc.addEventListener('keydown', handleKey)
    e.detail.doc.addEventListener('wheel', (ev) => {
      if (view?.isFixedLayout && view.renderer?.scrolled) return
      if (prefs.flow === 'scrolled') {
        if (ev.deltaY < 0 && (view?.renderer?.start || 0) <= 2) {
          ev.preventDefault(); view.prev(); return
        }
        if (ev.deltaY > 0) {
          const _p = view?.renderer
          const _iH = bookDoc?.defaultView?.innerHeight || 99999
          if (_p && (_p.start + _p.size) >= _iH - 150) {
            ev.preventDefault(); view.next(); return
          }
        }
        return
      }
      ev.preventDefault()
      wheelNav(ev.deltaY)
    }, { passive: false })

    // Жесты «Ленты»: горизонтальный свайп листает главы (влево->предыд., вправо->след.);
    // вертикаль = чтение, смена главы только на доскролле за верх/низ.
    // Двойной тап по центру → полный экран (см. js/chrome.js: намерение
    // отличается от выделения слова по getSelection() после жеста).
    attachDoubleTapFullscreen(e.detail.doc)
    onTranslateDocLoaded(e.detail.doc)

    let _sx = 0, _sy = 0, _st = 0, _lastTY = null
    e.detail.doc.addEventListener('touchstart', (ev) => {
      const t = ev.changedTouches[0]; _sx = t.clientX; _sy = t.clientY; _st = Date.now(); _lastTY = t.clientY
    }, { passive: true })
    e.detail.doc.addEventListener('touchend', (ev) => {
      if (ev.target.closest?.('a') || !view || (view.isFixedLayout && view.renderer?.scrolled)) return
      // Щипок (масштаб PDF, js/pdf-zoom.js) — не свайп по страницам.
      if (ev.touches.length || Date.now() < (view.renderer?.pinchUntil || 0)) return
      const t = ev.changedTouches[0]
      const dx = t.clientX - _sx, dy = t.clientY - _sy
      if (Date.now() - _st > 900) return
      const ax = Math.abs(dx), ay = Math.abs(dy)
      // Горизонталь: у PDF по страницам (главы оглавления там — десятки страниц),
      // у текстовых книг — между главами (в начало). Влево=след., вправо=пред.
      if (ax > 40 && ax > ay * 1.2) {
        if (view.isFixedLayout) { dx < 0 ? goNext() : goPrev(); return }
        dx < 0 ? gotoChapterStart(1) : gotoChapterStart(-1); return
      }
      // Вертикаль в «Ленте» только на краях: верх -> конец пред. главы, низ -> начало след.
      if (prefs.flow === 'scrolled' && ay > 60 && ay > ax * 1.2) {
        const p = view?.renderer
        if (dy > 0 && (p?.start || 0) <= 2) { view.prev(); return }
        if (dy < 0 && p && (p.start + p.size) >= p.viewSize - 2) { view.next(); return }
      }
    }, { passive: true })


  } catch (error) { console.error('Обработчики главы', error) }
}
$('#view-host').addEventListener('wheel', (e) => {
  if ($('#reader').hidden || !view || prefs.flow === 'scrolled') return
  e.preventDefault()
  wheelNav(e.deltaY)
}, { passive: false })

// Переприменять раскладку при изменении размера окна (особенно ширину «ленты»).
//
// ТОЛЬКО при смене ШИРИНЫ, и это не микрооптимизация. На телефоне Chrome прячет и
// показывает адресную строку прямо во время скролла — прилетает resize с той же
// шириной, applyViewStyles() выставляет атрибуты рендерера, foliate дёргает
// render(), а render() заканчивается scrollToAnchor(старый якорь) и возвращает
// читателя назад (vendor/foliate-js/paginator.js). Снаружи это выглядит так:
// «скроллится вниз, а потом будто пружинкой выстреливает назад» — главная жалоба
// по чтению с телефона. Раскладка зависит от ширины (max-inline-size считается из
// clientWidth), высота адресной строки на неё не влияет — значит и пересобирать
// нечего.
let resizeTimer = null
let lastViewWidth = null
window.addEventListener('resize', () => {
  const w = $('#view-host')?.clientWidth || 0
  if (w === lastViewWidth) return
  lastViewWidth = w
  clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => { if (!$('#reader').hidden && view) applyViewStyles(view, { onlyIfChanged: true }) }, 200)
})

export function openPanel(id) {
  closePanels(); $(id).hidden = false; $('#panel-overlay').hidden = false
  if (id === '#more-panel') setMoreExpanded(true)
  if (id === '#toc-panel') scrollTocToCurrent()
}

// Оглавление открывается НА ТЕКУЩЕЙ главе (serg/tasks#1079). На книге в 181
// главу список всегда начинался с титульной страницы, и читающий двенадцатую
// главу искал себя прокруткой. Считаем через getBoundingClientRect, а не
// scrollIntoView: нужен именно центр панели, и скроллиться должна панель.
function scrollTocToCurrent() {
  const list = $('#toc-list')
  if (!list) return
  const center = () => {
    const cur = list.querySelector('a[aria-current="true"]')
    if (!cur) { list.scrollTop = 0; return }
    const box = list.getBoundingClientRect()
    const item = cur.getBoundingClientRect()
    list.scrollTop += (item.top - box.top) - (box.height - item.height) / 2
  }
  // Сразу — hidden снят синхронно, и getBoundingClientRect уже честный.
  // Повтор через setTimeout, а НЕ requestAnimationFrame: в неактивной вкладке
  // rAF не вызывается вообще, и оглавление оставалось в начале списка;
  // второй проход ловит доехавшие шрифты/высоты строк.
  center()
  setTimeout(center, 0)
}
export function closePanels() {
  $('#toc-panel').hidden = true; $('#settings-panel').hidden = true
  $('#jumps-panel').hidden = true
  $('#search-panel').hidden = true; $('#bm-panel').hidden = true
  $('#hl-panel').hidden = true; $('#more-panel').hidden = true
  $('#panel-overlay').hidden = true
  setMoreExpanded(false)
}
$('#toc-btn').addEventListener('click', () => openPanel('#toc-panel'))
$('#more-btn')?.addEventListener('click', () => openPanel('#more-panel'))
$('#settings-btn').addEventListener('click', () => openPanel('#settings-panel'))
$('#fs-btn')?.addEventListener('click', toggleFullscreen)
// Когда страница последний раз меняла видимость: гашение экрана телефона и уход
// вкладки в фон снимают полноэкранный режим так же, как системное «назад»
// (serg/tasks#927), и отличить одно от другого можно только по этому соседству.
let lastVisibilityAt = 0
document.addEventListener('visibilitychange', () => { lastVisibilityAt = Date.now() })

document.addEventListener('fullscreenchange', () => {
  const on = !!document.fullscreenElement
  const b = $('#fs-btn'); if (b) { b.textContent = on ? '✖' : '⛶'; b.title = on ? 'Выйти из полного экрана' : 'Полный экран' }
  // Смена режима меняет высоту окна, а прокрутка документа, набранная в другом
  // режиме, срезала верх читалки: у body.reader-open прокрутки нет, вернуть её
  // было нечем (serg/tasks#902). Сбрасываем; книгу переложит обработчик resize.
  window.scrollTo(0, 0)
  const byButton = takeButtonExit()
  if (on) return
  const readerOpen = !$('#reader').hidden
  const coarse = !!window.matchMedia?.('(pointer: coarse)').matches
  const decide = () => exitMeansBack({
    readerOpen, byButton, coarse,
    docHidden: document.visibilityState === 'hidden',
    msSinceVisibilityChange: lastVisibilityAt ? Date.now() - lastVisibilityAt : null,
  })
  if (!decide()) return
  // Решение откладываем на кадр-другой: при блокировке экрана Android иногда
  // присылает fullscreenchange РАНЬШЕ visibilitychange, и в этот момент выход
  // ещё неотличим от «назад». Через 250 мс страница уже помечена скрытой, и
  // проверка отвечает верно. Для настоящего «назад» задержка незаметна: это
  // переход к библиотеке, а не отклик на палец (serg/tasks#927).
  setTimeout(() => {
    if (!decide()) return
    if ($('#reader').hidden) return  // книгу закрыли без нас, пока ждали
    // Системное «назад» в полноэкранном режиме браузер потратил на выход из него —
    // доводим до библиотеки тем же одним нажатием (serg/tasks#903).
    if (history.state && history.state.reader) history.back()
    else closeReader()
  }, 250)
})
// Состояние проверки новых глав: подпись в строке меню + точка на кнопке ⋮.
// 'checking' и 'ok' точку не ставят: она значит «есть что посмотреть».
function updState(state, note, title) {
  const btn = $('#update-btn'); if (!btn) return
  btn.dataset.state = state
  btn.disabled = state === 'checking'
  const st = $('#update-state'); if (st) st.textContent = note || ''
  btn.title = title || ''
  setMoreBadge(state === 'new' ? 'new' : state === 'err' ? 'err' : '')
}
export function updReset() {
  updState('', '', 'Проверить новые главы')
}
$('#update-btn').addEventListener('click', async () => {
  const btn = $('#update-btn')
  if (btn.dataset.state === 'checking' || !currentWork) return
  updState('checking', 'Проверяем…', 'Проверяем…')
  const workId = currentWork?.id
  try {
    if (!libMonitored.has(workId) && currentWork.source_url) {
      await api.post('/api/monitored', { url: currentWork.source_url })
      libMonitored.add(workId)
    }
    const res = await api.post(`/api/monitored/check/${workId}`)
    if (res.error) {
      const emsg = res.error === 'not_monitored' ? 'Книга не отслеживается' : `Ошибка: ${res.error}`
      updState('err', 'ошибка', emsg)
      toast(emsg, 'err')
      setTimeout(updReset, 3500)
      return
    }
    const gained = res.refetched && (res.chapters || 0) > (res.chapters_before || 0)
    if (res.kept_existing) {
      updState('ok', 'актуально', 'Зеркала не дали копии полнее')
      toast('Зеркала не дали копии полнее — книга оставлена как есть', 'info')
    } else if (gained || res.downloaded) {
      const n = gained ? res.chapters : res.chapters_found
      updState('new', `${n} гл.`, `Загружено (${n} гл.)`)
      toast(`Загружено глав: ${n} — открываю обновлённую книгу`, 'ok')
      // Освежаем офлайн-копию: openReader читает cache-first, и без
      // переустановки записи открылся бы СТАРЫЙ файл, а не докачанный.
      if (isOffline(workId)) {
        try { await removeBook(workId); await downloadBook(workId) } catch { /* офлайн-копия снята, книга откроется из сети */ }
      }
    } else if (res.has_update) {
      updState('err', 'ошибка', 'Обновление есть, но скачать не удалось')
      toast('Обновление есть, но скачать не удалось. Попробуйте позже.', 'err')
    } else if (res.refetched) {
      updState('ok', 'актуально', 'Проверены все зеркала')
      toast('Проверены все зеркала — полнее копии нет', 'info')
    } else {
      updState('ok', 'актуально', 'Новых глав нет')
      toast('Новых глав нет — книга актуальна', 'info')
    }
    // Всегда перезагружаем epub: он мог обновиться плановым чеком пока книга была открыта
    await loadLibrary()
    const freshWork = libWorks.find(w => w.id === workId)
    if (freshWork) { await openReader(freshWork); return }
  } catch {
    updState('err', 'ошибка', 'Ошибка проверки')
    toast('Не удалось проверить обновления (сеть?)', 'err')
  }
  setTimeout(updReset, 3500)
})
$('#search-btn').addEventListener('click', () => { openPanel('#search-panel'); $('#search-input').focus() })
$('#panel-overlay').addEventListener('click', closePanels)

$('#reader-rename').addEventListener('click', () => {
  const work = currentWork
  if (!work) return
  closePanels()
  renameBook(work, (saved) => {
    Object.assign(work, saved)
    updateBookIdentity(saved)
    if (currentWork?.id === work.id) updateBookMeta(work)
  })
})
