import assert from 'node:assert/strict'
import { test } from 'node:test'

// Реальные PDFWorker и WorkerMessageHandler с локальной парой портов.
// Браузерный canvas для открытия документа и чтения размеров не нужен.
globalThis.DOMMatrix = class {}
globalThis.fetch = async () => new Response('')
const { WorkerMessageHandler } = await import('../../frontend/vendor/foliate-js/vendor/pdfjs/pdf.worker.mjs')
const { makePDF } = await import('../../frontend/vendor/foliate-js/pdf.js')
let port, crash = false
globalThis.Worker = class {
  constructor() {
    const { port1, port2 } = new MessageChannel()
    port = port1
    port1.terminate = () => { port1.close(); port2.close() }
    if (crash) setImmediate(() => port1.onerror({ message: 'worker startup failed' }))
    else {
      // Как в браузерных тестах с await import(compat): обработчики ещё
      // не установлены. MessageChannel сохраняет ранние запросы в очереди,
      // поэтому отдельно проверяем, что их вообще не отправляли.
      port1.early = []
      const send = port1.postMessage.bind(port1)
      port1.postMessage = (data, ...args) => {
        port1.early.push(data.action)
        send(data, ...args)
      }
      setImmediate(() => {
        port1.postMessage = send
        WorkerMessageHandler.initializeFromPort(port2)
      })
    }
    return port1
  }
}

const file = new File([`%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >> endobj
trailer << /Root 1 0 R /Size 4 >>
%%EOF`], 'page.pdf')

test('PDF ждёт регистрации обработчиков worker перед отправкой запросов', async () => {
  const book = await makePDF(file)
  try {
    assert.deepEqual(port.early, [])
  } finally { await book.destroy() }
})

test('PDF открывается, поздняя ошибка worker доходит до книги', async () => {
  const book = await makePDF(file)
  try {
    assert.deepEqual(await book.sections[0].getSize(), { width: 100, height: 100 })
    const reported = new Promise(resolve => { book.onPDFError = resolve })
    port.dispatchEvent(new MessageEvent('message', { data: { pdfWorkerError: 'worker rejection' } }))
    assert.match((await reported).message, /worker rejection/)
    await assert.rejects(book.sections[0].load(), /worker rejection/)
  } finally { await book.destroy() }
})

test('Ошибка документа и сбой запуска worker отклоняют открытие', async t => {
  await assert.rejects(makePDF(new File(['broken'], 'bad.pdf')), /Invalid PDF/)
  const log = t.mock.method(console, 'error', () => {})
  crash = true
  await assert.rejects(makePDF(file), /worker startup failed/)
  assert.equal(log.mock.callCount(), 1)
})
