# Frontend & Reader

SPA без сборки: `frontend/index.html` + `css/theme.css` + `js/app.js` + завендоренный
`vendor/foliate-js`. Раздаётся статикой FastAPI. `index.html` отдаётся с
`Cache-Control: no-cache` (правки UI подхватываются без хард-рефреша).

## foliate-js (рендер книг)
- `import '/vendor/foliate-js/view.js'` → кастом-элемент `<foliate-view>`.
- Открытие: `view.open(File)` (грузим бинарь через `/api/reader/{id}/file`, оборачиваем
  в `File` с именем `book.<fmt>` — детект FB2 по имени/типу). Затем
  `view.init({lastLocation})` — CFI или начало.
- События: `relocate` (`detail.fraction` 0..1, `detail.cfi`) → дебаунс →
  `PUT /api/progress`; `load` (`detail.doc`) → вешаем клавиши на документ секции.
- Навигация: `view.prev()/next()`, `goToFraction(r)`, `goTo(cfi/href)`.
- **Shadow DOM у foliate-view и paginator — closed**: внутрь не заглянуть из вне
  (важно при отладке вёрстки — измерить/стилизовать внутренние элементы нельзя;
  правим вендоренный код напрямую).

## Темы и настройки (localStorage `reader.prefs`)
Палитры на `html[data-theme]`: day/sepia/grey/night/black (CSS-переменные в theme.css).
Применение к тексту книги — `view.renderer.setStyles(bookCSS())`: цвета берём из
вычисленных CSS-переменных (внутри iframe их нет — подставляем литералы), плюс
размер шрифта, шрифт (serif/sans), межстрочный, выравнивание.
Поля/режим/колонки — атрибуты рендерера (`flow`, `max-inline-size`, `max-column-count`, `gap`).

## Быстрое открытие у места чтения (serg/tasks#3533)
- Сначала `resume-cache.js` пробует замороженные страницы IndexedDB. Если их нет,
  параллельно с живым открытием запрашивается `/resume-text`. Серверный текст
  показывает `core/resume-text.js`, в том же `active`/`.resume-page`, с bookCSS,
  прокруткой и листанием через `turnResume`. Шрифты и lazy-картинки не удерживают
  появление текста; при наличии width/height место картинки зарезервировано.
- Общая передача `cachedTarget`/`samePosition`/`hideResume`: без движения сохраняется
  исходный CFI; после движения текст верхнего видимого абзаца ищется только в
  секции превью и переводится в CFI живой книги. Слой остаётся до готовой раскладки.
  Более новый серверный прогресс и другая редакция файла отвергают старую цель.
- `holdSaves` и `cachedSave` учитывают действия; `progress-sync.pauseProgress`
  удерживает PUT и replay до скрытия превью. При закрытии прочитанное остаётся
  в локальной очереди. Без действия пользователя новое открытие прогресс не пишет.
- После передачи Range-EPUB полная копия загружается с низким приоритетом в
  существующий LRU recent-books (до 400 МБ, 5 книг); при закрытии запрос отменяется.
  Ошибки превью видны в console.warn, обычное открытие продолжается.
- Ограничения: превью содержит одну секцию и использует одну прокручиваемую
  колонку даже в режиме страниц; ratio без якоря приблизителен. Размеры картинок
  известны только при наличии атрибутов в EPUB. Поиск якоря без CFI может читать
  несколько текстовых секций; отсутствующий в Calibre-кэше файл сначала скачивается.

## Поиск по книге (serg/tasks#3536)
- После живого открытия EPUB у всех работ, кроме `write_status=wip`, с низким
  приоритетом загружается `/text-pack?fmt=epub&rev=<SHA-1 открытого EPUB>`.
  `reader-text-packs-v1` хранит до 10 книг с LRU по последнему использованию,
  одну редакцию работы. SW сохраняет этот кэш и не дублирует пакеты в API-кэше.
- Поиск проверяет память/Cache Storage без сетевого запроса и использует общие
  `normalizeStrs`/`findInSection`. При отсутствии пакета остаётся обход секций;
  для wip сохраняется и прежний прогрев. Панель дописанной книги сама не
  начинает прогрев секций, пока ещё скачивается пакет.
- Результат хранит spine и номер вхождения для своего запроса. При клике
  загружается только эта секция, поиск повторяется в её DOM и Range переводится
  в CFI. Выбранный Range выделяется; переход проходит через историю `search`.
  Если DOM содержит меньше вхождений, выбирается ближайший контекст и выводится
  warning. Подсветка foliate получает уже открытый DOM через `search({document})`,
  поэтому сама не делает повторный Range-запрос.
- Ограничения: лок сборки действует внутри процесса сервера. При отказе пакета
  читалка продолжает обход секций; следующая загрузка пакета — при открытии книги.
- Проверки: `tests/test_text_pack.py`, `tests/js/test_text_packs.mjs`,
  `tests/browser/text_pack_search.py` (память, Cache Storage, wip, 404 и
  расхождение DOM/пакета; задержанные Range, отсутствие чтений при поиске
  и точный Range по клику).

## Режимы
- **Страницы** (`flow=paginated`): `max-column-count` = 1 (по умолч., как ReadEra) или 2;
  ширина колонки от уровня «Поля» (`max-inline-size`).
- **Лента** (`flow=scrolled`): одна колонка **во всю ширину**. ВАЖНО (корень давнего бага
  «лента в половину экрана»): в scrolled `#container` (`grid-column:1/-1`) садился только в
  первый трек многотрекового грида полей `#top` и занимал ~половину ширины. Документ книги
  при этом корректен. **Фикс** — в `vendor/foliate-js/paginator.js` шадоу-CSS:
  `:host([flow="scrolled"]) #top { grid-template-columns:1fr; grid-template-rows:1fr }`
  (схлопываем грид в одну ячейку). Плюс `scrolled()` сбрасывает весь колоночный контекст,
  а `app.js` распахивает `html/body` и задаёт поля паддингом.
- Диагностика foliate (scrolled): **скриншоты ненадёжны**, замеряй DOM. Shadow-DOM
  paginator — `closed`; чтобы измерить внутренние узлы, заходи **изнутри iframe книги**
  (`window.frameElement` → вверх по `parentElement`). Рабочий приём — Playwright по
  SSH-туннелю (`ssh -N -L 8124:127.0.0.1:8123`, в обход SSO) + `getComputedStyle`/
  `getBoundingClientRect` (см. историю фикса).

## foliate-js — координаты в scrolled-режиме (критично для TTS)
- `pager.start` = `#container.scrollTop` (смещение от верха документа)
- `pager.size` = высота видимой области (viewport height)
- iframe = вся глава (30 000–50 000 px), `document.scrollTop = 0` всегда
- `elementFromPoint(x, y)` внутри iframe: **document-координаты** (не viewport)
- `getBoundingClientRect()` внутри iframe: относительно iframe viewport (= видимая область)
- Прокрутка: `view.renderer.shadowRoot?.querySelector('#container')?.scrollBy({top, behavior:'smooth'})`

## TTS (Text-to-Speech)
Состояние: `ttsSt` (константа, не реактивная). Весь код в `app.js`.

### Архитектура
- `ttsExtract()` — извлекает текст видимой страницы. Три уровня fallback:
  1. `elementFromPoint`-зонд → видимые блоки `p/div/li/blockquote`
  2. `bookDoc.body.innerText` если блоков < 5 и iframe высокий (EPUB без `<p>`)
  3. Второй fallback если extracted < 300 символов — весь body
  Вырезает «Примечания:» / «Footnotes» и ниже (`TTS_NOTES_RE`), URL, пустые строки.
- `ttsSplit(text)` — режет на чанки по предложениям (не более ~500 символов).
- `ttsSpeakChunk()` — async: `fetch /api/tts/synth` → `new Audio(url)` → `play()` →
  `requestAnimationFrame(ttsWordRaf)`. Хранит prefetch следующего чанка для устранения паузы.
- `ttsWordRaf()` — RAF-цикл подсветки слов + **автопрокрутка**:
  - Подсветка: `findCharRange(bookDoc.body, _chunkBodyOffset + wt.charIndex, wt.charLength)` →
    `CSS.highlights.set('tts-word', new Highlight(range))` (CSS Highlight API)
  - **Автопрокрутка** (scrolled-режим): если `rect.bottom > viewH * 0.82`,
    `#container.scrollBy({top: rect.top - viewH * 0.25, behavior:'smooth'})`
- `ttsStart()` — если `chunks.length > 0 && idx < chunks.length`, возобновляет с
  сохранённой позиции (не перечитывает страницу).
- `ttsStop()` — обнуляет `audio`, сохраняет `chunks`/`idx` (пауза с позицией).

### Вспомогательные функции
- `findTextOffset(el, searchText)` — TreeWalker для поиска char-смещения.
- `findCharRange(root, start, len)` — TreeWalker для Range по char-позиции.
- `ttsClearHighlights()` — очищает `CSS.highlights` и RAF.
- `_chunkBodyOffset` — смещение начала текущего чанка в `bookDoc.body`.

### Автодетект языка
Кириллица → ru-голос из `allVoices`, иначе → en-голос. Дефолт: `xenia`.

### bookCSS()
Содержит `::highlight(tts-word) { background: #e8a000; color: #000 }` —
подсветка текущего слова. Работает только в браузерах с CSS Highlight API (Chrome 105+).

## Библиотека
- `bookCard(w)` — карточка с кнопкой `×` (`.book-del-btn`) в левом верхнем углу обложки.
  Появляется при hover, удаляет книгу через `DELETE /api/library/{id}`.
- Фильтр `#lib-filter` — поиск по заголовку/автору, включая Calibre-карточки.
- Calibre-карточка (`calibreCard`) — бейдж «Calibre», клик = импорт + открытие.

## Навигация (app.js)
- **Зоны клика**: `#tap-prev`/`#tap-next` (по 22% по краям, поверх foliate-view); центр
  свободен для выделения/ссылок.
- **Клавиши** (`handleKey`, на document и на каждом doc книги через `load`): ←/PageUp →
  prev; →/PageDown → next; пробел → next, Shift+пробел → prev; Home/End → 0/1.
- **Колесо прокрутки** в scrolled-режиме: в конце главы → `view.next()`.
- **TOC**: первый элемент → `view.goToFraction(0)` (весь файл с начала).

## Прочие экраны
- Форма «Добавить» (ingest), «Загрузить файл», «⇄ ReadEra» (sync), «↻ Обновления»
  (monitored/check), «Аккаунты» (модал: список/добавление аккаунтов + отслеживаемое).
- deep-link `/?open=<id>` — сразу открыть книгу.
- favicon — `frontend/favicon.svg` (книга в янтарном).
