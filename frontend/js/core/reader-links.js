// Оставляем парные скобки в пути URL, но не закрывающие скобки из прозы.
function trimUrl(raw) {
  let round = 0, square = 0
  for (const c of raw) {
    if (c === '(') round++
    if (c === ')') round--
    if (c === '[') square++
    if (c === ']') square--
  }
  let end = raw.length
  while (end) {
    const c = raw[end - 1]
    if (c === ')' && round < 0) round++
    else if (c === ']' && square < 0) square++
    else if (!'.,;:!?»…”’'.includes(c)) break
    end--
  }
  return raw.slice(0, end)
}

export function linkify(text) {
  const segments = []
  let start = 0
  for (const match of text.matchAll(/(?<![\w@/])(?:https?:\/\/|www\.)[^\s<>"'«»“”]+/gi)) {
    const label = trimUrl(match[0])
    const href = /^www\./i.test(label) ? 'https://' + label : label
    if (!/^https?:\/\/[^/?#]/i.test(href) || (URL.canParse && !URL.canParse(href))) continue
    if (match.index > start) segments.push({ text: text.slice(start, match.index) })
    segments.push({ text: label, href })
    start = match.index + label.length
  }
  if (start < text.length) segments.push({ text: text.slice(start) })
  return segments
}

export function linkifyDocument(doc) {
  const walker = doc.createTreeWalker(doc.body || doc.documentElement, NodeFilter.SHOW_TEXT)
  // Продвигаем walker до замены, чтобы не потерять место и не обходить вставки.
  for (let node = walker.nextNode(); node;) {
    const current = node
    node = walker.nextNode()
    const text = current.data
    // В смешанном регистре хотя бы одна из букв HTTP/WWW заглавная.
    if (text.indexOf('http') < 0 && text.indexOf('www.') < 0
        && !/[HTPW]/.test(text)) continue
    if (current.parentElement?.closest('a, script, style, textarea')) continue
    const parts = linkify(text)
    if (!parts.some(p => p.href)) continue
    const fragment = doc.createDocumentFragment()
    for (const part of parts) {
      if (!part.href) {
        fragment.append(part.text)
        continue
      }
      const a = doc.createElementNS('http://www.w3.org/1999/xhtml', 'a')
      a.setAttribute('data-reader-autolink', '')
      a.setAttribute('href', part.href)
      a.textContent = part.text
      fragment.append(a)
    }
    current.replaceWith(fragment)
  }
}

export function openExternalLink(href) {
  let protocol
  try {
    protocol = new URL(href).protocol
  } catch (error) {
    console.warn('Некорректный URL в книге', error)
    return
  }
  if (protocol !== 'http:' && protocol !== 'https:') {
    console.warn('Читалка заблокировала внешнюю ссылку', href)
    return
  }
  window.open(href, '_blank', 'noopener,noreferrer')
}

export function attachReaderLinks(view, format) {
  if (format !== 'pdf') view.addEventListener('load', ({ detail }) => {
    if (detail.doc) linkifyDocument(detail.doc)
  })
  // Некоторые форматы считают blob: и схемы с дефисом внутренними.
  // Сохраняем адреса позиций MOBI и относительные переходы книги.
  view.addEventListener('link', e => {
    const href = e.detail?.a?.getAttribute('href')?.trim()
    if (!href || /^(?:filepos:|kindle:pos:)/i.test(href) || !/^[a-z][a-z0-9+.-]*:/i.test(href)) return
    e.preventDefault()
    openExternalLink(href)
  })
  // Включая ссылки annotationLayer PDF. Отменяем штатный globalThis.open foliate.
  view.addEventListener('external-link', e => {
    e.preventDefault()
    openExternalLink(e.detail.href_)
  })
}
