import { openPDFSource, checkPDFResponse, CHUNK_SIZE, prefetchPages } from './pdf-range.js'
import { unionBoxes, fullBox, darkTheme, applyTheme, imageBoxes, imageBlendDelta, imageModeBlend } from './pdf-appearance.js?v=20261213-1'
const pdfjsPath = path => new URL(`vendor/pdfjs/${path}`, import.meta.url).toString()

// Менять при обновлении PDF.js или compat, вместе с импортами compat.
export const PDFJS_BUILD = '20261213-1'
import './vendor/pdfjs/compat.mjs?v=20261213-1'
const workerSrc = pdfjsPath(`pdf.worker.mjs?v=${PDFJS_BUILD}`)
let pdfjsLib
const loadLibrary = async () => {
    if (pdfjsLib) return
    await import('./vendor/pdfjs/pdf.mjs?v=20261213-1')
    pdfjsLib = globalThis.pdfjsLib
    pdfjsLib.GlobalWorkerOptions.workerSrc = workerSrc
}
// Прямой импорт сохраняет доступ к глобальному pdfjsLib. Читалка с
// ?defer открывает метаданные и JPEG до скачивания самого движка.
if (!new URL(import.meta.url).searchParams.has('defer')) await loadLibrary()

const fetchText = async url => await (await fetch(url)).text()

// https://raw.githubusercontent.com/mozilla/pdf.js/refs/tags/v5.5.207/web/text_layer_builder.css
// https://raw.githubusercontent.com/mozilla/pdf.js/refs/tags/v5.5.207/web/annotation_layer_builder.css
let layerCSS
async function loadLayerCSS() {
    if (layerCSS == null) layerCSS = (await Promise.all([
        fetchText(pdfjsPath('text_layer_builder.css')),
        fetchText(pdfjsPath('annotation_layer_builder.css')),
    ])).join('\n')
}

const layoutPage = (doc, size, zoom, box, options) => {
    doc.body.style.background = options.theme === 'day' ? 'white' : (options.bg || 'white')
    const scale = zoom * devicePixelRatio
    doc.documentElement.style.transform = `scale(${1 / devicePixelRatio})`
    doc.documentElement.style.transformOrigin = 'top left'
    doc.documentElement.style.setProperty('--scale-factor', scale)
    const viewport = { width: size.width * scale, height: size.height * scale }
    // Явная подложка нужна для смешивания canvas, включая пустые страницы.
    doc.body.style.width = `${viewport.width}px`
    doc.body.style.height = `${viewport.height}px`
    doc.body.style.isolation = 'isolate'
    const layers = doc.querySelector('#layers')
    layers.style.position = 'absolute'
    layers.style.left = `${-box.left * viewport.width}px`
    layers.style.top = `${-box.top * viewport.height}px`
    doc.documentElement.style.overflow = 'hidden'
    const preview = doc.querySelector('#pdf-preview')
    if (preview) {
        const dark = darkTheme(options.theme)
        // Пока нет списка графических операторов, фильтр действует на весь
        // снимок. После рендера applyTheme учитывает маски отдельных картинок.
        Object.assign(preview.style, {
            position: 'absolute', top: layers.style.top, left: layers.style.left,
            width: doc.body.style.width, height: doc.body.style.height,
            filter: dark ? `invert(1) hue-rotate(180deg) brightness(${.4 + .6 * options.getImageBlend()})` : 'none',
            mixBlendMode: dark ? 'screen' : 'multiply',
        })
    }
}

async function showPreview(doc, url, signal) {
    const controller = new AbortController()
    const abort = () => controller.abort()
    signal.addEventListener('abort', abort, { once: true })
    // Недоступное превью не должно задерживать обычную загрузку страницы.
    const timer = setTimeout(abort, 1500)
    let src
    try {
        const response = await fetch(url, { signal: controller.signal, credentials: 'same-origin', redirect: 'manual' })
        if (response.status === 202) return false
        checkPDFResponse(response)
        if (!response.headers.get('Content-Type')?.startsWith('image/'))
            throw new Error('Вместо превью получен другой формат')
        src = URL.createObjectURL(await response.blob())
        const img = doc.createElement('img')
        img.id = 'pdf-preview'
        img.alt = ''
        img.src = src
        await img.decode()
        if (!doc.defaultView?.frameElement?.isConnected || signal.aborted) return false
        doc.body.append(img)
        doc.querySelector('#layers').style.visibility = 'hidden'
        return true
    } catch (error) {
        console.warn('PDF: превью страницы', url.pathname, error)
        return false
    } finally {
        clearTimeout(timer)
        signal.removeEventListener('abort', abort)
        if (src) URL.revokeObjectURL(src)
    }
}

const render = async (page, doc, zoom, options) => {
    if (!doc.querySelector('#pdf-layer-css')) {
        const style = doc.createElement('style')
        style.id = 'pdf-layer-css'
        style.textContent = layerCSS
        doc.head.append(style)
    }
    const viewport = page.getViewport({ scale: zoom * devicePixelRatio })
    const layers = doc.querySelector('#layers')
    doc.querySelector('.textLayer').replaceChildren()
    doc.querySelector('.annotationLayer').replaceChildren()

    // the canvas must be in the `PDFDocument`'s `ownerDocument`
    // (`globalThis.document` by default); that's where the fonts are loaded
    const canvas = document.createElement('canvas')
    canvas.height = viewport.height
    canvas.width = viewport.width
    let pageImage = canvas
    const canvasContext = canvas.getContext('2d')
    await page.render({ canvasContext, viewport }).promise
    doc.querySelector('#image-original')?.remove()
    doc.imageWheelHandler = null
    if (darkTheme(options.theme) || ['sepia', 'gray', 'grey'].includes(options.theme)) {
        const parseColor = value => {
            const ctx = document.createElement('canvas').getContext('2d')
            ctx.fillStyle = value
            ctx.fillRect(0, 0, 1, 1)
            return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
        }
        const dark = darkTheme(options.theme)
        const colors = { dark, bg: parseColor(options.bg || '#ffffff'), fg: parseColor(options.fg || '#dddddd') }
        const pixels = canvasContext.getImageData(0, 0, canvas.width, canvas.height)
        const boxes = dark ? imageBoxes(await page.getOperatorList(), pdfjsLib.OPS, viewport.transform) : []
        // Однобайтная маска позволяет перекрасить текст и картинки за один проход.
        const mask = boxes.length ? new Uint8Array(canvas.width * canvas.height) : null
        for (const b of boxes) {
            const left = Math.max(0, Math.floor(b.left)), right = Math.min(canvas.width, Math.ceil(b.right))
            if (left >= right) continue
            for (let y = Math.max(0, Math.floor(b.top)); y < Math.min(canvas.height, Math.ceil(b.bottom)); y++)
                mask.fill(1, y * canvas.width + left, y * canvas.width + right)
        }
        applyTheme(pixels.data, colors, mask)
        if (dark && boxes.length) {
            const overlay = doc.createElement('canvas')
            overlay.id = 'image-original'
            overlay.width = canvas.width; overlay.height = canvas.height
            Object.assign(overlay.style, { position: 'absolute', left: '0', top: '0', pointerEvents: 'none' })
            const ctx = overlay.getContext('2d')
            // Сохраняем оригинал через canvas: без ещё одного RGBA-буфера и записи по пикселям.
            ctx.beginPath()
            for (const b of boxes) ctx.rect(b.left, b.top, b.right-b.left, b.bottom-b.top)
            ctx.clip()
            ctx.drawImage(canvas, 0, 0)
            overlay.style.opacity = options.getImageBlend()
            layers.append(overlay)
            // Capture раньше обработчиков листания и ленты; координаты учитывают crop и DPI.
            doc.imageWheelHandler = event => {
                const delta = event.shiftKey && !event.deltaX ? event.deltaY : event.deltaX
                if (event.ctrlKey || !delta || (!event.shiftKey && Math.abs(event.deltaY) > Math.abs(delta))) return
                const rect = pageImage.getBoundingClientRect()
                const x = (event.clientX - rect.left) * pageImage.width / rect.width
                const y = (event.clientY - rect.top) * pageImage.height / rect.height
                if (!boxes.some(b => x >= b.left && x < b.right && y >= b.top && y < b.bottom)) return
                event.preventDefault(); event.stopImmediatePropagation()
                options.setImageBlend(imageBlendDelta(options.getImageBlend(), delta, event.deltaMode, doc.defaultView.innerWidth))
                let hint = doc.querySelector('#image-hint')
                if (!hint) {
                    hint = doc.createElement('div'); hint.id = 'image-hint'
                    Object.assign(hint.style, {position:'fixed', left:'16px', top:'16px', padding:'8px', background:options.bg, color:options.fg, zIndex:'100', pointerEvents:'none'})
                    doc.body.append(hint)
                }
                hint.style.background = options.bg
                hint.style.color = options.fg
                hint.style.fontSize = `${14 * devicePixelRatio}px`
                hint.textContent = `Картинки: ${Math.round(options.getImageBlend() * 100)}%`
                hint.hidden = false
                clearTimeout(doc.imageHintTimer)
                doc.imageHintTimer = setTimeout(() => { hint.hidden = true }, 1000)
            }
            // Обработчик заменяется при масштабе; перехват устанавливается один раз.
            if (!doc.imageWheelAttached) {
                doc.addEventListener('wheel', event => doc.imageWheelHandler?.(event), {capture:true, passive:false})
                doc.imageWheelAttached = true
            }
        }
        canvasContext.putImageData(pixels, 0, 0)
    }
    // Оригинал для оверлея уже скопирован, тема применена: убираем живой canvas.
    if (!doc.defaultView?.frameElement?.isConnected) return
    const blob = await new Promise(resolve => canvas.toBlob(resolve))
    if (!doc.defaultView?.frameElement?.isConnected) return
    let imageURL
    if (blob) {
        imageURL = URL.createObjectURL(blob)
        const img = doc.createElement('img')
        img.width = canvas.width; img.height = canvas.height
        img.style.cssText = `display:block;width:${canvas.width}px;height:${canvas.height}px`
        img.src = imageURL
        try {
            await img.decode()
            pageImage = img
        } catch (error) {
            // Картинка не декодировалась — показываем страницу живым canvas, как раньше.
            console.warn(`PDF: страница ${page.pageNumber} остаётся canvas, decode не удался:`, error)
            URL.revokeObjectURL(imageURL)
            imageURL = undefined
        }
    } else console.warn(`PDF: toBlob вернул null, страница ${page.pageNumber}`)
    const previousURL = doc.pdfImageURL
    doc.querySelector('#canvas').replaceChildren(doc.adoptNode(pageImage))
    doc.pdfImageURL = imageURL
    if (previousURL) URL.revokeObjectURL(previousURL)
    if (pageImage !== canvas) { canvas.width = 0; canvas.height = 0 }

    const container = doc.querySelector('.textLayer')
    const textLayer = new pdfjsLib.TextLayer({
        textContentSource: await page.streamTextContent(),
        container, viewport,
    })
    await textLayer.render()

    // hide "offscreen" canvases appended to docuemnt when rendering text layer
    // https://github.com/mozilla/pdf.js/blob/642b9a5ae67ef642b9a8808fd9efd447e8c350e2/web/pdf_viewer.css#L51-L58
    for (const canvas of document.querySelectorAll('.hiddenCanvasElement'))
        Object.assign(canvas.style, {
            position: 'absolute',
            top: '0',
            left: '0',
            width: '0',
            height: '0',
            display: 'none',
        })

    // fix text selection
    // https://github.com/mozilla/pdf.js/blob/642b9a5ae67ef642b9a8808fd9efd447e8c350e2/web/text_layer_builder.js#L105-L107
    const endOfContent = document.createElement('div')
    endOfContent.className = 'endOfContent'
    container.append(endOfContent)
    // TODO: this only works in Firefox; see https://github.com/mozilla/pdf.js/pull/17923
    container.onpointerdown = () => container.classList.add('selecting')
    container.onpointerup = () => container.classList.remove('selecting')

    const div = doc.querySelector('.annotationLayer')
    const linkService = {
        goToDestination: () => {},
        getDestinationHash: dest => JSON.stringify(dest),
        addLinkAttributes: (link, url) => link.href = url,
    }
    const annotations = await page.getAnnotations()
    if (options.links) for (const annotation of annotations) {
        if (annotation.subtype !== 'Link' || annotation.url) continue
        const link = options.links.find(item => item.rect.every((x, i) => x === annotation.rect[i]))
        if (link) annotation.dest = [link.index]
    }
    await new pdfjsLib.AnnotationLayer({ page, viewport, div, linkService }).render({ annotations })
}

const cover = async page => {
    const viewport = page.getViewport({ scale: 1 })
    const canvas = document.createElement('canvas')
    canvas.height = viewport.height
    canvas.width = viewport.width
    const canvasContext = canvas.getContext('2d')
    await page.render({ canvasContext, viewport }).promise
    return new Promise(resolve => canvas.toBlob(resolve))
}

const renderPage = (viewport, withPage, getBox, getOptions, previewURL, signal) => {
    const src = URL.createObjectURL(new Blob([`
        <!DOCTYPE html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=${viewport.width}, height=${viewport.height}">
        <style>
        html, body {
            margin: 0;
            padding: 0;
        }
        /*
        https://github.com/mozilla/pdf.js/commit/bd05b255fabfc313b194bfe9a17ccded4d90fb5a
        */
        :root {
          --user-unit: 1;
          --total-scale-factor: calc(var(--scale-factor) * var(--user-unit));
          --scale-round-x: 1px;
          --scale-round-y: 1px;
        }
        </style>
        <div id="layers"><div id="canvas"></div>
        <div class="textLayer"></div>
        <div class="annotationLayer"></div></div>
    `], { type: 'text/html' }))
    // Один рендер на документ одновременно: ResizeObserver не должен запускать
    // конкурирующие TextLayer и оставлять старый масштаб поверх нового.
    const renders = new WeakMap()
    const onZoom = ({ doc, scale }) => {
        const box = getBox(), options = getOptions()
        const key = JSON.stringify([scale, box, options])
        const previous = renders.get(doc)
        if (previous?.key === key) return previous.pending
        const layout = () => layoutPage(doc, viewport, scale, box, options)
        if (previewURL && !doc.pdfPreviewReady) {
            doc.pdfPreviewReady = showPreview(doc, previewURL, signal).then(async shown => {
                if (!shown) return false
                renders.get(doc)?.layout()
                // Сначала даём браузеру вывести кадр, потом запускаем тяжёлую графику.
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
                return true
            })
        }
        if (doc.querySelector('#pdf-preview')) layout()
        // Отказ прошлой попытки уже обрабатывает #zoomFrame. Новый масштаб
        // должен отрисоваться и после ошибки предыдущего.
        const draw = async () => {
            await doc.pdfPreviewReady
            if (!doc.defaultView?.frameElement?.isConnected || renders.get(doc) !== state) return
            layout()
            await withPage(page => render(page, doc, scale, options))
            if (renders.get(doc) === state && doc.querySelector('#pdf-preview')) {
                doc.querySelector('#layers').style.visibility = ''
                doc.querySelector('#pdf-preview').remove()
            }
        }
        const state = { key, layout }
        renders.set(doc, state)
        const pending = state.pending = previous ? previous.pending.then(draw, draw) : draw()
        pending.catch(() => { if (renders.get(doc) === state) renders.delete(doc) })
        return pending
    }
    const getSize = () => {
        const b = getBox()
        return { width: viewport.width * (b.right - b.left), height: viewport.height * (b.bottom - b.top) }
    }
    return { src, onZoom, getSize }
}

const makeTOCItem = item => ({
    label: item.title,
    href: JSON.stringify(item.dest),
    subitems: item.items.length ? item.items.map(makeTOCItem) : null,
})

const indexedItem = item => ({
    label: item.label,
    href: JSON.stringify([item.index]),
    subitems: item.subitems?.length ? item.subitems.map(indexedItem) : null,
})

async function pageManifest(file, pagesURL) {
    if (!pagesURL) return null
    try {
        const url = new URL(pagesURL, location.href)
        if (file.sha1) url.searchParams.set('sha1', file.sha1)
        const response = await fetch(url, { credentials: 'same-origin', redirect: 'manual' })
        checkPDFResponse(response)
        const result = await response.json()
        if (result.status === 'pending') return null
        if (result.status !== 'ready' || !result.sha1 || (file.sha1 && file.sha1 !== result.sha1)
            || !result.count || result.pages?.length !== result.count || !Array.isArray(result.toc)
            || !result.pages.every(p => p.width > 0 && p.height > 0))
            throw new Error('Постраничное представление PDF недоступно')
        return { ...result, toc: result.toc.map(indexedItem) }
    } catch (error) {
        console.warn('PDF: открываю оригинал по Range', error)
        return null
    }
}

export const makePDF = async file => {
    const rangeMode = typeof file === 'string' || !!file.url
    const path = rangeMode ? new URL(typeof file === 'string' ? file : file.url, location.href).pathname : ''
    const readerFile = /^\/api\/reader\/\d+\/file$/.test(path)
    const pagesURL = file.pagesURL ?? (readerFile ? path.replace(/file$/, 'pdf-pages') : null)
    const book = { rendition: { layout: 'pre-paginated' }, rangeMode }
    // PDF.js снимает свой обработчик error после handshake. Владеем портом
    // до закрытия книги, включая ошибки до первого ответа и после открытия.
    let port, worker, loading, transport, pdf, details, outline, failure, pages, destroyed = false
    const controller = new AbortController()
    const release = () => {
        port?.terminate()
        worker?.destroy()
        controller.abort()
        transport?.abort?.()
    }
    // После падения worker его незавершённые запросы уже не получат ответа.
    // Удаляем обработчик при завершении, чтобы не удерживать все страницы.
    const pending = new Set()
    const withWorker = async operation => {
        if (failure) throw failure
        let cancel
        const interrupted = new Promise((_, reject) => { cancel = reject })
        pending.add(cancel)
        try { return await Promise.race([operation(), interrupted]) }
        finally { pending.delete(cancel) }
    }
    const fail = (error, context) => {
        if (failure || destroyed) return
        failure = new Error(`${context}: ${error?.message || error}`, { cause: error })
        for (const cancel of pending) cancel(failure)
        if (book.onPDFError) book.onPDFError(error, context)
        else console.error('PDF:', context, error)
        release()
    }
    const ready = Promise.withResolvers()
    // Загрузка worker (2 МБ) не должна конкурировать за сеть с превью.
    const startWorker = () => {
        if (port) return
        port = new Worker(workerSrc, { type: 'module' })
        port.onerror = event => fail(event.message || 'Не удалось загрузить pdf.worker.mjs', 'worker')
        port.onmessageerror = () => fail('Ошибка передачи данных', 'worker')
        // PDFWorker({ port }) считает порт сразу готовым. Ждём ready после
        // WorkerMessageHandler.setup(), чтобы не потерять GetDocRequest.
        port.addEventListener('message', ({ data }) => {
            if (data?.sourceName === 'worker' && data.targetName === 'main' && data.action === 'ready')
                ready.resolve()
            if (data?.pdfWorkerError) fail(new Error(data.pdfWorkerError), 'worker')
        })
    }
    const ensureWorker = async () => {
        if (worker) return
        const startup = setTimeout(() => fail('Нет ответа от pdf.worker.mjs при запуске', 'worker'), 60000)
        try { await withWorker(() => ready.promise) }
        finally { clearTimeout(startup) }
        if (destroyed || failure) throw failure ?? new Error('PDF закрыт')
        worker ??= new pdfjsLib.PDFWorker({ port })
    }
    const open = params => pdfjsLib.getDocument({
        worker, ...params,
        cMapUrl: pdfjsPath('cmaps/'),
        standardFontDataUrl: pdfjsPath('standard_fonts/'),
        isEvalSupported: false,
    })
    let original
    const openOriginal = async () => {
        startWorker()
        await Promise.all([loadLibrary(), loadLayerCSS()])
        if (rangeMode) {
            const source = await openPDFSource(file, pdfjsLib)
            transport = source.transport
            if (destroyed || failure || (pages && source.rev !== pages.sha1)) {
                transport.abort()
                throw new Error('PDF закрыт или изменился')
            }
            book.rev = source.rev
            source.onError(error => fail(error, 'загрузка данных'))
        } else {
            transport = new pdfjsLib.PDFDataRangeTransport(file.size, [])
            transport.requestDataRange = (begin, end) => {
                file.slice(begin, end).arrayBuffer().then(chunk => {
                    transport.onDataRange(begin, chunk)
                }).catch(error => fail(error, 'чтение файла'))
            }
        }
        await ensureWorker()
        loading = open({ range: transport, disableAutoFetch: true, disableStream: true, rangeChunkSize: CHUNK_SIZE })
        return loading.promise
    }
    try {
        pages = await withWorker(() => pageManifest(file, pagesURL))
        if (pages) book.rev = pages.sha1
        else {
            pdf = await withWorker(openOriginal)
            details = await withWorker(() => pdf.getMetadata())
            outline = await withWorker(() => pdf.getOutline())
        }
    } catch (error) {
        if (!failure) release()
        throw error
    }
    const { metadata, info } = details ?? {}
    // TODO: for better results, parse `metadata.getRaw()`
    book.metadata = {
        title: metadata?.get('dc:title') ?? info?.Title,
        author: metadata?.get('dc:creator') ?? info?.Author,
        contributor: metadata?.get('dc:contributor'),
        description: metadata?.get('dc:description') ?? info?.Subject,
        language: metadata?.get('dc:language'),
        publisher: metadata?.get('dc:publisher'),
        subject: metadata?.get('dc:subject'),
        identifier: metadata?.get('dc:identifier'),
        source: metadata?.get('dc:source'),
        rights: metadata?.get('dc:rights'),
    }

    book.toc = pages?.toc ?? outline?.map(makeTOCItem)
    const count = pages?.count ?? pdf.numPages

    let options = {}, common = null, cropTimer, cropLoading = false, cropReady = false
    const pageBoxes = new Map()
    const asBox = b => Array.isArray(b) && b.length === 4 && b.every(Number.isFinite)
        ? { left: b[0], top: b[1], right: b[2], bottom: b[3] } : null
    const loadCrop = async () => {
        cropTimer = null
        if (destroyed || cropLoading || cropReady || !options.cropURL) return
        cropLoading = true
        try {
            const response = await fetch(options.cropURL, { credentials: 'same-origin' })
            if (!response.ok) return
            // Офлайн-копия может относиться к предыдущей редакции книги.
            const revision = response.headers.get('X-Book-SHA1')
            if (revision && options.rev && revision !== options.rev) return
            const result = await response.json()
            if (destroyed) return
            if (result.status === 'ready') {
                common = asBox(result.book)
                result.pages.forEach((b, i) => pageBoxes.set(i, asBox(b)))
                cropReady = true
                book.onPDFCropReady?.()
            }
        } catch (error) { console.warn('PDF: загрузка полей', error) }
        finally {
            cropLoading = false
            if (!destroyed && !cropReady && options.pdfCrop)
                cropTimer = setTimeout(loadCrop, 3000)
        }
    }
    let blend = 1, blendKey, imageMode
    const imageDocs = new Set()
    const getImageBlend = () => blend
    const setImageBlend = value => {
        blend = value
        if (blendKey) localStorage.setItem(blendKey, String(value))
        for (const ref of imageDocs) {
            const doc = ref.deref()
            if (!doc) { imageDocs.delete(ref); continue }
            const overlay = doc.querySelector('#image-original')
            if (overlay) overlay.style.opacity = value
        }
    }
    book.setPDFOptions = async value => {
        const key = value.imageBookKey ? `reader.pdf-images.v2.${value.imageBookKey}` : null
        if (key !== blendKey || imageMode !== value.imageMode) {
            const stored = key ? localStorage.getItem(key) : null
            blend = imageMode !== undefined && imageMode !== value.imageMode ? imageModeBlend(value.imageMode)
                : stored !== null && Number.isFinite(Number(stored)) ? Math.max(0, Math.min(1, Number(stored))) : imageModeBlend(value.imageMode)
            blendKey = key; imageMode = value.imageMode
            setImageBlend(blend)
        }
        options = { ...value, cropURL: value.cropURL ?? (file.cropURL || (readerFile ? path.replace(/file$/, 'pdf-crop') : null)) }
        if (value.cropData?.status === 'ready') {
            common = asBox(value.cropData.book)
            value.cropData.pages.forEach((b, i) => pageBoxes.set(i, asBox(b)))
            cropReady = true
        }
        if (options.pdfCrop && !cropTimer) void loadCrop()
    }
    const cache = new Map()
    const dimensions = new Map()
    pages?.pages.forEach((size, i) => dimensions.set(i, size))
    const getBox = i => options.pdfCrop
        ? (pageBoxes.has(i) ? unionBoxes([common, pageBoxes.get(i)]) : (common ?? fullBox())) : fullBox()
    const sizeOf = i => {
        const base = dimensions.get(i), box = getBox(i)
        return { width: base.width * (box.right - box.left), height: base.height * (box.bottom - box.top) }
    }
    let prefetchGeneration = 0, prefetchRunning = false, activePages = []
    const prepared = new Set()
    // У всех документов один worker. Удерживаем только окрестность экрана:
    // поиск по всей книге не должен оставить сотни PDFDocumentProxy в памяти.
    const documents = new Map()
    const closeTask = task => task.destroy().catch(error => console.warn('PDF: закрытие страницы', error))
    const pageURL = (i, suffix = '') => {
        const url = new URL(`pdf-page/${i + 1}${suffix}`, new URL(pagesURL, location.href))
        url.searchParams.set('sha1', pages.sha1)
        return url
    }
    const loadSingle = async (i, entry) => {
        const url = pageURL(i)
        startWorker()
        try {
            const [response] = await Promise.all([
                fetch(url, { credentials: 'same-origin', redirect: 'manual', signal: controller.signal }),
                loadLibrary(), loadLayerCSS(),
            ])
            checkPDFResponse(response)
            const rev = response.headers.get('X-Book-SHA1')
            if (rev && rev !== pages.sha1) throw new Error('Сменилась редакция PDF')
            const [data] = await Promise.all([response.arrayBuffer(), ensureWorker()])
            if (destroyed || failure) throw failure ?? new Error('PDF закрыт')
            entry.task = open({ data })
            const doc = await entry.task.promise
            if (doc.numPages !== 1) throw new Error('Ожидалась одна страница PDF')
            return await doc.getPage(1)
        } catch (error) {
            if (destroyed || failure) throw error
            console.warn(`PDF: страница ${i + 1}, перехожу на Range`, error)
            original ??= openOriginal()
            return (await original).getPage(i + 1)
        }
    }
    const withPage = async (i, action) => {
        if (destroyed || failure) throw failure ?? new Error('PDF закрыт')
        if (pdf || original) return action(await (pdf ?? await original).getPage(i + 1))
        let entry = documents.get(i)
        if (entry) documents.delete(i)
        else {
            entry = { users: 0 }
            entry.page = loadSingle(i, entry)
        }
        documents.set(i, entry)
        entry.users++
        try { return await action(await entry.page) }
        finally {
            entry.users--
            for (const [index, item] of documents) {
                if (documents.size <= 10) break
                if (item.users || activePages.includes(index)) continue
                documents.delete(index)
                prepared.delete(index)
                if (item.task) void closeTask(item.task)
            }
        }
    }
    let firstPaint = false
    const idle = globalThis.requestIdleCallback ?? (fn => setTimeout(fn, 100))
    book.prefetch = (indices, initial = false) => {
        if (!rangeMode || destroyed || failure) return
        if (!initial && indices.length === activePages.length && indices.every((i, n) => i === activePages[n])) return
        activePages = indices
        ++prefetchGeneration
        if (!firstPaint || prefetchRunning) return
        prefetchRunning = true
        // Один исполнитель: при быстром перелистывании остаётся только один
        // уже начатый getOperatorList, следующая страница берётся из новой очереди.
        idle(async () => {
            try {
                let generation
                do {
                    generation = prefetchGeneration
                    const wanted = [...new Set(activePages.flatMap(i => prefetchPages(i, count)))]
                    for (const index of wanted) {
                        if (destroyed || generation !== prefetchGeneration) break
                        if (prepared.has(index)) continue
                        await withWorker(() => withPage(index, async page => {
                            if (destroyed || generation !== prefetchGeneration) return
                            await page.getOperatorList()
                            prepared.add(index)
                        }))
                        await new Promise(resolve => idle(resolve))
                    }
                } while (!destroyed && generation !== prefetchGeneration)
            } catch (error) { if (!destroyed) console.warn('PDF: предзагрузка', error) }
            finally { prefetchRunning = false }
        })
    }
    const pageOperation = (index, operation) => async () => {
        try { return await withWorker(operation) }
        catch (error) {
            if (!destroyed && !failure) book.onPDFError?.(error, `страница ${index + 1}`)
            throw error
        }
    }
    book.sections = Array.from({ length: count }, (_, i) => ({
        id: i,
        getSize: pageOperation(i, async () => {
            if (!dimensions.has(i)) dimensions.set(i, (await pdf.getPage(i + 1)).getViewport({ scale: 1 }))
            return sizeOf(i)
        }),
        // После чтения метаданных размер доступен без асинхронной загрузки.
        getCachedSize: () => dimensions.has(i) ? sizeOf(i) : null,
        load: pageOperation(i, async () => {
            const cached = cache.get(i)
            if (cached) return cached
            if (!dimensions.has(i))
                await withPage(i, page => dimensions.set(i, page.getViewport({ scale: 1 })))
            if (destroyed) throw new Error('PDF закрыт')
            if (cache.has(i)) return cache.get(i)
            const url = renderPage(dimensions.get(i), action => withPage(i, action),
                () => getBox(i),
                () => ({ ...options, getImageBlend, setImageBlend, links: pages?.pages[i].links }),
                pages ? pageURL(i, '.jpg') : null, controller.signal)
            const onZoom = url.onZoom
            const registered = new WeakSet()
            url.onZoom = async args => {
                // После удаления iframe документа нет: рисовать уже некуда.
                if (!args.doc) return
                if (!registered.has(args.doc)) {
                    registered.add(args.doc)
                    imageDocs.add(new WeakRef(args.doc))
                }
                await withWorker(() => onZoom(args))
                prepared.add(i)
                if (!firstPaint && args.doc.defaultView?.frameElement?.isConnected) {
                    firstPaint = true
                    book.prefetch(activePages, true)
                }
            }
            cache.set(i, url)
            return url
        }),
        createDocument: pageOperation(i, async () => {
            // Та же структура textLayer, что в iframe, но без растрового рендера.
            // Поэтому CFI результата поиска разрешается в видимой странице.
            const section = await book.sections[i].load()
            const doc = new DOMParser().parseFromString(await fetchText(section.src), 'text/html')
            await withPage(i, page => new pdfjsLib.TextLayer({
                textContentSource: page.streamTextContent(),
                container: doc.querySelector('.textLayer'),
                viewport: page.getViewport({ scale: 1 }),
            }).render())
            return doc
        }),
        size: 1000,
    }))
    book.isExternal = uri => /^\w+:/i.test(uri)
    book.resolveHref = href => withWorker(async () => {
        const parsed = JSON.parse(href)
        if (typeof parsed?.[0] === 'number') return { index: parsed[0] }
        const doc = pdf ?? await (original ??= openOriginal())
        const dest = typeof parsed === 'string'
            ? await doc.getDestination(parsed) : parsed
        if (!dest?.length) throw new Error('В PDF нет цели ссылки')
        const index = typeof dest[0] === 'number' ? dest[0] : await doc.getPageIndex(dest[0])
        return { index }
    })
    // TOCProgress обходит все пункты при view.open. Ссылки по имени или
    // ссылке на объект разрешаются только при переходе через resolveHref.
    book.getTOCIndex = href => {
        const parsed = JSON.parse(href)
        if (typeof parsed?.[0] === 'number') return parsed[0]
        const number = pdf?.cachedPageNumber(parsed?.[0])
        return number ? number - 1 : null
    }
    book.splitTOCHref = href => {
        const index = book.getTOCIndex(href)
        return index == null ? null : [index, null]
    }
    book.getTOCFragment = doc => doc.documentElement
    book.getCover = () => withWorker(() => withPage(0, cover))
    book.destroy = () => {
        destroyed = true
        ready.resolve()
        clearTimeout(cropTimer)
        ++prefetchGeneration
        controller.abort()
        transport?.abort?.()
        for (const section of cache.values()) URL.revokeObjectURL(section.src)
        cache.clear()
        if (failure) return
        const tasks = [...documents.values()].map(item => item.task).filter(Boolean)
        documents.clear()
        if (loading) tasks.push(loading)
        return Promise.all(tasks.map(closeTask)).finally(release)
    }
    return book
}
