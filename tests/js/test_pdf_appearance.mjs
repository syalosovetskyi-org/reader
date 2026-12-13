import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
const source = readFileSync(new URL('../../frontend/vendor/foliate-js/pdf-appearance.js', import.meta.url), 'utf8')
const { contentBox, unionBoxes, stableBox, fullBox, mapPixel, imageBox, imageBoxes, multiplyMatrices, imageBlendDelta, imageModeBlend, applyTheme } = await import('data:text/javascript,' + encodeURIComponent(source))
const width = 100, height = 100, data = new Uint8ClampedArray(width * height * 4).fill(255)
assert.equal(contentBox({ data, width, height }), null)
for (let y = 20; y < 80; y++) for (let x = 30; x < 70; x++) data[(y * width + x) * 4] = 0
const box = contentBox({ data, width, height })
for (const [key, expected] of Object.entries({ left: .29, top: .19, right: .71, bottom: .81 })) assert.ok(Math.abs(box[key] - expected) < 1e-10)
// Единичная отметка на пустой странице не увеличивается до всего экрана.
const sparse = new Uint8ClampedArray(width * height * 4).fill(255)
sparse[200] = 0
assert.equal(contentBox({ data: sparse, width, height }), null)
assert.deepEqual(unionBoxes([null]), fullBox())
assert.deepEqual(stableBox([fullBox(), box, null]), box)
assert.deepEqual(unionBoxes([{ left: .1, top: .2, right: .8, bottom: .7 }, { left: .2, top: .1, right: .9, bottom: .8 }]), { left: .1, top: .1, right: .9, bottom: .8 })
for (const id of ['pdf-crop', 'dim-images']) {
  const html = readFileSync(new URL('../../frontend/index.html', import.meta.url), 'utf8')
  assert.ok(html.includes(`id="${id}"`))
}
assert.ok(!readFileSync(new URL('../../frontend/index.html', import.meta.url), 'utf8').includes('id="pdf-background"'))
console.log('PDF appearance OK')

const colors = {dark:true, bg:[43,46,51], fg:[221,225,231]}
assert.deepEqual(mapPixel([255,255,255], colors), colors.bg)
assert.deepEqual(mapPixel([0,0,0], colors), colors.fg)
const linear = v => v <= 10 ? v / 3294.6 : ((v / 255 + .055) / 1.055) ** 2.4
const lum = ([r,g,b]) => .2126*linear(r) + .7152*linear(g) + .0722*linear(b)
const css = readFileSync(new URL('../../frontend/css/theme.css', import.meta.url), 'utf8')
const rgb = hex => hex.match(/../g).map(v => parseInt(v,16))
for (const name of ['night','terminal','phosphor','black','dusk','solarized']) {
  const rule = css.split('html[data-theme="' + name + '"]')[1].split('}')[0]
  const bg = rgb(rule.match(/--bg:#(......)/)[1])
  const fg = rgb(rule.match(/--fg:#(......)/)[1])
  const theme = {dark:true,bg,fg}
  assert.deepEqual(mapPixel([0,0,0],theme),fg)
  assert.deepEqual(mapPixel([255,255,255],theme),bg)
  assert.deepEqual(mapPixel([26,30,70],theme),[185,189,229])
  for (const ink of [[0,0,0],[26,30,70],[97,115,111],[128,128,128],[180,180,180],[0,120,255],[0,0,255],[208,40,90]]) {
    const mapped = mapPixel(ink,theme)
    assert.ok((lum(mapped)+.05)/(lum(bg)+.05) >= 4.5, name + ' ' + ink)
    const normalize = color => color.map(v => (v-Math.min(...color))/(Math.max(...color)-Math.min(...color)))
    if (Math.max(...ink) > Math.min(...ink))
      normalize(ink).forEach((v,i) => assert.ok(Math.abs(v-normalize(mapped)[i]) < .06))
    else if (ink[0]) assert.equal(new Set(mapped).size,1)
  }
  const pixels = new Uint8ClampedArray([26,30,70,255,240,60,20,255])
  applyTheme(pixels,theme,[0,1])
  assert.deepEqual([...pixels],[185,189,229,255,96,24,8,255])
}
assert.deepEqual(mapPixel([255,255,255], {...colors,dark:false}), colors.bg)
assert.deepEqual(mapPixel([0,0,0], {...colors,dark:false}), [0,0,0])
assert.deepEqual(imageBox([0,20,-30,0,50,10]), {left:20,top:10,right:50,bottom:30})
const OPS={save:1,restore:2,transform:3,paintImageXObject:4}
assert.deepEqual(imageBoxes({fnArray:[1,3,4,2,4],argsArray:[[],[20,0,0,30,10,15],[],[],[]]},OPS,[1,0,0,-1,0,100]),
 [{left:10,top:55,right:30,bottom:85},{left:0,top:99,right:1,bottom:100}])
assert.deepEqual(multiplyMatrices([1,0,0,1,0,0],[2,0,0,3,4,5]),[2,0,0,3,4,5])
const imageOPS = {save:1, restore:2, transform:3, paintImageXObject:4,
  paintInlineImageXObject:5, paintImageMaskXObject:6, paintSolidColorImageMask:7,
  paintImageXObjectRepeat:8, paintImageMaskXObjectRepeat:9,
  paintImageMaskXObjectGroup:10, paintInlineImageXObjectGroup:11,
  paintFormXObjectBegin:12, paintFormXObjectEnd:13}
const identity = [1,0,0,1,0,0]
for (const op of [5,6,7]) assert.deepEqual(imageBoxes({fnArray:[op],argsArray:[[]]},imageOPS,identity), [imageBox(identity)])
assert.deepEqual(imageBoxes({fnArray:[12,5,13,5],argsArray:[[[0,20,-30,0,50,10]],[],[],[]]},imageOPS,identity),
  [imageBox([0,20,-30,0,50,10]),imageBox(identity)])
for (const [op,args] of [[8,['img',20,30,[10,15,40,50]]],[9,[{},20,0,0,30,[10,15,40,50]]]])
  assert.deepEqual(imageBoxes({fnArray:[op],argsArray:[args]},imageOPS,identity),
    [imageBox([20,0,0,30,10,15]),imageBox([20,0,0,30,40,50])])
for (const [op,args] of [[10,[[{transform:[2,0,0,3,4,5]}]]],[11,[{},[{transform:[2,0,0,3,4,5]}]]]])
  assert.deepEqual(imageBoxes({fnArray:[op],argsArray:[args]},imageOPS,identity),[imageBox([2,0,0,3,4,5])])

// Старый выбор фона не возвращается в настройки даже при актуальной версии схемы.
let stored = JSON.stringify({ v: 3, pdfBackground: 'invert', theme: 'night' })
globalThis.localStorage = {
  getItem: () => stored,
  setItem: (_key, value) => { stored = value },
}
globalThis.document = { documentElement: { dataset: {} } }
const prefsSource = readFileSync(new URL('../../frontend/js/core/prefs.js', import.meta.url), 'utf8')
const { prefs, savePrefs } = await import('data:text/javascript,' + encodeURIComponent(prefsSource))
assert.equal('pdfBackground' in prefs, false)
assert.equal(prefs.theme, 'night')
assert.equal(prefs.menuAutohidePdf, true)
assert.equal(prefs.menuAutohideOther, false)
savePrefs()
assert.equal('pdfBackground' in JSON.parse(stored), false)

assert.equal(imageBlendDelta(.5, -120), .3)
assert.equal(imageBlendDelta(.5, 120), .7)
assert.equal(imageBlendDelta(.5, -9999), 0)
assert.equal(imageBlendDelta(.5, 9999), 1)
assert.equal(imageBlendDelta(0, 3, 1), .08)
assert.equal(imageBlendDelta(0, 1, 2, 300), .5)
assert.equal(imageBlendDelta(.4, 0), .4)
assert.equal(imageModeBlend('theme'), 1)
assert.equal(imageModeBlend('original'), 1)
assert.equal(imageModeBlend('dim'), .65)
