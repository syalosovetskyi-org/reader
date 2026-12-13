import assert from 'node:assert/strict'
import { test } from 'node:test'
import { showPDFError } from '../../frontend/js/core/pdf-error.js'

test('Ошибка PDF видна до закрытия, причина выводится текстом', t => {
  const log = t.mock.method(console, 'error', () => {})
  let alert
  const host = {
    querySelector: () => alert,
    append: el => { alert = el },
    ownerDocument: { createElement: () => ({
      style: {}, setAttribute(k,v) { this[k] = v },
      append(child) { this.child = child }, remove() { alert = null },
    }) },
  }
  const error = Error('worker <script>')
  showPDFError(host, error, 'страница 7')
  assert.equal(alert.role, 'alert')
  assert.match(alert.textContent, /страница 7.*worker <script>.*Попробуйте обновить браузер/s)
  assert.deepEqual(log.mock.calls[0].arguments, ['PDF (страница 7)', error])
  const first = alert
  showPDFError(host, 'ошибка модуля', 'открытие книги')
  assert.equal(alert, first)
  assert.match(alert.textContent, /ошибка модуля/)
  alert.child.onclick()
  assert.equal(alert, null)
})
