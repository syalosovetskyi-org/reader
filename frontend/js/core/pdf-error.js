// Сообщение остаётся над страницей и кэшем до закрытия или смены книги.
export function showPDFError(host, error, context) {
  console.error(`PDF (${context})`, error)
  let alert = host.querySelector('.pdf-error')
  if (!alert) {
    alert = host.ownerDocument.createElement('div')
    alert.className = 'pdf-error'
    alert.setAttribute('role', 'alert')
    Object.assign(alert.style, {
      position: 'absolute', inset: '10% 8% auto', zIndex: '20',
      background: 'var(--bg)', color: 'var(--fg)', padding: '1em',
      border: '1px solid currentColor', overflowWrap: 'anywhere',
      maxHeight: '70%', overflow: 'auto', whiteSpace: 'pre-line',
    })
    host.append(alert)
  }
  const reason = error?.message || String(error ?? 'Неизвестная ошибка')
  alert.textContent = `Ошибка PDF (${context})\n${reason}\nПопробуйте обновить браузер`
  const close = host.ownerDocument.createElement('button')
  close.textContent = 'Закрыть'
  close.style.display = 'block'
  close.onclick = () => alert.remove()
  alert.append(close)
}
