// Серверный текст — ещё один источник страницы общего resume-cache.
import { findRange, positionForFormat } from './position.js'

const normalized = s => (s || '').replace(/\s+/g, ' ').trim()

export function textPreview(data, host, css, onMove) {
  const layer = document.createElement('div')
  layer.className = 'resume-page resume-text'
  layer.setAttribute('aria-label', 'Текст книги у места чтения')
  const frame = document.createElement('iframe')
  frame.title = data.chapter || 'Текст книги'
  frame.setAttribute('sandbox', 'allow-same-origin')
  Object.assign(frame.style, { width: '100%', height: '100%', border: '0', display: 'block' })
  let doc, moved = false, userInput = false, initializing = true, lastTop = 0
  const emit = () => {
    if (!doc || initializing || !moved) return
    // Верхний видимый абзац, а не случайная строка в середине его текста.
    const selector = 'p, h1, h2, h3, h4, h5, h6, li, blockquote, pre, div, section, article'
    const blocks = [...doc.querySelectorAll(selector)].filter(el => !el.querySelector(selector))
    const block = blocks.find(el => el.getBoundingClientRect().bottom > 1 && normalized(el.textContent).length >= 8)
      || doc.body
    const anchor = normalized(block.textContent).split(' ').slice(0, 24).join(' ')
    onMove({ ...data, locator: '', text_anchor: anchor }, { textPreview: true,
      spine: data.spine, sha1: data.sha1, moved: true })
  }
  const scroll = dir => {
    if (!doc) return
    userInput = true
    const before = doc.scrollingElement.scrollTop
    doc.defaultView.scrollBy(0, dir * frame.clientHeight * .85)
    if (doc.scrollingElement.scrollTop !== before) { moved = true; emit() }
  }
  frame.addEventListener('load', () => {
    if (!layer.isConnected) return
    doc = frame.contentDocument
    // Стили подключаем после load: ни шрифт, ни картинки не задерживают текст.
    const style = doc.createElement('style')
    style.textContent = css()
    doc.head.append(style)
    const initial = () => {
      if (moved || !layer.isConnected) return
      const range = findRange(doc.body, normalized(data.text_anchor).toLowerCase())
      if (range) range.startContainer.parentElement?.scrollIntoView({ block: 'start' })
      else if (data.section_fraction) doc.defaultView.scrollTo(0,
        data.section_fraction * (doc.scrollingElement.scrollHeight - frame.clientHeight))
      lastTop = doc.scrollingElement.scrollTop
    }
    initial()
    requestAnimationFrame(() => { initial(); initializing = false })
    doc.fonts?.ready.then(initial).catch(e => console.warn('resume-text: шрифт превью', e))
    const input = () => { userInput = true }
    for (const event of ['pointerdown', 'wheel', 'touchstart']) doc.addEventListener(event, input, { passive: true })
    doc.addEventListener('keydown', e => {
      if (['ArrowRight', 'PageDown', ' ', 'Enter'].includes(e.key)) { e.preventDefault(); scroll(e.shiftKey ? -1 : 1) }
      else if (['ArrowLeft', 'PageUp'].includes(e.key)) { e.preventDefault(); scroll(-1) }
      else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) input()
    })
    doc.addEventListener('scroll', () => {
      const top = doc.scrollingElement.scrollTop
      if (top !== lastTop && userInput && !initializing) { moved = true; emit() }
      lastTop = top
    })
    // Ссылки превью не должны увести iframe на другой документ.
    doc.addEventListener('click', e => { if (e.target.closest('a')) e.preventDefault() })
    host.dataset.resumeVisible = 'true'
    // Картинки — только после показа текста (см. deferImages).
    for (const img of doc.querySelectorAll('img[data-preview-src]')) {
      img.src = img.dataset.previewSrc
      img.removeAttribute('data-preview-src')
    }
  }, { once: true })
  // Дополнительная граница: серверный HTML остаётся инертным даже при ошибке санитайзера.
  frame.srcdoc = `<!doctype html><html><head><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com;">
    <style>html { overflow-anchor:none } body { margin:0; padding:24px 6%; line-height:1.55 } img { max-width:100%;height:auto }</style>
    </head><body>${deferImages(data.html)}</body></html>`
  layer.append(frame); host.append(layer)
  return { turn: scroll, capture: () => {
    // Нативный scroll может ещё ждать очереди событий в момент передачи.
    if (doc && userInput && doc.scrollingElement.scrollTop !== lastTop) moved = true
    emit()
  }, updateStyle: () => {
    if (doc) doc.head.lastElementChild.textContent = css()
  } }
}

export async function previewTarget(view, position, page) {
  if (!page?.textPreview) return position.locator
  if (!page.moved) return positionForFormat(position, 'epub')?.locator || ''
  const doc = await view.book.sections[page.spine]?.createDocument()
  const range = doc && findRange(doc.body, normalized(position.text_anchor).toLowerCase())
  if (!range) throw new Error(`resume-text: абзац не найден в секции ${page.spine}`)
  return view.getCFI(page.spine, range)
}

// Картинки в первом экране грузятся сразу и при loading=lazy, а load рамки ждёт
// их все: на телефонной сети превью «Fundamentals of Software Architecture»
// появлялось через 2,5 с после ответа сервера (7 PNG в начале главы). Адреса
// ставим после показа текста; ширина и высота из атрибутов держат место.
function deferImages(html) {
  const doc = new DOMParser().parseFromString(`<body>${html}</body>`, 'text/html')
  for (const img of doc.querySelectorAll('img[src]')) {
    img.dataset.previewSrc = img.getAttribute('src')
    img.removeAttribute('src')
  }
  return doc.body.innerHTML
}

