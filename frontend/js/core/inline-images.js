// Инлайн-картинки: ссылки на изображения в тексте книги (примечания фанфиков со
// ссылками на reactor/imgur и т.п.) показываем сразу картинкой, а не голой
// ссылкой. Работает на событии `load` каждой секции foliate-view.
//
// Два случая:
//   1) <a href="…jpg"> — под ссылкой показываем картинку (ссылку оставляем как
//      подпись/фолбэк, если картинка не загрузится);
//   2) голый URL картинки в тексте (напр. «Обложка: https://…jpeg») — делаем URL
//      кликабельным и вставляем картинку после него.

// Расширения, которые считаем картинкой (в pathname, до query).
const IMG_EXT = /\.(?:jpe?g|png|gif|webp|avif|bmp)$/i
function isImageUrl(url) {
  try {
    return IMG_EXT.test(new URL(url, 'https://x/').pathname)
  } catch (error) {
    console.warn('Некорректная ссылка на изображение', error)
    return false
  }
}

function makeImg(doc, url) {
  const img = doc.createElement('img')
  img.dataset.readerInline = ''
  img.src = url
  img.loading = 'lazy'
  img.alt = ''
  img.referrerPolicy = 'no-referrer' // многие хостинги (reactor) отдают только без реферера
  img.style.cssText =
    'max-width:100%;height:auto;display:block;margin:0.6em auto;border-radius:4px'
  return img
}

// <a href="…jpg"> → показать картинку сразу после ссылки.
function inlineAnchorImages(doc) {
  for (const a of doc.querySelectorAll('a[href]')) {
    if (a.dataset.imgInlined) continue
    const href = a.getAttribute('href')
    if (!href || !isImageUrl(href)) continue
    if (a.querySelector('img')) continue // ссылка уже обёрнута вокруг картинки
    a.dataset.imgInlined = '1'
    a.insertAdjacentElement('afterend', makeImg(doc, href))
  }
}

// Голые URL уже обёрнуты в <a> обработчиком reader-links.
export function inlineImagesOnLoad(e) {
  const doc = e.detail?.doc
  if (doc) inlineAnchorImages(doc)
}
