# ТамперОС 2 (tos2) — изолированная машина + тонкие адаптеры

Полная документация по архитектуре, разворачиванию, API и диагностике ветки `tos2`.

## 1. Идея и архитектура

В `0.4.x` один скрипт делал всё: перехватывал `fetch`/`XHR`/`EventSource`, клонировал поток ответа, держал Pyodide-воркер, парсил ТВП, рисовал окно и гонял петлю. Клонирование потока (`res.clone().body.getReader()`) на живой стриме oxalpha вызывало дерганье страницы.

В `tos2` машина вынесена в отдельный слой, а сайтовая привязка сведена к тонкому адаптеру:

```
oxalpha.com /chat
  │
  ├─ oxalpha-agent.user.js        (только сайт, ~160 строк)
  │    ├─ рефрейм /api/chat: целые UTF-8 + целые SSE-кадры
  │    ├─ источник ответа: localStorage.chattest_chats (= t.content кнопки «Копировать»)
  │    ├─ извлечение ТВП: fences() + RAW_SLOT
  │    └─ панель результата (Shadow DOM)
  │              │  OxMachine.runTvp(doc)
  │              ▼
  └─ ox-machine-lib.user.js       (машина, сайта не знает)
       ├─ изолированный мир Tampermonkey
       └─ new Worker(blob: worker.js) → Pyodide 0.27.2 (cdn.jsdelivr.net)
            └─ /home = IndexedDB origin (IDBFS), syncfs после команд
```

Правило слоёв:
- **Либа не знает про сайт**: ни DOM, ни fetch, ни селекторов, ни таймеров опроса.
- **Адаптер не знает про Pyodide**: вызывает только `unsafeWindow.OxMachine.*`.
- Новый сайт = новый адаптер; либа не меняется.

### Зачем источник «Копировать», а не перехват потока

Кнопка копирования в бандле сайта делает `navigator.clipboard.writeText(t.content || n || "")` — это **сырой текст ответа из React-состояния**, без артефактов рендера (KaTeX, шапки кода, реклама), с markdown и маркерами ТВП нетронутыми. Тот же `t.content` сайт сам сохраняет в `localStorage.chattest_chats` в момент завершения потока (`done`).

Поэтому адаптер:
- не оборачивает `fetch` для чтения (только рефрейм байтов для починки декодирования);
- не оборачивает `XHR` / `EventSource`;
- не ставит `MutationObserver` на стрим;
- не кликает кнопку Copy программно и не запрашивает доступ к буферу обмена.

### Причина UTF-8 дефекта (и его лечение)

В `/chatapp/chat-app.min.js?v=2` SSE-читалка вызывает `new TextDecoder().decode(t.value)` **без `{stream:true}`** на каждом куске `getReader()`, а `.split("\n")` делает внутри одного куска без буфера строк. Многобайтовый символ (кириллица 2 байта, CJK 3, эмодзи/𐍈 4), разрезанный границей куска, превращается в `U+FFFD` (�), а разрезанная строка `data:` роняет `JSON.parse` и теряет весь дельта-кусок.

Адаптер перехватывает `/api/chat` на `document-start` и заменяет тело ответа потоком, который:
1. декодирует байты **stateful** `TextDecoder('utf-8')` с `{stream:true}`;
2. буферизует текст и отдаёт только **целые SSE-кадры** (`\n\n` / `\r\n\r\n`) с целыми символами.

Сайтовый phase-tracker и машина получают валидный UTF-8 и целые кадры; `chunksIn > chunksOut` в статистике показывает, что буферизация сработала.

## 2. Разворачивание

### 2.1 Установка у пользователя (Tampermonkey)

1. Chrome: `chrome://extensions` → Tampermonkey → «Сведения» → включить **«Разрешить пользовательские скрипты»**.
2. Отключить старые скрипты: `tamperos.user.js`, `oxalpha-utf8-fix.user.js`, `tamperos-copy.user.js`, `oxalpha-agent.user.js` / `ox-machine-lib.user.js` из прошлых экспериментов, чтобы не было двух окон и двойного перехвата.
3. Установить **оба** скрипта с `tos2` (порядок не важен, канонический путь `/refs/heads/tos2/` без кэша ветки):
   - `https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/ox-machine-lib.user.js`
   - `https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/oxalpha-agent.user.js`
   В шапке обоих прописаны `@updateURL` и `@downloadURL` на эти же raw-файлы, поэтому обновления приходят из git даже если скрипт когда-то был вставлен копипастой. Если версия в панели не меняется: Tampermonkey → «Управление скриптами» → «Проверить обновления» (или переустановить по raw-ссылке), затем обновить вкладку чата. Текущая версия видна в консоли: `[oxalpha-agent] installed v3.5` и `document.documentElement.dataset.oxagent === "3"`; либа — `v1.3.0` (`data-oxmachine="1"`). Ресурсы `worker.js` / `runner_tamperos.py` / `hxbrowser.zip` в шапке либы тоже берутся с `tos2` (`/refs/heads/tos2/...`), чтобы обновление приносило новый воркер.
4. Перезагрузить `https://oxalpha.com/chat`.
5. Проверить консоль (F12):
   ```
   [oxmachine] library ready (lazy Pyodide; first runTvp() boots the worker)
   [oxalpha-agent] installed (UTF-8 fix + Copy/localStorage → OxMachine)
   ```

`@updateURL`/`@downloadURL` у скриптов не заданы: обновление ручное по тем же raw-ссылкам. Ресурсы либа (`worker.js`, `runner_tamperos.py`, `hxbrowser.zip`) берёт из `@resource` того же репозитория.

### 2.2 Разработка локально

```bash
git clone https://github.com/vovach777/tamperos.git
cd tamperos
git checkout tos2
node --check ox-machine-lib.user.js
node --check oxalpha-agent.user.js
```

Подключение к Tampermonkey:
- **Установка из файла**: менеджер → «Создать скрипт» → заменить содержимое файлом из репо. Для `@resource` либе нужен доступ к GitHub (в Tampermonkey ресурсы подгружаются по URL).
- **Быстрая итерация**: `_utils` / «Импорт с диска» либо localStorage-загрузка; после правки — F5 на странице чата.

Проверки без браузера (из корневого `README.md`):

```bash
NODE_PATH=<node_modules с pyodide@0.27.2, fake-indexeddb, jsdom> node test/node_r8.cjs
NODE_PATH=... node test/home_persist.cjs
NODE_PATH=... node test/e2e_jsdom.cjs
NODE_PATH=... node test/busy_page.cjs
NODE_PATH=... node test/idle_cost.cjs ox-machine-lib.user.js 60
```

### 2.3 Публикация / пуш

```bash
git status --short
git add README-TOS2.md ox-machine-lib.user.js oxalpha-agent.user.js
git commit -m "..."
git push origin tos2
```

Ветка `tos2` — публичная; raw-ссылки `.../tos2/<файл>` отдаются сразу после пуша (проверить: `curl -I https://raw.githubusercontent.com/vovach777/tamperos/tos2/ox-machine-lib.user.js`).

### 2.4 Разворачивание на другом сайте

Скопировать `oxalpha-agent.user.js`, поменять метаданные и **только блок источника ответа**:

| Что менять | Где в адаптере |
|---|---|
| `@match`, `@name`, `@namespace` | шапка |
| Фильтр URL рефрейма (`'/api/chat'`) | `wrapped()` |
| Ключ хранилища и извлечение последнего ответа | `tick()` (`chattest_chats` → свой ключ/селектор) |
| Селектор поля ввода для кнопки «В поле ввода» | `showResult()` (`textarea:not([readonly])`) |

Всё остальное (извлечение ТВП, вызов `OxMachine.runTvp(doc)`, панель результата) остаётся без изменений. Либа подключается та же самая.

Требования к новому сайту:
- ответ модели доступен как сырой текст (localStorage / Copy / DOM `.prose.innerText`);
- CSP разрешает `worker-src blob:` и `connect-src/script-src cdn.jsdelivr.net`;
- источник не обязан быть потоковым — можно читать готовый ответ после окончания генерации.

### 2.5 Встроенная панель состояния и консольный харнесс (v2.8), без плавающих окон

Плавающих окон, всплывающих тостов и перетаскиваемых панелей **нет вообще**. Непосредственно **над полем ввода** (перед `.input-box` / `.empty-input-box`) встраивается одна компактная строка `#oxa-bar`: текст `состояние: …` + иконки с подсказками (`title`), автоматически переприкрепляется при перерисовке композера без `MutationObserver`.

**Состояния:** `ждёт` · `пустая` · `загрузка…` · `вычисляет` · `готов к отправке` · `отправка…` · `ошибка` · `лимит` · `капча` (рамка меняет цвет; уточняющая подсказка для пользователя в `title` поля состояния, полный `OxMachine.status()` в консоли). `готов к отправке` = ответ вычислен и ждёт отправки (`↥` / `⤓`), `отправка…` = команда отправки дана, идёт ожидание подтверждения доставки. Результат нажатия показывается в том же поле состояния на 3 с, без всплытия.

**Блокировка интерфейса (v2.8.6):** пока задача в полёте (`отправка…`, `пустая` после подтверждённой доставки, `вычисляет`, `загрузка…`), кнопки `⤓`, `↥`, `▶` и консольные `start()` / `sendReport()` / `runNow()` заблокированы — это исключает перезапись набранного текста и повторную отправку. Разблокировка происходит автоматически при новом отчёте (`готов к отправке`), `DONE`/итоге, ошибке доставки (`лимит`) или вручную: `⟳` / `__oxalphaAgent.unlock()`. Кнопки `⟳`, `⎘`, `⧉` остаются доступными всегда; DOM композера сайта харнесс не трогает.

**Заслон отправке на самом сайте и очередь (v3.0):** `blockSiteSend()` ставит capture-ловушки на `Enter` и клик по `.send-btn`: пока занята модель (`__oxPhase !== 'idle'` или видна кнопка Stop), машина или идёт доставка, сайт **не примет** сообщение вообще — не только через кнопки панели. Все sends харнесса идут через единую очередь `enqueueSend()` → `flushQueue()` и уходят **только в `модель ждёт`** (`modelIdle()`). Два одинаковых запроса схлопываются в одно сообщение (`dedupeSend()` выбрасывает повторные копии отчёта с слотами, сохраняя один экземпляр), даже если хук и ручная кнопка сработали почти одновременно.

**Хук вставки и разблокировка по готовому ответу (v3.1):** `__oxalphaAgent.setHook(true)` — пользователь набирает вопрос, пока модель и машина работают. Как только `tlStep` получает отчёт, `onReportReady()` **вставляет в поле** `отчёт + "\n\n" + вопрос` (или один отчёт, если поле пустое) и **не отправляет сам**. Отправку делает пользователь кнопкой сайта / `↥` — реальный жест, без авто-отправки и без триггера капчи. Если отчёт готов (`готов к отправке`), кнопка и Enter на сайте **всегда разблокированы** (`manualReady()`), даже если `__oxPhase` ещё не успел вернуться в `idle`. `↥` не перезаписывает набранный текст, если в поле уже лежит вставленный отчёт. Подтверждённая вручную отправка потребляет отчёт через `tick()` (`reportBase`),состояние переходит в `пустая`. `setHook(false)` возвращает блокирующий режим.

**Подтверждение доставки (v2.8).** `↥` / `sendReport(true)` и `start(..., true)` **не очищают** отчёт заранее. Харнесс ждёт до 4 с, пока в `chattest_chats` появится новое сообщение `role:"user"` с отправленным текстом. Только после этого `lastReport` и `lastResult` потребляются и панель переходит в `пустая`. Если сайт ответил `429` / `event:error` с `limit_exhausted` (или капчей), он добавляет `assistant{error:true}` — проверка ошибки имеет приоритет над фактом появления пользовательского сообщения: отчёт **остаётся в `report()`**, панель показывает `лимит`, `__oxalphaAgent.lastError` содержит текст ошибки, повторная отправка доступна после сброса лимита. То же работает, если отправить отчёт вручную Enter: `tick()` следит за сообщениями `{error:true}` и не прогоняет их текст через машину. Вставка в поле без отправки (`⤓`) результат не потребляет.

| Иконка | Действие |
|---|---|
| `⤓` | `__oxalphaAgent.sendReport(false)` — вставить полный отчёт машины в поле ввода |
| `↥` | `__oxalphaAgent.sendReport(true)` — вставить отчёт и отправить (заблокировано, пока машина занята) |
| `⟳` | `OxMachine.stop()` — перезапуск воркера (Pyodide поднимется заново; `/home` в IDBFS сохранится) |
| `▶` | `__oxalphaAgent.start()` — вставить стартовый промпт TL_PROMPT; цель = текст поля ввода или `исследуй окружение и дай отчёт` |
| `⎘` | `__oxalphaAgent.copyAllAnswers()` — скопировать **все** ответы модели из `chattest_chats` в буфер |
| `⧉` | `__oxalphaAgent.copyDOM()` — диагностика + DOM страницы (до 2 млн симв.) в буфер |

**Команды из консоли F12:**

```js
__oxalphaAgent.start('проверить машину')       // immediately=false: только вставить в поле
__oxalphaAgent.start('проверить машину', true) // сразу отправить самому
__oxalphaAgent.report()                        // полный отчёт (сводка + слоты + «что мост отправил»)
__oxalphaAgent.restore()                       // восстановить отчёт после лимита (из памяти или лога сессии)
__oxalphaAgent.lastError                       // {text, limitExhausted, limitType} последней ошибки доставки
__oxalphaAgent.copyReport()                    // тот же отчёт → буфер обмена
__oxalphaAgent.sendReport(false)               // вставить отчёт в поле, не отправляя
__oxalphaAgent.sendReport(true)                // вставить и отправить вручную
__oxalphaAgent.runNow()                        // прогнать последний ответ ещё раз
__oxalphaAgent.logs()                          // лог текущей сессии (IndexedDB tamperos/sessions)
__oxalphaAgent.logs(true)                      // лог всех сессий
__oxalphaAgent.copyLogs()                      // лог текущей сессии → буфер обмена
__oxalphaAgent.copyLogs(true)                  // лог всех сессий → буфер обмена
__oxalphaAgent.diag()                          // сведения о странице → буфер + консоль
__oxalphaAgent.copyDiag()                      // только в буфер обмена
__oxalphaAgent.copyAllAnswers()                // все ответы модели из chattest_chats → буфер
__oxalphaAgent.copyDOM()                       // диагностика + DOM страницы → буфер
__oxalphaAgent.setHook(true)                   // неблокирующий режим: отчёт + текст из поля после вычислений
__oxalphaAgent.setHook(false)                  // вернуть блокирующий режим
__oxalphaAgent.unlock()                        // принудительно снять блокировку интерфейса
__oxalphaAgent.stop()                          // остановить петлю
__oxalphaAgent.session()                       // текущая сессия из IndexedDB tamperos/sessions
```

`copy*` возвращают `Promise<boolean>` и работают даже без доступа к `navigator.clipboard` (фолбэк через скрытый `<textarea>` + `document.execCommand('copy')`).

`sendReport()` не отправляет пустоту и не трогает поле ввода, пока машина занята (`loop.busy` или состояние `загрузка…` / `считает…` / `перезапуск`): возвращает `Promise<string>` со строкой `жду машину: отчёт не отправлен` или `машина пустая: отчёта ещё нет` и пишет её в статус/консоль. `paste()` тоже игнорирует пустой текст — пустой Enter и очистка композера исключены. `pressSend()` шлёт **только** одно событие `Enter` и проверяет `defaultPrevented` (сайт обрабатывает Enter сам); клик по `.send-btn` убран — до React-ререндера кнопка ещё не `disabled`, что давало двойную отправку и два ответа модели на один отчёт (v2.8.5).

**Защита от дерганья при стриме (v2.5):** сайт пишет `chattest_chats` на каждое изменение состояния, включая генерацию. `tick()` дедуплицирует по тексту последнего ответа и ждёт 600 мс тишины перед прогоном (`stats.debounced` считает подавленные повторы) — один ответ = один `runTvp`, без шторма Pyodide поверх потока. `captchaVisible()` по умолчанию проверяет только селекторы (без `document.body.innerText`, форсящего layout); глубокий текстовый поиск включается только в `diag()`. Соединение IndexedDB переиспользуется вместо `open/close` на каждый статус. Проверить, что исходная ТамперОС не включена параллельно: `!!fetch.__tos` должно быть `false`.

`start(task, immediately)`: цель = `task` → текст поля ввода → `исследуй окружение и дай отчёт`. При `immediately === true` промпт отправляется сразу; иначе остаётся в поле.

**Автопреамбула перед первым запросом (v3.4):** не нужно вручную вызывать `start()` или помнить про кнопку `▶`. При первом Enter / клике «Отправить» в новом чате перехватчик до сайта подставляет перед текстом пользователя `TL_PROMPT` + дополнение `ПОДКЛЮЧЕНИЕ К МАШИНЕ TOS2` (~2.6 тыс. симв.) и отправляет **одним сообщением** (текст пользователя оказывается в конце в строке `ЦЕЛЬ: ...`, без дублирования). Флаг инициализации хранится в `localStorage` (`oxa_preamble_<chat>`) и дополнительно проверяется по наличию маркера `Ты подключена к реальной машине.` в сообщениях текущего чата — после F5 промпт не повторяется, а в новом чате подставляется заново. Если отчёт машины уже готов, автопреамбула не мешает: уходит `отчёт + вопрос` как обычно. Диагностика показывает `preambleSeen` и `lastPrompt`.

Дополнение к промпту описывает реальную среду: Pyodide без Processes/шелла (`subprocess` из базового `TL_PROMPT` игнорировать), персистентный `/home`, `ensure()`, `get()/post()`, `render()/render_plot()`, `dom_find/fill/templates/clear`, `/home/tos_defs.py`, запрет дёргать `/api/chat` из слотов.

**Автоотправка ответа машины выключена** (`loop.send = false`): раньше она провоцировала Turnstile, после чего документ гонялся поверх капчи. Отчёт всегда печатается в консоль (`[oxalpha-agent] ОТЧЁТ МАШИНЫ`) и кладётся в `__oxalphaAgent.lastReport`; перед прогоном проверяется `captchaVisible()`.

Перенесено из 0.4.7: `TL_PROMPT`, `TL_REMIND`, `DONE`/`Итог`, `whyNoDoc`, DOM-фолбэк документов, «Продолжить» и склейка оборванных ответов (`tlGlue`), `fullReport`, журнал сессий в IndexedDB `tamperos/sessions`. При загрузке курсор `chattest_chats` инициализируется текущим состоянием — старые ответы не переигрываются.

## 3. API `OxMachine`

Доступен в page-world как `unsafeWindow.OxMachine` (объект `Object.freeze`).

| Метод | Возврат | Описание |
|---|---|---|
| `runTvp(doc)` | `Promise<{ok, result\|error}>` | Прогон ТВП-документа. `result`: `{summary, results, journal}` |
| `save(path, text)` | `Promise<{ok, result\|error}>` | Записать `/home/<path>`, `..` запрещён |
| `wake()` / `hibernate()` / `wipe()` | `Promise<{ok, result\|error}>` | Пробуждение из снапшота / снятие гибернации / очистка `/home` |
| `status().powered` / `.hibernated` | `boolean` | Включена ли ВМ / снят ли снимок гибернации |
| `read(path)` / `ls()` | `Promise<string>` / `Promise<[path,size][]>` | Прочитать файл / список `/home` |
| `zip()` / `unzip(data)` | `Promise<ArrayBuffer>` / `Promise<{ok,result}>` | Экспорт / импорт всего `/home` |
| `ensure(pkgs)` | `Promise<{ok, result:{installed}}>` | Поставить пакеты через `pyodide.loadPackage` / `micropip` |
| `http(method, url, body, headers)` | `Promise<{status, ok, text, json}>` | HTTP из воркера через `pyodide.http.pyfetch` |
| `defs(op, text)` | `Promise<{ok, result:{text,names}}>` | Библиотека `!def`: `list` / `set` / `add` / `clear` |
| `saveState(obj)` / `loadState()` | `Promise` / `Promise<obj\|null>` | Состояние харнесса в `/home/tos_state.json` (IDBFS) |
| `render(content, title, mime)` / `onRender(cb)` | объект / unsubscribe | Мост вывода из воркера в инлайновую панель страницы |
| `hx(opts)` | `Promise<{ok, result\|error}>` | hx-движок (`{op, sid, goal, reply, text, contract, again}`) |
| `status()` | `{state, boots, mode, err, info}` | Состояние машины, число перезапусков, режим прерывания |
| `onStatus(cb)` | unsubscribe-функция | Подписка на смену состояния |
| `stop()` | `void` | `terminate()` воркера, сброс `K.ready`, отмена ожидающих вызовов |

Машина **ленивая**: `Worker` не создаётся до первого `runTvp()` / `save()` / `hx()` / `ensure()` / `defs()`. Первый запуск Pyodide ~10–30 с (тянется с `cdn.jsdelivr.net`).

Таймаут слота: если сайт `crossOriginIsolated`, слот прерывается через `SharedArrayBuffer` (ядро живёт); иначе воркер перезапускается и переменные ядра теряются. Режим виден в `status().mode`.

### Тумблер питания ВМ, гибернация и очистка (agent 3.5 / lib 1.3.0)

В панели `#oxa-bar` слева — переключатель **«ВМ ВЫКЛ / ВМ ВКЛ»** (role=`switch`, изначально **выключена**):

- **ВКЛ** → `OxMachine.wake()`: поднимает воркер (при необходимости), загружает `/home/tos_hibernate.json` (journal + сохранённые переменные `_tvp_persist`), восстанавливает список пакетов через `ensure()`; `/home` уже подтянут из IDBFS при старте воркера. Если снимка нет — чистый старт.
- **ВЫКЛ** → `OxMachine.hibernate()` + `OxMachine.stop()`: пишет `/home/tos_hibernate.json` (время, journal, JSON-переменные, список установленных пакетов), делает `syncfs(false)` и останавливает воркер. Файлы `/home`, дефы и состояние отчёта сохраняются.
- Если при выключенной ВМ приходит документ ТВП, машина сама просыпается через `request('wake')` и тумблер переключается в ВКЛ — петля не ломается.
- Кнопка **⌫** справа: **двухшаговое подтверждение** прямо в панели (первый клик → «?!» и предупреждение на 6 с, второй → `OxMachine.wipe()` + `stop()`): рекурсивно чистит содержимое `/home` (файлы, `tos_defs.py`, `tos_hibernate.json`, `tos_state.json`), сохраняя само монтирование IDBFS. Модального `confirm()` нет.
- Консоль: `__oxalphaAgent.power(true|false)`, `__oxalphaAgent.status().powered` / `.hibernated`.

### Персистентность, пакеты, дефы и рендер (lib 1.1.0–1.2.0)

- **IDBFS `/home` уже встроен**: `worker.js` монтирует `FS.filesystems.IDBFS` в `/home`, подтягивает `syncfs(true)` перед каждой командой и сбрасывает `syncfs(false)` после записи. Файлы и `/home/tos_state.json` переживают перезагрузку страницы (IndexedDB origin `oxalpha.com`). После F5 `__oxalphaAgent.restorePersisted()` вернёт последний отчёт из `/home/tos_state.json`.
- **Пакеты по требованию**: `await OxMachine.ensure("numpy", "pandas")`, алиасы `ensure("date")` (`python-dateutil`, `pytz`), `ensure("plot")` (`matplotlib`, `pandas`), `ensure("full")`. Внутри ТВП-документа — `await ensure("plot")` и затем `render_plot("график")`. Пакеты ставятся в MEMFS site-packages, поэтому после перезагрузки вызываются заново (из HTTP-кэша); `/home` при этом сохраняется. Тяжёлый `matplotlib` не грузится при старте.
- **HTTP**: `await get(url)` / `await post(url, json)` в слотах, либо `OxMachine.http(...)` из консоли. Работает для внешних CORS-разрешённых URL; сайтовый `/api/chat` не трогается (нужны `X-CSRF-TOKEN`/Turnstile и гейт отправки).
- **Библиотека `!def`**: хранится в `/home/tos_defs.py` как `!def`-блоки, автоматически подставляется перед каждым документом (после встроенного прелюда, до дефов модели), поэтому не раздувает запрос к модели. Консоль: `__oxalphaAgent.defs("list")`, `.defs("set", "!def f(x)\n    return x+1")`, `.defs("add", ...)`, `.defs("clear")`. Запрещены любые строки кроме `!def`-блоков.
- **Мост в DOM**: в воркере **нет** `js.document`/`window`, поэтому все обращения к странице идут через главный поток:
  - `render()` / `render_plot()` → `{k:'render'}` → `OxMachine.onRender` → инлайновый блок `#oxa-render` над панелью `#oxa-bar` (текст или PNG, кнопки «скопировать»/«закрыть»). Плавающих окон нет.
  - Поиск / подсветка / заполнение (v1.2.0 + agent 3.3): `OxMachine.onDom(cb)` в адаптере; из ТВП-слотов доступны `await dom_find(selector, highlight=True)`, `await dom_fill(selector, value, highlight=True)`, `await dom_templates(data, selector=None, highlight=True)`, `await dom_clear()`. Запрос идёт вне `queue` (`{k:'domreq'}` → `{k:'domres'}`, таймаут 15 с), иначе слот заблокировал бы сам себя. Найденные элементы получают класс `.ox-dom-hit` (зелёный контур), `dom_clear()` снимает подсветку.
  - **Темплейты**: `dom_templates({"name":"Вова"})` без селектора ищет `[data-ox-tpl]`, `.ox-tpl` и листовые элементы с `{{ключ}}`, подставляет значения из словаря машины (ненайденные ключи возвращаются в `missing`), для `input`/`textarea` пишет в `.value`, остальным — в `textContent`. HTML не инъектится. React может перезаписать заполненный текст при ререндере — это ожидаемо для текущего простого варианта.
  - Из консоли: `__oxalphaAgent.dom('find', {selector:'h1'})`, `.dom('templates', {data:{...}})`, `.dom('fill', {selector:'...', value:'...'})`, `.dom('clear')`.

### Диагностический API адаптера

`unsafeWindow.__oxalphaAgent`:

| Поле / метод | Смысл |
|---|---|
| `responses` | число `/api/chat` ответов, прошедших рефрейм |
| `chunksIn` / `chunksOut` | сырых сетевых кусков / отданных целых кадров |
| `replacementChars` | `U+FFFD` в пересобранном потоке (должно быть `0`) |
| `answers` / `tvpRuns` / `debounced` | новых ответов из localStorage / запусков машины / подавленных повторов при стриме |
| `lastAnswer` | последний сырой текст ответа |
| `lastResult` / `lastReport` / `lastDiag` | результат последнего прогона / отчёт / диагностический снимок |
| `status()` | то же, что `OxMachine.status()` (или `null`) |
| `runNow()` | повторно прогнать `lastAnswer` вручную |
| `logs(all)` / `copyLogs(all)` | лог сессий из IndexedDB / тот же лог в буфер |
| `copyReport()` / `copyDiag()` | отчёт / диагностика в буфер обмена |
| `copyAllAnswers()` / `copyDOM()` | все ответы модели / диагностика + DOM страницы в буфер обмена |
| `stateText()` / `paintBar()` | текст состояния inline-панели / принудительное обновление панели |
| `ensure(...pkgs)` / `defs(op, text)` / `http(method, url, body, headers)` | пакеты / библиотека дефов / HTTP-хелпер машины |
| `dom(op, payload)` | найти / подсветить / заполнить DOM или `{{ключ}}`-темплейты (`find`, `fill`, `templates`, `clear`) |
| `power(on)` | включить / выключить (гибернация) ВМ; без аргумента — переключить |
| `fs()` / `readHome(path)` / `saveHome(path, text)` | список `/home` / чтение / запись |
| `persistedState()` / `restorePersisted()` | прочитать / восстановить отчёт из `/home/tos_state.json` |
| `render(content, title, mime)` | показать текст или PNG в инлайновой панели `#oxa-render` |

## 4. Формат инструкций для машины (ТВП)

Полная инструкция, которую ТамперОС отправляет модели, лежит в `tamperos.user.js` → `TL_PROMPT` (строка ~1487), короткое напоминание — `TL_REMIND` (~1682). Спецификация hx v3 — в `hxbrowser/hx/contract_v3.md`.

Кратко:

```
!init: TIMEOUT=5
!def two()
    return 1 + 1
!table: demo
| что | слот |
|---|---|
| вычисление | `!two()` |
| проверка | `!?prep__demo__1 == 2` |
```

- Весь документ — одним блоком кода; `!init:` и `!def` — без двоеточия у `!def`.
- `!table: имя` перед каждой таблицей; слот в ячейке — `` `!выражение` `` (результат → `prep__<таблица>__<N>`) или `` `!?проверка` `` (должно быть `True`).
- `|` внутри слота экранируется как `\|`.
- Доступны `js`, `await`, `!def async`, `journal`, `raises`, а из встроенного прелюда: `await ensure(...)`, `await get(url)`, `await post(url, json)`, `render(text, title)`, `render_plot(title)` (после `await ensure("plot")`), плюс все `!def` из `/home/tos_defs.py`.

Адаптер находит документ так: `fences(text)` вытаскивает все блоки ```` ```…``` ````, оставляет те, где есть `RAW_SLOT` (`^\s*\|.*`!.+`.*\|\s*$`), и берёт **последний**; если блоков нет, но `RAW_SLOT` есть во всём тексте — берётся весь текст. Иначе документ не найден, машина не запускается.

Пример запроса-канарки для проверки UTF-8: 15 одинаковых строк с `«Ёжик» — ☕ 👩‍💻 🇷🇺 👽 中文测试 한국어 𐍈 Ω≈√∑∫ naïve café «курсив»` + абзац на русском. Признак успеха: `replacementChars: 0`, все 15 строк идентичны.

## 5. Диагностика и типовые сбои

| Симптом | Причина | Лечение |
|---|---|---|
| `[oxalpha-agent] OxMachine не найден` | не установлена либа | установить `ox-machine-lib.user.js`, F5 |
| `responses: 0` | перехват не встал / другой URLs | проверить `@match`, путь `/api/chat`, порядок скриптов |
| `replacementChars > 0` или `�` в ответе | битые байты от сервера или рефрейм отключён | проверить, что адаптер установлен и `chunksIn > chunksOut` |
| `answers: 0` | ключ `chattest_chats` поменялся / чат не сохраняется | посмотреть `localStorage` на странице, поправить `tick()` |
| `Pyodide не поднялся за 120 с` | CSP или нет доступа к `cdn.jsdelivr.net` | разрешить `connect-src`/`script-src` в CSP, проверить сеть |
| `сайт не дал запустить воркер` | CSP без `worker-src blob:` | без обхода: сайт должен разрешить blob-воркер |
| `инструкций машине нет` | в ответе нет таблицы со слотом `` `!...` `` | отправить модели `TL_PROMPT` / напоминание формата |

Полезные команды в консоли:

```js
__oxalphaAgent                 // все счётчики + lastAnswer
__oxalphaAgent.status()        // состояние OxMachine
__oxalphaAgent.runNow()        // перегнать последний ответ
OxMachine.stop()               // остановить воркер
```

## 6. Безопасность и изоляция

- Два контура: изолированный мир Tampermonkey (скрипты не видят внутренние переменные сайта) + отдельный `Worker` с Pyodide.
- Наружу публикуются только `unsafeWindow.OxMachine` и `unsafeWindow.__oxalphaAgent`.
- `/home` живёт в IndexedDB **текущего origin**: файлы, созданные на oxalpha, не видны на других сайтах.
- Код модели исполняется только при наличии корректного ТВП-документа; `@match` адаптера ограничен конкретным сайтом.
- Нет фоновых вкладок, сервис-воркеров и междоменных каналов; в простое адаптер держит один `setTimeout(..., 400)` на чтение `localStorage` (без обходов DOM).

## 7. Миграция с `0.4.x`

| Старый `tamperos.user.js` | Новый `tos2` |
|---|---|
| `installCapture()` (fetch/XHR/EventSource + клон потока) | не используется; ответ из `localStorage` |
| Окно, петли, вкладки, сессии в IndexedDB | нет; тонкая панель результата и `runNow()` |
| Pyodide-воркер + `/home` в IDBFS | перенесено в `ox-machine-lib.user.js` без изменений |
| Захват потока как источник ТВП | `chattest_chats` → сырой `t.content` |
| UTF-8 дефект сайта не чинился | чинится рефреймом в адаптере |

Файлы `/home` остаются в IndexedDB того же origin и доступны новой либе. Старые сессии `tamperos/sessions` в новом адаптере не ведутся.

## 8. Файлы ветки

- `ox-machine-lib.user.js` (v1.3.0) — изолированная машина (`OxMachine`: TVP, IDBFS `/home`, ensure, HTTP, defs, render, DOM, hibernate/wake/wipe, state).
- `worker.js` — Pyodide-воркер: IDBFS `/home`, прелюда хелперов, команды `read/write/ensure/http/defs`, мосты `render` и `domreq`/`domres`.
- `oxalpha-agent.user.js` (v3.5) — адаптер oxalpha: UTF-8 рефрейм, `localStorage`, автопреамбула + TOS2-дополнение к промпту, ТВП, инлайновая панель с тумблером ВМ и ⌫-очисткой, `#oxa-render`, `.ox-dom-hit`.
- `README-TOS2.md` — эта документация.
- Прочие файлы (`runner_tamperos.py`, `hxbrowser/`, `test/`, `tools/`, `tamperos.user.js`) — не изменены относительно `main`.
