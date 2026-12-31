// ==UserScript==
// @name         oxalpha.com — UTF-8 fix + TVP harness
// @namespace    oxalpha
// @version      3.6.7
// @description  Port of TamperOS 0.4.7 TVP harness with inline status bar above composer, no floating windows or fetch capture: UTF-8/SSE fix, localStorage answer source, Pyodide machine via OxMachine (IDBFS /home, ensure/packages, HTTP, reusable !def library, render bridge, DOM find/highlight/templates), fullReport, Continue stitching, DONE/Итог, session log, console commands, delivery check with report preservation on 429/limit.
// @updateURL    https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/oxalpha-agent.user.js
// @downloadURL  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/oxalpha-agent.user.js
// @match        *://oxalpha.com/*
// @run-at       document-start
// @grant        unsafeWindow
// ==/UserScript==
//
// Depends on: ox-machine-lib.user.js (unsafeWindow.OxMachine).
// No floating result windows: everything is in console + a small icon toolbar near the composer.
// Auto-send of machine reports is OFF (captcha); start(task, true) sends only the starter prompt explicitly.

(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const log = (m) => console.log('[oxalpha-agent]', m);
  const stats = {responses: 0, chunksIn: 0, chunksOut: 0, replacementChars: 0, answers: 0, tvpRuns: 0, debounced: 0};
  const loop = {on: false, busy: false, sending: false, hook: false, queued: '', queueOpts: null, reportBase: 0, goal: '', send: false, steps: 0, reminds: 0, cont: null, seen: '', status: 'не запущена', lastPrompt: '', lastDoc: '', lastReport: '', pendingReport: '', awaiting: false, lastError: null};
  let sess = null;

  // ---- 1. Root-cause UTF-8 / SSE fix for /api/chat (unchanged, proven) ----
  const origFetch = W.fetch;
  if (typeof origFetch === 'function' && !origFetch.__oxAgent) {
    const ResponseC = W.Response, StreamC = W.ReadableStream, DecC = W.TextDecoder, EncC = W.TextEncoder;
    const frameCut = (s) => {
      const a = s.lastIndexOf('\n\n'), b = s.lastIndexOf('\r\n\r\n');
      return Math.max(a >= 0 ? a + 2 : -1, b >= 0 ? b + 4 : -1);
    };
    function reframe(body) {
      const reader = body.getReader(), dec = new DecC('utf-8'), enc = new EncC();
      let pending = '';
      return new StreamC({
        pull(controller) {
          const step = () => reader.read().then(({done, value}) => {
            if (done) {
              pending += dec.decode();
              if (pending) { stats.replacementChars += (pending.match(/\uFFFD/g) || []).length; controller.enqueue(enc.encode(pending)); stats.chunksOut++; pending = ''; }
              controller.close();
              return;
            }
            stats.chunksIn++;
            pending += dec.decode(value, {stream: true});
            const end = frameCut(pending);
            if (end < 0) return step();
            const out = pending.slice(0, end);
            pending = pending.slice(end);
            stats.replacementChars += (out.match(/\uFFFD/g) || []).length;
            controller.enqueue(enc.encode(out));
            stats.chunksOut++;
          });
          return step();
        },
        cancel: (r) => reader.cancel(r)
      });
    }
    const wrapped = function (input) {
      const url = typeof input === 'string' ? input : (input && input.url) || String(input || '');
      return origFetch.apply(this, arguments).then((res) => {
        try {
          if (!res || !res.body || url.indexOf('/api/chat') === -1) return res;
          const ct = res.headers.get('content-type') || '';
          if (ct && !/event-stream|ndjson|text\/plain|json/i.test(ct)) return res;
          stats.responses++;
          return new ResponseC(reframe(res.body), {status: res.status, statusText: res.statusText, headers: res.headers});
        } catch (e) { log('passthrough: ' + e); return res; }
      });
    };
    wrapped.__oxAgent = true;
    W.fetch = wrapped;
  }

  // ---- 2. Composer + DOM helpers (ported from 0.4.7) ----
  const findInput = () => document.querySelector('.chat-area textarea:not([readonly])') ||
    document.querySelector('textarea:not([readonly])');
  const readInput = () => { const ta = findInput(); return ta ? ta.value : ''; };
  function setInput(text) {
    const ta = findInput();
    if (!ta) return null;
    const proto = W.HTMLTextAreaElement ? W.HTMLTextAreaElement.prototype : HTMLTextAreaElement.prototype;
    const desc = proto && Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(ta, text); else ta.value = text;
    ta.dispatchEvent(new W.Event('input', {bubbles: true}));
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight, 144) + 'px';
    return ta;
  }
  function pressSend(ta) {
    if (!ta) return false;
    ta.focus();
    // Сайт ловит Enter сам (onKeyDown → preventDefault() → send). Дополнительный клик по
    // .send-btn до React-ререндера давал ДВЕ одинаковые отправки и два ответа модели.
    const ev = new W.KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true});
    ev.__oxAgentSend = true;   // свой Enter не должен резаться заслоном blockSiteSend
    ta.dispatchEvent(ev);
    return ev.defaultPrevented;
  }
  function paste(text, send) {
    if (!text) return false;                 // никогда не чистить поле и не жать Enter на пустом
    const ta = setInput(text);
    if (!ta) return false;
    if (send) setTimeout(() => { if (!pressSend(ta)) log('Enter не перехвачен сайтом: доставка не подтверждена'); }, 50);
    return true;
  }
  const label = (e) => String((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '') + ' ' + (e.textContent || '')).trim();
  const qsa = (s) => { try { return Array.from(document.querySelectorAll(s)); } catch (_) { return []; } };
  const lastOfSel = (s) => { const n = qsa(s); return n.length ? n[n.length - 1] : null; };
  const CONT_LABEL = /^\s*(продолжить|продолжить генерацию|continue|continue generating)\s*$/i;
  const LIMIT_TEXT = /reached the length limit|length limit|достигнут лимит длины|ответ обрезан по длине/i;
  const tlClicked = new WeakSet();
  function contBtn() {
    const la = lastOfSel('.msg-assistant');
    const inLast = (b) => !la || la.contains(b);
    const site = qsa('.ox-continue-btn').filter((x) => !x.disabled && inLast(x));
    if (site.length) return site[site.length - 1];
    if (!la) return null;
    return Array.from(la.querySelectorAll('button,[role=button]')).filter((b) => !b.disabled && CONT_LABEL.test(label(b))).pop() || null;
  }

  // ---- 3. ТВП format helpers (ported verbatim from 0.4.7) ----
  const RAW_SLOT = /^\s*\|.*`!.+`.*\|\s*$/m;
  function fences(md) {
    const out = [], re = /```[^\n]*\n([\s\S]*?)(?:```|$)/g;
    let m; while ((m = re.exec(md))) out.push(m[1].replace(/\n$/, ''));
    return out;
  }
  function extractDoc(text) {
    const fs = fences(text).filter((f) => RAW_SLOT.test(f));
    if (fs.length) return fs[fs.length - 1];
    return RAW_SLOT.test(text) ? text : null;
  }
  // DOM fallback: собрать таблицы и код из последнего ответа, если в storage нет сырого текста.
  function docFromDOM() {
    const la = lastOfSel('.msg-assistant');
    if (!la) return null;
    const prose = la.querySelector('.prose') || la;
    const tables = Array.from(prose.querySelectorAll('table')).map((t) => {
      const rows = Array.from(t.querySelectorAll('tr')).map((tr) =>
        '| ' + Array.from(tr.querySelectorAll('th,td')).map((c) => (c.textContent || '').trim().replace(/\|/g, '\\|')).join(' | ') + ' |');
      return rows.join('\n');
    });
    const text = prose.innerText || prose.textContent || '';
    const init = (text.match(/^!init:[^\n]*/gm) || []).join('\n');
    const doc = [init, ...tables].filter(Boolean).join('\n\n');
    return RAW_SLOT.test(doc) ? doc : null;
  }
  const tlIsDone = (text) => /(^|[^A-Za-z_])DONE([^A-Za-z_]|$)/.test(text);
  const tlLooksFinal = (text) => /(^|\n)[\s#>*_\-]*(итог|итоги|вывод|выводы|резюме|summary|conclusion)(?![\p{L}])/iu.test(text);
  function whyNoDoc(text) {
    if (!fences(text).length && !/\|/.test(text)) return 'нет ни блока кода, ни таблицы';
    if (/(^|\|)\s*!\??[^`|]+\|/m.test(text) && !/`!/.test(text)) return 'слоты без обратных кавычек';
    if (!/!table:/.test(text)) return 'нет строки !table:';
    return 'нет ни одного слота `!…` в таблице';
  }
  const TL_REMIND = 'В твоём ответе нет документа ТВП, машине нечего выполнять. Напоминаю формат: весь документ одним блоком кода; !table: имя перед таблицей; слот — ячейка с кодом в обратных кавычках: `!выражение` или `!?проверка`; многострочное — в !def имя() без двоеточия. Если цель уже достигнута — напиши слово DONE и итог списком, документ тогда не нужен.';
  function slotsText(res) {
    return (res.results || []).map((x) => {
      const [t, n, slot, shown, ok, why] = x;
      return `${ok ? '✓' : '✗'} [${t}] ${n}: ${slot}  →  ${shown}${why && why !== shown ? '  (' + why + ')' : ''}`;
    }).join('\n') + (res.journal ? `\njournal = ${res.journal}` : '');
  }
  function shortReport(res) {
    const fails = (res.results || []).filter((x) => !x[4]).map(([t, n, slot, shown]) => `[${t}] строка ${n}: \`${slot}\` → ${shown}`);
    return res.summary + (fails.length ? '\n' + fails.join('\n') : '');
  }
  function fullReport(res, source, doc) {
    return [res.summary + `\nисточник: ${source}`, '', '— слоты —', slotsText(res), '', '— что мост отправил —', `[источник: ${source}]\n` + doc].join('\n');
  }
  function tlGlue(parts) {
    const clean = (t) => String(t).replace(/\n?[>\s]*⚠?\uFE0F?\s*The response reached the length limit[^\n]*\n?\s*$/i, '');
    let out = clean(parts[0]);
    for (const p0 of parts.slice(1)) {
      let p = clean(p0);
      const open = ((out.match(/^\s*(```|~~~)/gm) || []).length % 2) === 1;
      if (open) p = p.replace(/^\s*(```|~~~)[^\n]*\n/, '');
      out += p;
    }
    return out;
  }
  function tlTruncated(text) {
    const b = contBtn();
    if (b && !tlClicked.has(b)) return 'в ответе кнопка «Продолжить»';
    const la = lastOfSel('.msg-assistant');
    if (LIMIT_TEXT.test(String(text).slice(-400)) || (la && la !== loop.truncEl && LIMIT_TEXT.test((la.textContent || '').slice(-400)))) return 'в конце ответа сказано про лимит длины';
    return '';
  }

  // ---- 4. Starter prompt (TL_PROMPT from git + goal from composer / task) ----
  const FALLBACK_PROMPT = (goal) =>
    'Ты подключена к реальной машине. Документы ТВП выполняются, результат приходит следующим сообщением.\n' +
    'ФОРМАТ: весь документ одним блоком кода; !init: ключ=значение; !def имя() без двоеточия; !table: имя перед таблицей; ' +
    'слот в ячейке — `!выражение` или `!?проверка`; | внутри слота пиши как \\|; доступны js и await.\n' +
    'ПРАВИЛА: не выдумывай результаты; один документ на ответ; DONE и итог когда цель достигнута.\n\nЦЕЛЬ: ' + goal;
  // Дополнение к TL_PROMPT: реальная среда OxMachine 1.3 (Pyodide, без шелла, новые хелперы).
  const TOS2_PROMPT_ADDON =
    '\n\nПОДКЛЮЧЕНИЕ К МАШИНЕ TOS2 (OxMachine 1.3):\n' +
    '- Среда: Pyodide (Python 3.12, wasm32) в браузере. Процессов и шелла нет: subprocess/os.system дают OSError 138; ' +
    'пример try_sh() с subprocess из базового промпта игнорируй. ' +
    'Работают чистый Python, модуль js, await, файлы в /home (cwd=/home, сохраняются в IndexedDB и переживают перезагрузку).\n' +
    '- В любом документе уже доступны: await ensure("numpy","pandas") / ensure("plot") / ensure("date"); ' +
    'await get(url) / await post(url, json); render(text, title), await render_plot(title); ' +
    'await dom_find(selector), await dom_fill(selector, value), await dom_templates({ключ: значение}), await dom_clear().\n' +
    '- ensure(...) реально ставит пакеты (numpy/pandas/matplotlib/scipy — встроенные Pyodide, dateutil/pytz/regex — micropip), ' +
    'возвращает {"installed":[{"name","ok","via"}]}, а при ошибке бросает RuntimeError — оборачивай в try/except и проверяй результат, не считай молчаливый вызов успехом.\n' +
    '- get()/post() работают только для CORS-разрешённых URL: example.com без CORS-заголовков даёт Failed to fetch — это не поломка машины; ' +
    'для проверки сети бери api.github.com, httpbin.org, pypi.org.\n' +
    '- TIMEOUT жёсткий: при превышении воркер уничтожается и результаты всего прогона теряются. ' +
    'Не используй time.sleep/asyncio.sleep дольше TIMEOUT; для установки пакетов и сети ставь TIMEOUT 60–120.\n' +
    '- Синтаксис: async-деф — !def async имя(...) (не !async def); !init: только до первой таблицы/слота; !def — без двоеточия в конце. ' +
    'У каждой таблицы свой namespace: prep__<таблица>__<N> в другой таблице не виден, между таблицами общий только journal.\n' +
    '- В воркере нет js.document/window: для страницы используй dom_find/dom_fill/dom_templates/dom_clear, для вывода — render/render_plot.\n' +
    '- Библиотека повторно используемых !def лежит в /home/tos_defs.py и подставляется автоматически; ' +
    'не переопределяй её без нужды. Не вызывай /api/chat из слотов: к модели обращаемся только сообщением чата.\n';
  let promptTpl = null;
  async function buildPrompt(goal) {
    if (!promptTpl) {
      try {
        const src = await (await fetch('https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/tamperos.user.js')).text();
        const i = src.indexOf('const TL_PROMPT =');
        const a = src.indexOf('`', i), b = src.indexOf('`;', a + 1);
        if (i < 0 || a < 0 || b < 0) throw new Error('TL_PROMPT not found');
        promptTpl = src.slice(a, b + 1);
      } catch (e) { log('TL_PROMPT из git не взят, встроенный: ' + e); promptTpl = null; }
    }
    let base;
    if (!promptTpl) base = FALLBACK_PROMPT(goal);
    else {
      try { base = new Function('goal', 'return ' + promptTpl)(goal); }
      catch (e) { base = FALLBACK_PROMPT(goal); }
    }
    return base + TOS2_PROMPT_ADDON;
  }
  // start(task, immediately=false): цель = task || поле ввода || «исследуй окружение и дай отчёт».
  // immediately === true → промпт вставляется И сразу отправляется; иначе только вставляется.
  async function start(task, immediately) {
    if (loop.sending || (!loop.hook && busyGate())) return {ok: false, locked: true, status: idle('интерфейс заблокирован: задача ещё выполняется')};
    const goal = String(task || readInput() || 'исследуй окружение и дай отчёт').trim();
    const prompt = await buildPrompt(goal);
    W.__oxalphaAgent.lastPrompt = prompt;
    loop.on = true; loop.status = immediately === true ? 'отправка стартового промпта…' : 'стартовый промпт в поле ввода';
    loop.steps = 0; loop.reminds = 0; loop.cont = null;
    loop.lastReport = ''; loop.awaiting = false; loop.lastError = null;
    if (W.__oxalphaAgent) { W.__oxalphaAgent.lastResult = null; W.__oxalphaAgent.lastError = null; }
    sNew(goal); sLog('sent', {what: 'стартовый промпт', text: prompt});
    const ok = immediately === true ? true : !!paste(prompt, false);
    if (ok && immediately === true) {
      enqueueSend(prompt, {
        consumeReport: false,
        what: 'стартовый промпт',
        onDelivered: () => { loop.awaiting = true; sStatus('стартовый промпт доставлен, жду ответ'); }
      });
    }
    markPreamble();
    log(`start: цель «${goal}», ${prompt.length} симв., immediately=${immediately === true}, вставка=${ok}`);
    return {ok, goal, prompt, sent: immediately === true};
  }

  //---- 4b. Автоподстановка инструкций перед первым сообщением пользователя в чате ----
  // Пользователь может просто набрать вопрос и нажать Enter: правила ТВП + дополнение TOS2
  // подставляются перед его текстом одним сообщением, без ручного вызова start().
  const PREAMBLE_MARK = 'Ты подключена к реальной машине.';
  function currentChat() {
    const chats = (() => { try { return JSON.parse(W.localStorage.getItem('chattest_chats') || '[]'); } catch (_) { return []; } })();
    if (!Array.isArray(chats) || !chats.length) return null;
    return chats.slice().sort((a, b) => new Date(b.updatedAt) - new Date(a.updatedAt))[0];
  }
  function chatKey() {
    const c = currentChat();
    return String((c && (c.id || c.key || c.title)) || 'chat0').slice(0, 80);
  }
  function preambleSeen() {
    const c = currentChat(), msgs = (c && c.messages) || [];
    if (msgs.some((m) => m && m.role === 'user' && String(m.content || '').indexOf(PREAMBLE_MARK) >= 0)) return true;
    try { return W.localStorage.getItem('oxa_preamble_' + chatKey()) === '1'; } catch (_) { return false; }
  }
  function markPreamble() {
    try { W.localStorage.setItem('oxa_preamble_' + chatKey(), '1'); } catch (_) {}
  }
  let autoPreambleInstalled = false, preambleBusy = false;
  function installAutoPreamble() {
    if (autoPreambleInstalled) return;
    autoPreambleInstalled = true;
    const hook = (e) => {
      if (e.__oxAgentSend || e.__oxAutoPreamble || preambleBusy) return;
      if (e.type === 'keydown') {
        if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
      } else if (!(e.target && e.target.closest && e.target.closest('.send-btn'))) return;
      const text = readInput().trim();
      if (!text || loop.lastReport || loop.pendingReport || loop.sending || captchaVisible() || busyGate()) return;
      if (text.indexOf(PREAMBLE_MARK) >= 0 || preambleSeen()) { markPreamble(); return; }
      e.preventDefault(); e.stopPropagation();
      preambleBusy = true;
      buildPrompt(text).then((prompt) => {
        if (preambleSeen() || loop.lastReport || loop.sending) return;
        // buildPrompt(text) уже заканчивается строкой «ЦЕЛЬ: <текст пользователя>» — не дублируем вопрос
        const combined = prompt;
        W.__oxalphaAgent.lastPrompt = prompt;
        loop.on = true; loop.steps = 0; loop.reminds = 0;
        markPreamble();
        sNew(text); sLog('sent', {what: 'автопреамбула + запрос', text: combined});
        return submitText(combined, {pendingReport: combined, what: 'инструкции + запрос'}).then((m) => {
          log('автопреамбула: ' + combined.length + ' симв., ' + m);
          if (/доставлено/.test(m)) sStatus('инструкции и запрос доставлены, жду ответ');
        });
      }).catch((err) => log('автопреамбула: ' + err)).finally(() => { preambleBusy = false; });
    };
    document.addEventListener('keydown', hook, true);
    document.addEventListener('click', hook, true);
  }

  // ---- 5. Session log (IndexedDB tamperos/sessions, same as 0.4.7) ----
  let dbC = null;
  function sdb() {
    return new Promise((resolve, reject) => {
      if (dbC) return resolve(dbC);
      try {
        const rq = indexedDB.open('tamperos', 1);
        rq.onupgradeneeded = () => { const d = rq.result; if (!d.objectStoreNames.contains('sessions')) d.createObjectStore('sessions', {keyPath: 'id'}); };
        rq.onsuccess = () => { dbC = rq.result; dbC.onversionchange = () => { dbC.close(); dbC = null; }; resolve(dbC); };
        rq.onerror = () => reject(rq.error);
      } catch (e) { reject(e); }
    });
  }
  function sPut(s) {
    sdb().then((d) => { try { d.transaction('sessions', 'readwrite').objectStore('sessions').put(s); } catch (e) { dbC = null; } }).catch(() => { dbC = null; });
  }
  const pad = (n) => String(n).padStart(2, '0');
  function sNew(goal) {
    const d = new Date();
    sess = {id: `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`,
      host: location.host, url: location.href, goal, started: d.toISOString(), updated: d.toISOString(), status: 'идёт', steps: 0, events: []};
    sPut(sess);
    return sess;
  }
  function sLog(kind, o) {
    if (!sess) return;
    sess.events.push(Object.assign({t: new Date().toISOString(), kind}, o));
    sess.updated = new Date().toISOString(); sess.steps = loop.steps;
    sPut(sess);
  }
  function sStatus(st) { loop.status = st; if (sess) { sess.status = st; sLog('note', {text: st}); } log('статус: ' + st); paintBar(); }

  // ---- 6. Answer pipeline ----
  function captchaVisible(deep) {
    try {
      if (document.querySelector('.cf-turnstile, iframe[src*="challenges.cloudflare.com"], [data-captcha]')) return true;
      // innerText форсит layout — только по запросу диагностики, не на каждом ответе во время стрима
      if (deep && document.body && /turnstile|проверка, что вы|verify you are human/i.test(document.body.innerText.slice(-2000))) return true;
    } catch (_) {}
    return false;
  }
  function chatState() {
    try {
      const chats = JSON.parse(W.localStorage.getItem('chattest_chats') || '[]');
      if (!Array.isArray(chats) || !chats.length) return null;
      const c = chats.slice().sort((a, b) => new Date(b.updatedAt) - new Date(a.updatedAt))[0];
      return {id: c.id, updatedAt: c.updatedAt, msgs: (c && Array.isArray(c.messages)) ? c.messages : []};
    } catch (e) { log('chattest_chats: ' + e); return null; }
  }
  function lastAnswerRaw() {
    const c = chatState();
    if (!c) return '';
    for (let i = c.msgs.length - 1; i >= 0; i--) {
      const m = c.msgs[i];
      // Сообщения об ошибке/лимите не являются ответом модели: их текст не прогоняется через машину
      if (m && m.role === 'assistant' && !m.error && typeof m.content === 'string' && m.content) return m.content;
    }
    return '';
  }
  function lastErrorMsg() {
    const c = chatState();
    if (!c) return null;
    for (let i = c.msgs.length - 1; i >= 0; i--) {
      const m = c.msgs[i];
      if (m && m.role === 'assistant' && m.error) return m;
    }
    return null;
  }
  const errKey = (m) => m ? String(m.timestamp || '') + '|' + String(m.content || '') : '';
  let seenErrKey = errKey(lastErrorMsg());
  function handleTransportError(m) {
    const k = errKey(m);
    if (!m || k === seenErrKey) return null;
    seenErrKey = k;
    const text = String(m.content || '');
    const lim = !!m.limitExhausted || /429|лимит|limit|turnstile|капч/i.test(text);
    W.__oxalphaAgent.lastError = {text: text.slice(0, 500), limitExhausted: lim, limitType: m.limitType || 'default'};
    loop.lastError = W.__oxalphaAgent.lastError;
    loop.awaiting = false; loop.sending = false;
    // Отправка не состоялась: отчёт остаётся доступным для повтора
    if (loop.pendingReport && !loop.lastReport) loop.lastReport = loop.pendingReport;
    sLog('note', {text: `доставка прервана: ${lim ? 'лимит/проверка' : 'ошибка'} — ${text.slice(0, 200)}`});
    return idle(lim ? 'лимит/проверка: отчёт сохранён, повтори позже' : 'ошибка отправки: отчёт сохранён');
  }
  // Подтверждение доставки по новому пользовательскому сообщению в chattest_chats.
  // Побеждает ошибка: при 429 сайт добавляет и наше сообщение, и assistant{error:true,limitExhausted:true}.
  function watchDelivery(sentText, before, opts) {
    const head = String(sentText || '').slice(0, 120);
    const base = (before && Array.isArray(before.msgs)) ? before.msgs.length : 0;
    const started = Date.now();
    return new Promise((resolve) => {
      const check = () => {
        const c = chatState();
        const tail = c ? (c.id === before.id ? c.msgs.slice(base) : c.msgs) : [];
        const em = tail.filter((m) => m && m.role === 'assistant' && m.error).pop();
        if (em) {
          const msg = handleTransportError(em);
          return resolve(msg || 'лимит/ошибка: отчёт сохранён');
        }
        const hit = tail.some((m) => m && m.role === 'user' && typeof m.content === 'string' &&
          (m.content === sentText || m.content.slice(0, 120) === head));
        if (hit) {
          loop.lastError = null; W.__oxalphaAgent.lastError = null;
          loop.pendingReport = '';   // доставлено — повторный отчёт из страховки не нужен
          if (opts.consumeReport) { loop.lastReport = ''; W.__oxalphaAgent.lastResult = null; loop.awaiting = true; }
          sLog('note', {text: `доставка подтверждена: ${opts.what}`});
          paintBar();
          return resolve(opts.what + ': доставлено');
        }
        if (Date.now() - started > 4000) {
          loop.awaiting = false;
          if (opts.pendingReport && !loop.lastReport) loop.lastReport = opts.pendingReport;
          return resolve(idle('доставка не подтверждена за 4 с: отчёт сохранён, проверь экран'));
        }
        W.setTimeout(check, 150);
      };
      W.setTimeout(check, 150);
    });
  }
  // ---- Заслон самому сайту: Enter и .send-btn не проходят, пока модель/машина заняты ----
  function siteBusy() {
    const ph = W.__oxPhase;
    if (ph && ph !== 'idle') return true;
    try { if (document.querySelector('.stop-btn')) return true; } catch (_) {}
    return false;
  }
  function machineBusy() {
    const st = W.OxMachine && W.OxMachine.status(), s = (st && st.state) || '';
    return !!loop.busy || /считает|загрузка|перезапуск/i.test(s);
  }
  // Готовый отчёт и нет отправки в полёте → ручная отправка кнопкой всегда разрешена
  const manualReady = () => !!loop.lastReport && !loop.sending && !loop.awaiting && !loop.busy && !machineBusy() && !captchaVisible();
  function busyGate() {
    if (loop.sending) return true;
    if (manualReady()) return false;
    // Пустая машина (нет готового отчёта) пропускает вопрос пользователя: он запустит новый цикл.
    // Блокируем только пока реально считает машина, идёт наша отправка или висит капча.
    if (loop.busy || machineBusy() || captchaVisible()) return true;
    return false;
  }
  // Очередь отправок по-прежнему ждёт, пока модель освободится
  const modelIdle = () => !busyGate() && !captchaVisible() && !siteBusy();
  // Отправка готового отчёта: пустое поле → только отчёт, вопрос в поле → «отчёт + вопрос».
  // Идём через submitText (setInput + один Enter через 50 мс), т.к. React-состояние поля
  // после синхронного input-события ещё не успевает обновиться к моменту клика/Enter.
  function sendReadyReport() {
    if (!manualReady() || loop.sending || captchaVisible()) return false;
    const rep = api.report();
    if (!rep) return false;
    const cur = readInput().trim();
    const payload = dedupeSend(cur ? rep + '\n\n' + cur : rep);
    if (!payload) return false;
    submitText(payload, {pendingReport: payload, what: cur ? 'отчёт + вопрос' : 'отчёт'}).then((m) => {
      log('отправка отчёта: ' + m);
      barNote(m);
    });
    return true;
  }
  // Прозрачный клик-ловец поверх .send-btn: кнопка сайта disabled при пустом поле,
  // поэтому клик по ней не доходит до обработчиков — ловим его своим элементом.
  function syncSendHit() {
    const btns = Array.from(document.querySelectorAll('.send-btn'));
    const btn = btns.find((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; }) || btns[0] || null;
    let hit = document.getElementById('oxa-send-hit');
    const need = !!btn && manualReady() && !readInput().trim() && !captchaVisible() && !loop.sending;
    if (!need) { if (hit) hit.style.display = 'none'; return; }
    if (!hit) {
      hit = document.createElement('button');
      hit.id = 'oxa-send-hit'; hit.type = 'button'; hit.title = 'Отправить отчёт машины';
      hit.addEventListener('click', (e) => {
        e.preventDefault(); e.stopPropagation();
        if (!sendReadyReport()) barNote('отчёт ещё не готов или отправка уже идёт');
      });
      (document.body || document.documentElement).appendChild(hit);
    }
    const r = btn.getBoundingClientRect();
    if (!r.width || !r.height) { hit.style.display = 'none'; return; }
    hit.style.display = 'block';
    hit.style.left = r.left + 'px'; hit.style.top = r.top + 'px';
    hit.style.width = r.width + 'px'; hit.style.height = r.height + 'px';
    hit.style.borderRadius = (W.getComputedStyle ? W.getComputedStyle(btn).borderRadius : '8px') || '8px';
  }
  let siteSendBlocked = false, gateNoteAt = 0;
  function blockSiteSend() {
    if (siteSendBlocked) return;
    siteSendBlocked = true;
    const gate = (e) => {
      if (e.__oxAgentSend) return;
      if (e.type === 'keydown') {
        if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
      } else if (!(e.target && e.target.closest && e.target.closest('.send-btn'))) return;
      if (busyGate()) {
        e.preventDefault(); e.stopPropagation();
        if (Date.now() - gateNoteAt > 1500) {
          gateNoteAt = Date.now();
          barNote(loop.sending ? 'отправка уже идёт' : 'машина/модель занята: отправка заблокирована');
        }
        return;
      }
      // Отчёт готов → отправляем сами (в т.ч. при пустом поле), иначе пропускаем сайт как есть
      if (manualReady() && sendReadyReport()) { e.preventDefault(); e.stopPropagation(); return; }
      // Пустая машина: вопрос пользователя уходит как есть и запускает новый цикл
      if (!manualReady() && loop.awaiting && readInput().trim()) {
        loop.awaiting = false; loop.reminds = 0; paintBar();
      }
    };
    document.addEventListener('keydown', gate, true);
    document.addEventListener('click', gate, true);
  }
  // Выкидываем копии уже известного отчёта/слотов из склеиваемого текста
  function dedupeSend(text) {
    let s = String(text || '').trim();
    for (const r of [loop.lastReport, loop.pendingReport].filter(Boolean)) {
      const first = s.indexOf(r);
      if (first < 0) continue;
      let idx = s.indexOf(r, first + r.length);
      while (idx >= 0) {
        s = (s.slice(0, idx) + s.slice(idx + r.length)).replace(/^\n\n/, '');
        idx = s.indexOf(r, first + r.length);
      }
    }
    return s.replace(/\n{3,}/g, '\n\n').trim();
  }
  // Единая точка отправки: один Enter, проверка доставки, сохранение при ошибке
  function submitText(text, opts) {
    const before = chatState();
    const ok = paste(text, true);
    if (!ok) return Promise.resolve('поле ввода не найдено');
    loop.pendingReport = opts.pendingReport || text;
    loop.lastError = null; api.lastError = null;
    loop.sending = true; paintBar();
    return watchDelivery(text, before, {
      consumeReport: opts.consumeReport !== false,
      pendingReport: loop.pendingReport,
      what: opts.what || 'отчёт'
    }).finally(() => { loop.sending = false; paintBar(); });
  }
  // Очередь: два одинаковых запроса схлопываются в одно сообщение; уходит только когда модель ждёт
  function enqueueSend(text, opts) {
    const clean = dedupeSend(text);
    if (!clean) return;
    if (loop.queued) {
      if (clean.includes(loop.queued)) loop.queued = dedupeSend(clean);
      else if (!loop.queued.includes(clean)) loop.queued = dedupeSend(loop.queued + '\n\n' + clean);
      loop.queueOpts = Object.assign({}, loop.queueOpts, opts);
    } else {
      loop.queued = clean;
      loop.queueOpts = Object.assign({}, opts);
    }
    flushQueue();
  }
  function flushQueue() {
    if (!loop.queued || loop.sending || !modelIdle()) return;
    const text = dedupeSend(loop.queued), opts = loop.queueOpts || {};
    loop.queued = ''; loop.queueOpts = null;
    submitText(text, Object.assign({pendingReport: text}, opts)).then((m) => {
      if (/доставлено/.test(m) && opts.onDelivered) opts.onDelivered();
      barNote(m);
    });
  }
  // Хук вставки: после вычисления кладёт в поле отчёт (+ набранный вопрос), НЕ отправляет сам.
  // Отправку делает пользователь кнопкой сайта / ↥ — это реальный жест, капча не триггерится.
  function onReportReady() {
    const rep = api.report();
    if (!rep || loop.sending || captchaVisible()) return;
    const userText = readInput().trim();
    const combined = dedupeSend(rep + (userText ? '\n\n' + userText : ''));
    if (setInput(combined)) barNote('хук: отчёт' + (userText ? ' + вопрос' : '') + ' в поле, нажми «Отправить»');
  }
  async function tlStep(text, how) {
    if (loop.busy) return;
    loop.busy = true;
    let hookFired = false;
    sLog('reply', {how, text});
    try {
      let doc = extractDoc(text), source = 'localStorage';
      if (!doc) { doc = docFromDOM(); source = 'экран'; }
      if (!doc) {
        if (tlIsDone(text)) {
          loop.steps = 0; loop.awaiting = false; sStatus('DONE: модель закончила, итог в чате'); loop.on = false;
          return;
        }
        if (tlLooksFinal(text)) { sStatus('похоже на итог без DONE: «закончить» или «напомнить формат»?'); return; }
        const why = whyNoDoc(text);
        loop.reminds = (loop.reminds || 0) + 1;
        if (loop.send && loop.reminds <= 2 && paste(TL_REMIND, true)) {
          sLog('sent', {what: 'напоминание формата', text: TL_REMIND});
          sStatus(`нет документа ТВП (${why}) — напоминание ${loop.reminds}/2`);
          return;
        }
        loop.steps = 0; loop.awaiting = false; sStatus(`нет документа ТВП (${why}) — жду тебя`);
        return;
      }
      loop.reminds = 0;
      loop.lastDoc = doc;
      sStatus(`шаг ${loop.steps + 1}: документ из ${source}, ${doc.length} симв., прогон…`);
      const M = W.OxMachine;
      if (!M) { sStatus('OxMachine не найден: установи ox-machine-lib.user.js'); return; }
      const r = await M.runTvp(doc);
      stats.tvpRuns++;
      if (!r.ok) { sStatus('прогон не удался: ' + r.error); return; }
      W.__oxalphaAgent.lastResult = r.result || null;
      const rep = fullReport(r.result, source, doc);
      loop.lastReport = rep; loop.pendingReport = ''; loop.awaiting = false; hookFired = true;
      const cs = chatState(); loop.reportBase = cs ? cs.msgs.length : 0;
      loop.lastError = null; W.__oxalphaAgent.lastError = null;
      loop.steps++;
      const total = (r.result.summary.match(/total: [^\n]*/) || [''])[0];
      sLog('run', {doc, report: rep, total, sent: false});
      // Персистентная копия отчёта в /home/tos_state.json (IDBFS) — переживает перезагрузку страницы
      M.saveState({lastReport: rep, lastDoc: doc, goal: loop.goal, total, savedAt: new Date().toISOString()})
        .catch((e) => log('сохранение состояния в /home: ' + e));
      console.log('[oxalpha-agent] ОТЧЁТ МАШИНЫ\n' + rep);
      if (loop.send) {
        // только ручной/явно разрешённый режим; по умолчанию выключен из-за капчи
        if (captchaVisible()) { sStatus('капча на экране: отчёт в консоли, в чат не отправлен'); return; }
        setTimeout(() => { if (paste(rep, true)) sStatus(`шаг ${loop.steps}: ${total}, отправлено`); }, 3000);
      } else {
        sStatus(`шаг ${loop.steps}: ${total} · отчёт в консоли (__oxalphaAgent.lastReport), в чат не отправлен`);
      }
      if (loop.steps >= 15) { loop.on = false; sStatus('15 шагов подряд: результат в консоли, «дальше» отправит'); }
    } catch (e) { sStatus('💥 ' + (e.message || e)); }
    finally {
      loop.busy = false;
      if (loop.hook && hookFired) W.setTimeout(onReportReady, 0);
    }
  }
  const TL_MAX_CONT = 3;
  async function tlReply(text, how) {
    const trunc = tlTruncated(text);
    if (trunc) {
      loop.cont = loop.cont || {parts: [], hows: []};
      loop.cont.parts.push(text); loop.cont.hows.push(how);
      const n = loop.cont.parts.length;
      sLog('reply', {how: `${how}, оборван по длине (${trunc}), часть ${n}`, text});
      if (n > TL_MAX_CONT) { loop.cont = null; sStatus(`ответ оборван по длине ${n} раз подряд — стоп (${trunc})`); loop.on = false; return; }
      const btn = contBtn();
      let via;
      loop.truncEl = lastOfSel('.msg-assistant');
      if (btn && !tlClicked.has(btn)) { tlClicked.add(btn); btn.click(); via = 'нажал «Продолжить»'; }
      else if (paste('continue', true)) via = 'отправил «continue»';
      else { loop.cont = null; sStatus('ответ оборван по длине, продолжить нечем'); loop.on = false; return; }
      sLog('note', {text: `обрыв по длине (${trunc}) → продолжение ${n}: ${via}`});
      sStatus(`ответ оборван по длине → продолжение ${n}/${TL_MAX_CONT}: ${via}, жду`);
      return;
    }
    if (loop.cont) {
      const parts = loop.cont.parts.concat([text]), hows = loop.cont.hows.concat([how]);
      loop.cont = null;
      sLog('note', {text: `склеил ответ из ${parts.length} частей (${hows.join(' + ')})`});
      return tlStep(tlGlue(parts), hows.join(' + ') + ', склеено');
    }
    return tlStep(text, how);
  }
  function onAnswer(text) {
    stats.answers++;
    W.__oxalphaAgent.lastAnswer = text;
    loop.lastError = null; W.__oxalphaAgent.lastError = null;
    const bad = (text.match(/\uFFFD/g) || []).length;
    log(`ответ: ${text.length} симв., битых ${bad}`);
    if (captchaVisible()) { sStatus('капча на экране: ответ не прогнан'); return; }
    return Promise.resolve(tlReply(text, 'localStorage')).catch((e) => sStatus('💥 ' + (e.message || e)));
  }

  let seen = W.localStorage.getItem('chattest_chats') || '';
  let seenAns = lastAnswerRaw(), candAns = '', ansTimer = 0;
  // Storage меняется на каждом состоянии сайта, включая стрим. Дедупликация по тексту
  // последнего ответа + 600 мс тишины: один ответ = один прогон, без шторма машин во время потока.
  function tick() {
    try {
      attachBar();
      flushQueue();
      const raw = W.localStorage.getItem('chattest_chats') || '';
      if (raw !== seen) {
        seen = raw;
        // Ручная отправка отчёта пользователем (Enter / кнопка сайта): потребить отчёт, как при watchDelivery
        if (loop.lastReport) {
          const c = chatState();
          const tail = (c && loop.reportBase) ? c.msgs.slice(loop.reportBase) : [];
          const head = loop.lastReport.slice(0, 80);
          const sent = tail.some((m) => m && m.role === 'user' && typeof m.content === 'string' &&
            (m.content === loop.lastReport || m.content.indexOf(head) >= 0 ||
             (m.content.length > 80 && loop.lastReport.indexOf(m.content.slice(0, 80)) >= 0)));
          if (sent) {
            loop.lastReport = ''; loop.pendingReport = ''; W.__oxalphaAgent.lastResult = null;
            loop.awaiting = true; loop.lastError = null; W.__oxalphaAgent.lastError = null;
            sLog('note', {text: 'ручная отправка отчёта подтверждена в chattest_chats'});
            paintBar();
          }
        }
        const em = lastErrorMsg();
        if (em) handleTransportError(em);
        const text = lastAnswerRaw();
        if (text === seenAns) stats.debounced++;
        if (text && text !== seenAns && text !== candAns) {
          candAns = text;
          clearTimeout(ansTimer);
          ansTimer = W.setTimeout(() => {
            const cur = lastAnswerRaw();
            if (cur === candAns && cur !== seenAns) { seenAns = cur; onAnswer(cur); }
            candAns = '';
          }, 600);
        }
      }
    } catch (e) { log('tick: ' + e); }
    W.setTimeout(tick, 400);
  }

  // ---- 7. Diagnostics + console API ----
  function collectDiag() {
    const out = [];
    const add = (k, v) => out.push(`### ${k}\n${typeof v === 'string' ? v : JSON.stringify(v, null, 2)}`);
    add('Мета', {url: location.href, title: document.title, at: new Date().toISOString(), captcha: captchaVisible(true)});
    const overlays = [];
    qsa('[role="dialog"], [role="alertdialog"], .modal, .ox-verify-modal, .ox-continue-bar, .msg-error, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]').forEach((e) => {
      const r = e.getBoundingClientRect();
      if (r.width || r.height) overlays.push({tag: e.tagName, cls: String(e.className || '').slice(0, 120), text: String(e.innerText || e.getAttribute('title') || '').trim().slice(0, 400), size: [Math.round(r.width), Math.round(r.height)]});
    });
    add('Оверлеи / капча / ошибки', overlays.slice(0, 12));
    const btns = [];
    qsa('button, a[role="button"], [data-tip]').forEach((e) => {
      const t = label(e);
      if (/продолжить|continue|проверить|verify|капча|ошибк|retry|повтор|лимит/i.test(t)) btns.push({text: t.slice(0, 120), cls: String(e.className || '').slice(0, 100), disabled: !!e.disabled});
    });
    add('Кнопки-подозреваемые', btns.slice(0, 15));
    const chats = (() => { try { return JSON.parse(W.localStorage.getItem('chattest_chats') || '[]'); } catch (_) { return []; } })();
    const last = Array.isArray(chats) ? chats.slice().sort((a, b) => new Date(b.updatedAt) - new Date(a.updatedAt))[0] : null;
    add('Последние сообщения (storage)', ((last && last.messages) || []).slice(-4).map((m) => ({role: m.role, error: !!m.error, limitExhausted: !!m.limitExhausted, len: (m.content || '').length, head: String(m.content || '').slice(0, 500)})));
    add('Доставка', {awaiting: loop.awaiting, pendingReport: loop.pendingReport.length, lastError: loop.lastError, preambleSeen: preambleSeen(), lastPrompt: loop.lastPrompt.length});
    add('Агент / петля / машина', Object.assign({}, stats, {loop: Object.assign({}, loop, {busy: undefined}), machine: W.OxMachine ? W.OxMachine.status() : null}));
    return out.join('\n\n');
  }
  async function toClipboard(text) {
    try { await navigator.clipboard.writeText(text); return true; }
    catch (_) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text; ta.style.cssText = 'position:fixed;left:-9999px;top:0';
        document.body.appendChild(ta); ta.select();
        const ok = document.execCommand('copy');
        ta.remove(); return ok;
      } catch (e) { return false; }
    }
  }
  const idle = (m) => { sStatus(m); return m; };
  const api = Object.assign(stats, {
    loop, lastAnswer: '', lastResult: null, lastPrompt: '', lastDoc: '', lastReport: '', lastDiag: '', lastError: null,
    status: () => W.OxMachine ? W.OxMachine.status() : null,
    start, sendPrompt: start, prompt: start,
    runNow: (immediately) => {
      if (uiLocked()) return idle('интерфейс заблокирован: задача ещё выполняется');
      const t = lastAnswerRaw(); return t ? onAnswer(t) : null;
    },
    report: () => loop.lastReport || loop.pendingReport || (W.__oxalphaAgent.lastResult ? fullReport(W.__oxalphaAgent.lastResult, 'localStorage', loop.lastDoc) : ''),
    // Восстановить отчёт после лимита/ошибки отправки (из памяти или из лога текущей сессии)
    restore: () => {
      let txt = loop.lastReport || loop.pendingReport;
      if (!txt && sess) {
        const ev = (sess.events || []).filter((e) => e.kind === 'run' && e.report).pop();
        if (ev) txt = ev.report;
      }
      if (txt) {
        loop.lastReport = txt; loop.awaiting = false; loop.lastError = null;
        api.lastError = null; paintBar();
      }
      return txt || '';
    },
    sendReport: (immediately) => {
      if (loop.sending) return Promise.resolve(idle('отправка уже идёт'));
      const rep = api.report();
      if (!rep) return Promise.resolve(idle('машина пустая: отчёта ещё нет'));
      if (immediately !== true) return Promise.resolve(paste(rep, false) ? 'отчёт в поле ввода' : 'поле ввода не найдено');
      // Если хук уже вставил отчёт (+ вопрос) в поле — отправляем содержимое поля, не перезаписывая
      const cur = readInput().trim(), hasReport = cur && rep && cur.indexOf(rep.slice(0, 80)) >= 0;
      const payload = hasReport ? dedupeSend(cur) : rep;
      enqueueSend(payload, {pendingReport: rep, what: hasReport ? 'отчёт + вопрос' : 'отчёт'});
      return Promise.resolve(loop.queued || 'отчёт поставлен в очередь: жду модель');
    },
    stop: () => { loop.on = false; sStatus('остановлено вручную'); },
    // Неблокирующий режим: после вычисления отправить отчёт + текст из поля одним сообщением
    setHook: (on) => {
      loop.hook = on === true;
      sStatus(loop.hook ? 'хук включён: после цикла вставить отчёт + текст из поля, отправит пользователь' : 'хук выключен: ручная отправка');
      return loop.hook;
    },
    // Принудительно снять блокировку интерфейса (если задача зависла / отправка не подтвердилась)
    unlock: () => {
      loop.sending = false; loop.awaiting = false; loop.busy = false;
      sStatus('блокировка снята вручную');
      return 'разблокировано';
    },
    collectDiag,
    diag: () => { const d = collectDiag(); W.__oxalphaAgent.lastDiag = d; toClipboard(d); console.log(d); return d; },
    session: () => sess,
    copyReport: () => toClipboard(api.report()).then((ok) => { console.log('[oxalpha-agent] отчёт в буфере:', ok); return ok; }),
    copyLogs: (all) => api.logs(all).then((t) => toClipboard(t).then((ok) => { console.log('[oxalpha-agent] лог в буфере:', ok, t.length + ' симв.'); return ok; })),
    copyDiag: () => { const d = collectDiag(); W.__oxalphaAgent.lastDiag = d; return toClipboard(d).then((ok) => { console.log('[oxalpha-agent] диагностика в буфере:', ok); return ok; }); },
    copyAllAnswers: () => {
      const chats = (() => { try { return JSON.parse(W.localStorage.getItem('chattest_chats') || '[]'); } catch (_) { return []; } })();
      const out = (Array.isArray(chats) ? chats : []).map((c, ci) =>
        ((c && c.messages) || []).map((m, mi) => m && m.role === 'assistant' && m.content
          ? `### чат ${ci + 1}: ${c.title || c.name || c.id || '?'} · сообщение ${mi + 1}\n${m.content}` : ''
        ).filter(Boolean).join('\n\n')
      ).filter(Boolean).join('\n\n---\n\n');
      return toClipboard(out).then((ok) => { console.log('[oxalpha-agent] все ответы в буфере:', ok, out.length + ' симв.'); return ok; });
    },
    copyDOM: () => {
      const d = collectDiag() + '\n\n### DOM\n' + document.documentElement.outerHTML.slice(0, 2000000);
      W.__oxalphaAgent.lastDiag = d;
      return toClipboard(d).then((ok) => { console.log('[oxalpha-agent] DOM в буфере:', ok, d.length + ' симв.'); return ok; });
    },
    // Лог машины из IndexedDB tamperos/sessions: по умолчанию текущая сессия, all=true — все.
    logs: (all) => new Promise((resolve) => {
      try {
        const rq = indexedDB.open('tamperos', 1);
        rq.onerror = () => resolve('');
        rq.onsuccess = () => {
          const d = rq.result;
          const q = d.transaction('sessions').objectStore('sessions').getAll();
          q.onerror = () => { d.close(); resolve(''); };
          q.onsuccess = () => {
            const ss = (q.result || []).sort((a, b) => String(b.started).localeCompare(String(a.started)));
            const src = all ? ss : (sess ? [sess] : ss.slice(0, 1));
            const out = src.map((s) => '# ' + s.id + ' (' + s.status + ', шагов ' + s.steps + ', цель: ' + (s.goal || '—') + ')\n\n' +
              s.events.map((e) => e.kind === 'run' ? '[прогон] ' + e.total + '\n' + e.report : e.kind === 'note' ? '> ' + e.text : '').filter(Boolean).join('\n\n')).join('\n\n---\n\n');
            d.close(); resolve(out);
          };
        };
      } catch (e) { resolve(''); }
    }),
    // ---- OxMachine 1.1.0: пакеты, дефы, HTTP, /home и мост рендера ----
    ensure: (...pkgs) => {
      const M = W.OxMachine;
      if (!M || !M.ensure) return Promise.resolve('нужна OxMachine >= 1.1.0');
      const list = pkgs.length === 1 && Array.isArray(pkgs[0]) ? pkgs[0] : pkgs;
      return M.ensure(list).then((r) => {
        const msg = r.ok ? 'пакеты: ' + JSON.stringify(r.result.installed) : 'ensure: ' + r.error;
        sStatus(msg); return msg;
      });
    },
    defs: (op, text) => {
      const M = W.OxMachine;
      if (!M || !M.defs) return Promise.resolve('нужна OxMachine >= 1.1.0');
      return M.defs(op || 'list', text).then((r) => {
        if (!r.ok) { sStatus('дефы: ' + r.error); return r.error; }
        sStatus('дефы [' + (r.result.names || []).join(', ') + ']');
        return r.result;
      });
    },
    http: (method, url, body, headers) => {
      const M = W.OxMachine;
      if (!M || !M.http) return Promise.resolve({status: 0, ok: false, error: 'нужна OxMachine >= 1.1.0'});
      return M.http(method, url, body, headers);
    },
    fs: () => (W.OxMachine && W.OxMachine.ls) ? W.OxMachine.ls() : Promise.resolve([]),
    readHome: (path) => (W.OxMachine && W.OxMachine.read) ? W.OxMachine.read(path) : Promise.resolve(''),
    saveHome: (path, text) => (W.OxMachine && W.OxMachine.save) ? W.OxMachine.save(path, text) : Promise.resolve('нужна OxMachine'),
    persistedState: () => (W.OxMachine && W.OxMachine.loadState) ? W.OxMachine.loadState() : Promise.resolve(null),
    restorePersisted: () => {
      const M = W.OxMachine;
      if (!M || !M.loadState) return Promise.resolve('');
      return M.loadState().then((s) => {
        if (s && s.lastReport) {
          loop.lastReport = s.lastReport; loop.awaiting = false; loop.lastError = null;
          api.lastError = null; paintBar(); return s.lastReport;
        }
        return '';
      });
    },
    render: (content, title, mime) => (W.OxMachine && W.OxMachine.render) ? W.OxMachine.render(content, title, mime) : null,
    // DOM-мост из консоли: api.dom('find', {selector:'h1'}), api.dom('templates', {data:{...}}), api.dom('clear')
    dom: (op, payload) => domOp({op: op || 'find', payload: payload || {}}),
    // Включить / выключить (гибернация) ВМ из консоли; без аргумента — переключить
    power: (on) => {
      const M = W.OxMachine;
      if (!M || !M.hibernate) return Promise.resolve('нужна OxMachine >= 1.3.0');
      const cur = !!(M.status && M.status().powered);
      if (typeof on === 'boolean' && on === cur) return Promise.resolve(cur ? 'ВМ уже включена' : 'ВМ уже выключена');
      return togglePower().then(() => (M.status && M.status().powered) ? 'ВМ включена' : 'ВМ в гибернации');
    },
    // Принудительное пробуждение с диагностикой (сброс воркера перед запуском)
    vmBoot: () => {
      const M = W.OxMachine;
      if (!M || !M.wake) return Promise.resolve('нужна OxMachine >= 1.3.1');
      M.stop(); vmErr = '';
      return M.wake().then((r) => {
        const st = M.status();
        log('vmBoot: ' + JSON.stringify({wake: r, status: st}));
        paintBar();
        return {wake: r, status: st};
      });
    }
  });
  W.__oxalphaAgent = api;

  // ---- 8. Inline status + action bar docked above the composer (no floating/popup UI) ----
  const BAR_CSS =
    '#oxa-bar{display:flex;flex-wrap:wrap;align-items:center;gap:4px;margin:0 0 6px;padding:4px 6px;' +
    'border:1px solid #3b4255;border-radius:8px;background:#14171f;color:#e8ecf4;' +
    'font:12px/1.4 ui-monospace,Consolas,monospace;opacity:.92}' +
    '#oxa-bar[data-state="вычисляет"]{border-color:#c98b32}' +
    '#oxa-bar[data-state="готов к отправке"]{border-color:#3b9c6b}' +
    '#oxa-bar[data-state="отправка…"],#oxa-bar[data-state="вычисляет"]{border-color:#c98b32}' +
    '#oxa-bar[data-state="ошибка"],#oxa-bar[data-state="лимит"],#oxa-bar[data-state="капча"]{border-color:#c44}' +
    '#oxa-bar .st{flex:1 1 130px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#8fa3c8}' +
    '#oxa-bar .sep{width:1px;height:14px;background:#3b4255;margin:0 2px}' +
    '#oxa-bar button{background:transparent;color:#e8ecf4;border:1px solid transparent;border-radius:5px;' +
    'min-width:24px;height:24px;padding:0 5px;cursor:pointer;font:12px/1 sans-serif}' +
    '#oxa-bar button:hover{background:#2b3550;border-color:#4a5a80}' +
    '#oxa-bar button:disabled{opacity:.35;cursor:default}' +
    '#oxa-bar button:disabled:hover{background:transparent;border-color:transparent}' +
    '#oxa-bar .pwr{display:inline-flex;align-items:center;gap:6px;min-width:78px;height:24px;padding:0 7px 0 3px;' +
    'border:1px solid #3b4255;border-radius:999px;background:#232936;color:#9fb0cc;' +
    'font:11px/1 ui-monospace,Consolas,monospace;cursor:pointer;transition:background .2s,border-color .2s,color .2s}' +
    '#oxa-bar .pwr .knob{width:16px;height:16px;border-radius:50%;background:#64748b;transition:transform .2s,background .2s;box-shadow:0 0 0 1px rgba(0,0,0,.3)}' +
    '#oxa-bar .pwr[aria-checked="true"]{background:#12392b;border-color:#3b9c6b;color:#9ff0c8}' +
    '#oxa-bar .pwr[aria-checked="true"] .knob{background:#3b9c6b;transform:translateX(3px);box-shadow:0 0 8px #3b9c6b}' +
    '#oxa-bar .pwr.busy{opacity:.6;cursor:wait}' +
    '#oxa-bar .pwr-confirm{border-color:#c44!important;color:#ffb4b4!important;background:#3a1a1a!important}' +
    '#oxa-render{margin:0 0 6px;padding:6px 8px;border:1px solid #3b4255;border-radius:8px;' +
    'background:#14171f;color:#e8ecf4;font:12px/1.4 ui-monospace,Consolas,monospace;' +
    'max-height:320px;display:flex;flex-direction:column;gap:6px}' +
    '#oxa-render .hd{display:flex;align-items:center;gap:6px;color:#8fa3c8}' +
    '#oxa-render .hd .ttl{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
    '#oxa-render .hd button{background:transparent;color:#e8ecf4;border:1px solid #3b4255;border-radius:5px;' +
    'min-width:22px;height:22px;cursor:pointer;font:12px/1 sans-serif}' +
    '#oxa-render .body{overflow:auto;white-space:pre-wrap;word-break:break-word;margin:0}' +
    '#oxa-render img{max-width:100%;max-height:260px;object-fit:contain}' +
    '.ox-dom-hit{outline:2px solid #3b9c6b!important;outline-offset:2px;background:rgba(59,156,107,.12)!important}' +
    '#oxa-bar .pwr[aria-checked="false"]:not(.busy){border-color:#5a6478;background:#20242e;color:#9fb0cc}' +
    '#oxa-bar .pwr.busy{opacity:.75;cursor:wait;border-color:#c98b32!important;background:#332814!important;color:#ffd79a!important}' +
    '#oxa-bar .pwr.busy .knob{background:#c98b32!important;animation:oxa-pulse 1s infinite}' +
    '#oxa-bar .pwr-err, #oxa-bar .pwr-err[aria-checked="false"]{border-color:#c44!important;background:#3a1a1a!important;color:#ffb4b4!important}' +
    '#oxa-bar .pwr-err .knob{background:#c44!important}' +
    '@keyframes oxa-pulse{0%,100%{opacity:1}50%{opacity:.35}}' +
    // Тонкая рамка вокруг кнопки отправки сайта, когда ВМ включена: зелёная = готова, янтарная = считает, красная = капча/лимит
    'html[data-oxpower="on"] .send-btn{position:relative;transition:opacity .2s}' +
    'html[data-oxpower="on"] .send-btn::after{content:"";position:absolute;inset:-2px;border-radius:inherit;' +
    'border:1px solid #3b9c6b;pointer-events:none;transition:border-color .2s,box-shadow .2s}' +
    'html[data-oxpower="on"][data-oxmach="busy"] .send-btn{opacity:.55}' +
    'html[data-oxpower="on"][data-oxmach="busy"] .send-btn::after{border-color:#c98b32;box-shadow:0 0 7px rgba(201,139,50,.45);' +
    'animation:oxa-glow-busy 1s ease-in-out infinite}' +
    'html[data-oxpower="on"][data-oxmach="ready"] .send-btn::after{border-color:#3b9c6b;box-shadow:0 0 7px rgba(59,156,107,.45);' +
    'animation:oxa-glow 1.4s ease-in-out infinite}' +
    'html[data-oxpower="on"][data-oxmach="blocked"] .send-btn::after{border-color:#c44;box-shadow:0 0 7px rgba(204,68,68,.45)}' +
    '@keyframes oxa-glow{0%,100%{box-shadow:0 0 4px rgba(59,156,107,.35);opacity:.7}50%{box-shadow:0 0 14px rgba(59,156,107,.95);opacity:1}}' +
    '@keyframes oxa-glow-busy{0%,100%{box-shadow:0 0 4px rgba(201,139,50,.35);opacity:.55}50%{box-shadow:0 0 12px rgba(201,139,50,.9);opacity:1}}' +
    '#oxa-send-hit{position:fixed;display:none;z-index:2147483000;background:transparent;border:0;padding:0;margin:0;' +
    'cursor:pointer;box-shadow:none;outline:none}' +
    '#oxa-send-hit:hover{background:rgba(59,156,107,.08)}';
  const STATE_HINT = {
    'готов к отправке': 'Ответ готов: «Отправить» при пустом поле шлёт отчёт, при вопросе — отчёт + вопрос; пока машина считает, отправка заблокирована',
    'отправка…': 'Ответ в стадии отправки: ждём подтверждения доставки в chattest_chats',
    'пустая': 'Отчёт доставлен в чат, ждём ответ модели с новым документом ТВП',
    'лимит': 'Сайт отклонил отправку (лимит/проверка): отчёт сохранён, повтори после сброса',
    'ошибка': 'Ошибка доставки или машины: отчёт сохранён, смотри диагностику',
    'вычисляет': 'Машина выполняет документ ТВП',
    'загрузка…': 'Машина загружается / перезапускается',
    'капча': 'На экране проверка: ответ не отправляется',
    'ждёт': 'Ожидание ответа модели или запуска'
  };
  let noteTimer = 0, noteUntil = 0, vmErr = '';
  // Задача ушла / считается: блокируем действия харнесса, чтобы не перезаписать поле и не дублировать отправку.
  // В режиме хука поле свободно для набора; блокируется только момент самой отправки.
  function uiLocked() {
    if (loop.sending) return true;
    if (manualReady()) return false;
    return loop.hook ? siteBusy() : busyGate();
  }
  function stateText() {
    const st = W.OxMachine && W.OxMachine.status(), s = (st && st.state) || '';
    if (captchaVisible()) return 'капча';
    if (loop.lastError) return loop.lastError.limitExhausted ? 'лимит' : 'ошибка';
    if (/ошибка/i.test(s)) return 'ошибка';
    if (loop.busy || /считает/i.test(s)) return 'вычисляет';
    if (/загрузка|перезапуск/i.test(s)) return 'загрузка…';
    if (loop.sending) return 'отправка…';
    if (loop.awaiting) return 'пустая';
    if (loop.lastReport || api.lastResult) return 'готов к отправке';
    return 'ждёт';
  }
  function paintBar() {
    const b = document.getElementById('oxa-bar'); if (!b) return;
    const t = stateText(), el = b.querySelector('.st'), locked = uiLocked();
    const stM = W.OxMachine && W.OxMachine.status();
    const on = !!(stM && stM.powered);
    if (el && Date.now() >= noteUntil) {
      const line = 'состояние: ' + t + ' · ' + (on ? 'ВМ ВКЛ' : 'ВМ ВЫКЛ');
      if (el.textContent !== line) el.textContent = line;
      const hint = STATE_HINT[t];
      if (hint) el.title = hint + (locked ? ' · заблокировано, пока задача выполняется (⟳ / __oxalphaAgent.unlock() снимает)' : '');
    }
    const pwr = document.getElementById('oxa-power');
    if (pwr) {
      if (pwr.getAttribute('aria-checked') !== (on ? 'true' : 'false')) pwr.setAttribute('aria-checked', on ? 'true' : 'false');
      const busy = pwr.classList.contains('busy');
      pwr.classList.toggle('pwr-err', !!vmErr && !busy);
      const lbl = pwr.querySelector('.pwr-lbl');
      if (lbl) lbl.textContent = busy ? (on ? 'ВМ СОН…' : 'ВМ ЗАПУСК…') : (vmErr ? 'ВМ ОШИБКА' : (on ? 'ВМ ВКЛ' : 'ВМ ВЫКЛ'));
      pwr.title = vmErr
        ? 'Ошибка машины: ' + vmErr + ' (нажми, чтобы повторить)'
        : on
          ? 'Виртуальная машина включена (' + (stM.version || '?') + '): нажми, чтобы снять гибернацию и выключить (/home сохранится)'
          : 'Виртуальная машина выключена: нажми, чтобы проснуться и загрузить персистентную гибернацию';
    }
    ['insert', 'insert-send', 'start'].forEach((a) => {
      const btn = b.querySelector('button[data-act="' + a + '"]');
      if (btn) btn.disabled = locked;
    });
    // Рамка на кнопке отправки сайта: цвет показывает состояние включённой машины.
    const root = document.documentElement;
    if (root) {
      const powered = !!(W.OxMachine && W.OxMachine.status && W.OxMachine.status().powered);
      const mach = (captchaVisible() || t === 'лимит' || t === 'ошибка') ? 'blocked'
        : (loop.sending || loop.awaiting || loop.busy || /вычисляет|загрузка/i.test(t) || machineBusy() || siteBusy()) ? 'busy'
        : (loop.lastReport || api.lastResult) ? 'ready' : 'idle';
      if (root.dataset.oxpower !== (powered ? 'on' : 'off')) root.dataset.oxpower = powered ? 'on' : 'off';
      if (root.dataset.oxmach !== mach) root.dataset.oxmach = mach;
    }
    if (b.dataset.state !== t) b.dataset.state = t;
    syncSendHit();
  }
  function barNote(m) {
    const b = document.getElementById('oxa-bar'), el = b && b.querySelector('.st');
    if (el) el.textContent = 'состояние: ' + stateText() + ' · ' + m;
    noteUntil = Date.now() + 3000;
    clearTimeout(noteTimer); noteTimer = setTimeout(paintBar, 3000);
  }
  // Инлайновый вывод от !def render() / render_plot() из воркера — без плавающих окон.
  function drawRender(p) {
    const bar = document.getElementById('oxa-bar');
    if (!bar || !bar.parentNode) return;
    const raw = String(p.content == null ? '' : p.content);
    const cut = raw.length > 200000;
    const bodyText = cut ? raw.slice(0, 200000) + '\n… (обрезано, всего ' + raw.length + ' симв.)' : raw;
    let box = document.getElementById('oxa-render');
    if (!box) {
      box = document.createElement('div'); box.id = 'oxa-render';
      const hd = document.createElement('div'); hd.className = 'hd';
      const ttl = document.createElement('span'); ttl.className = 'ttl';
      const cp = document.createElement('button'); cp.type = 'button'; cp.title = 'Скопировать вывод'; cp.textContent = '⎘';
      const cl = document.createElement('button'); cl.type = 'button'; cl.title = 'Закрыть вывод'; cl.textContent = '×';
      cp.addEventListener('click', () => toClipboard(raw).then((ok) => barNote(ok ? 'вывод скопирован' : 'копирование отклонено')));
      cl.addEventListener('click', () => box.remove());
      hd.append(ttl, cp, cl);
      const bd = document.createElement('div'); bd.className = 'body';
      box.append(hd, bd);
      bar.parentNode.insertBefore(box, bar);
    }
    const ttl = box.querySelector('.ttl'), bd = box.querySelector('.body');
    ttl.textContent = 'вывод машины' + (p.title ? ': ' + p.title : '') + (p.mime === 'image/png' ? ' · PNG' : '');
    ttl.title = p.title || 'вывод !def render() / render_plot()';
    bd.textContent = '';
    if (p.mime === 'image/png') {
      const img = document.createElement('img');
      img.alt = p.title || 'график машины';
      img.src = 'data:image/png;base64,' + bodyText.replace(/\s+/g, '');
      bd.appendChild(img);
    } else {
      const pre = document.createElement('pre');
      pre.style.margin = '0';
      pre.textContent = bodyText;
      bd.appendChild(pre);
    }
  }
  // Простой DOM-мост «пока что»: найти и подсветить, заполнить по селектору,
  // подставить {{ключ}} в темплейтах данными из машины. HTML не инъектим — только textContent/value.
  let domHits = [];
  function domMark(el) {
    el.classList.add('ox-dom-hit');
    if (domHits.indexOf(el) < 0) domHits.push(el);
  }
  function domInfo(el) {
    return {
      tag: el.tagName, id: el.id || '', cls: String(el.className || '').slice(0, 120),
      text: String(el.textContent || '').trim().slice(0, 300),
      value: ('value' in el && typeof el.value === 'string') ? el.value.slice(0, 300) : undefined,
      attrs: Array.from(el.attributes || []).slice(0, 12).map((a) => a.name + '=' + a.value.slice(0, 120))
    };
  }
  function domOp(msg) {
    const p = (msg && msg.payload) || {};
    const op = String((msg && msg.op) || 'find');
    if (op === 'clear') {
      const n = domHits.length;
      domHits.forEach((e) => { try { e.classList.remove('ox-dom-hit'); } catch (_) {} });
      domHits = [];
      return {ok: true, cleared: n};
    }
    let nodes = [];
    const sel = String(p.selector || '').trim();
    if (op === 'templates' && !sel) {
      try { nodes = Array.from(document.querySelectorAll('[data-ox-tpl], .ox-tpl')).slice(0, 200); } catch (_) {}
      if (!nodes.length && document.body) {
        for (const el of document.body.querySelectorAll('*')) {
          if (nodes.length >= 200) break;
          if (!el.children.length && /\{\{\s*[\w.\-]+\s*\}\}/.test(el.textContent || '')) nodes.push(el);
        }
      }
    } else {
      if (!sel) return {ok: false, error: 'пустой селектор'};
      try { nodes = Array.from(document.querySelectorAll(sel)).slice(0, 200); }
      catch (e) { return {ok: false, error: 'плохой селектор: ' + e.message}; }
    }
    const hi = p.highlight !== false;
    const data = (p.data && typeof p.data === 'object') ? p.data : {};
    const missing = new Set(), items = [], changed = [];
    for (const el of nodes) {
      if (hi) domMark(el);
      const isVal = ('value' in el && typeof el.value === 'string');
      if (op === 'fill') {
        const v = String(p.value == null ? '' : p.value);
        if (isVal) el.value = v; else el.textContent = v;
        items.push(domInfo(el)); changed.push(1);
      } else if (op === 'templates') {
        const src = isVal ? el.value : String(el.textContent || '');
        const keys = [];
        const out = src.replace(/\{\{\s*([\w.\-]+)\s*\}\}/g, (m, k) => {
          keys.push(k);
          if (!(k in data)) { missing.add(k); return m; }
          const v = data[k];
          return v == null ? '' : (typeof v === 'object' ? JSON.stringify(v) : String(v));
        });
        if (keys.length && out !== src) {
          if (isVal) el.value = out; else el.textContent = out;
          items.push(Object.assign(domInfo(el), {keys})); changed.push(1);
        }
      } else {
        items.push(domInfo(el));
      }
    }
    return {ok: true, op, count: nodes.length, changed: changed.length, missing: Array.from(missing), items};
  }
  // Тумблер питания ВМ: ВЫКЛ по умолчанию → проснуться и загрузить гибернацию /home/tos_hibernate.json;
  // ВЫКЛ → снять гибернацию (journal/vars/пакеты + syncfs) и остановить воркер.
  async function togglePower() {
    const M = W.OxMachine, btn = document.getElementById('oxa-power');
    if (!M || !M.wake || !M.hibernate) { barNote('нужна OxMachine >= 1.3.1'); return; }
    const st0 = M.status && M.status();
    if (st0 && st0.powered && /ошибка/i.test(st0.state || '')) M.stop();  // залипший ВКЛ после сбоя старта
    if (btn) {
      btn.classList.add('busy');
      const lbl = btn.querySelector('.pwr-lbl');
      if (lbl) lbl.textContent = (M.status && M.status().powered) ? 'ВМ СОН…' : 'ВМ ЗАПУСК…';
    }
    try {
      const on = !(M.status && M.status().powered);
      vmErr = '';
      if (on) {
        const r = await M.wake();
        if (!r.ok) throw new Error(r.error);
        const res = r.result || {};
        sStatus('машина включена');
        barNote('ВМ проснулась' + (res.loaded ? ', гибернация загружена' : ', чистый старт') +
          (res.vars ? ', vars ' + res.vars : '') + (res.packages && res.packages.length ? ', пакетов ' + res.packages.length : ''));
      } else {
        const r = await M.hibernate();
        if (!r.ok) throw new Error(r.error);
        M.stop();
        const res = r.result || {};
        barNote('ВМ в гибернации: /home/tos_hibernate.json, пакетов ' + ((res.packages || []).length));
      }
    } catch (e) {
      vmErr = String(e.message || e);
      const msg = 'ВМ: ' + vmErr;
      log(msg);
      if (M.stop) M.stop();           // сбросить powered, чтобы следующий клик снова пробовал ВКЛ
      barNote(msg);
    } finally { if (btn) btn.classList.remove('busy'); paintBar(); }
  }
  // Очистка /home с двухшаговым подтверждением прямо в панели (без модального окна).
  let wipeArmed = 0, wipeTimer = 0;
  function disarmWipe() {
    wipeArmed = 0; clearTimeout(wipeTimer);
    const bar = document.getElementById('oxa-bar');
    const b = bar && bar.querySelector('button[data-act="wipe"]');
    if (b) {
      b.classList.remove('pwr-confirm'); b.textContent = '⌫';
      b.title = 'Очистить /home машины (файлы, дефы, гибернация) — требует подтверждения: нажать дважды';
    }
  }
  function wipeHome(b) {
    if (Date.now() - wipeArmed > 6000) {
      wipeArmed = Date.now();
      b.classList.add('pwr-confirm'); b.textContent = '?!';
      b.title = 'Подтверждение: нажми ещё раз в течение 6 с, чтобы очистить /home машины';
      barNote('⚠️ очистить /home машины (файлы, дефы, гибернация)? нажми ⌫ ещё раз');
      clearTimeout(wipeTimer); wipeTimer = setTimeout(disarmWipe, 6000);
      return;
    }
    disarmWipe();
    const M = W.OxMachine;
    if (!M || !M.wipe) { barNote('нужна OxMachine >= 1.3.0'); return; }
    M.wipe().then((r) => {
      M.stop();
      barNote(r.ok ? '/home очищена (' + ((r.result && r.result.removed) || 0) + ' записей), ВМ выключена' : 'очистка: ' + r.error);
      paintBar();
    }).catch((e) => barNote('очистка: ' + (e.message || e)));
  }
  function attachBar() {
    installAutoPreamble();
    blockSiteSend();
    if (!document.getElementById('oxa-bar-css')) {
      const style = document.createElement('style'); style.id = 'oxa-bar-css'; style.textContent = BAR_CSS;
      (document.head || document.documentElement).appendChild(style);
    }
    let bar = document.getElementById('oxa-bar');
    const box = document.querySelector('.input-box, .empty-input-box');
    if (!box || !box.parentNode) return;
    if (!bar) {
      bar = document.createElement('div'); bar.id = 'oxa-bar';
      bar.innerHTML = '<button type="button" id="oxa-power" class="pwr" data-act="power" role="switch" aria-checked="false" title="Виртуальная машина выключена: нажми, чтобы проснуться и загрузить гибернацию"><span class="knob"></span><span class="pwr-lbl">ВМ ВЫКЛ</span></button>' +
        '<span class="sep"></span>' +
        '<span class="st" title="Состояние машины и харнесса">состояние: ждёт</span>' +
        '<span class="sep"></span>' +
        '<button type="button" data-act="insert" title="Вставить полный отчёт машины в поле ввода (без отправки)">⤓</button>' +
        '<button type="button" data-act="insert-send" title="Вставить отчёт и отправить (если машина свободна)">↥</button>' +
        '<button type="button" data-act="restart" title="Перезапустить машину (убить воркер Pyodide; /home сохранится)">⟳</button>' +
        '<button type="button" data-act="start" title="Старт: вставить TL_PROMPT; цель = текст поля ввода или «исследуй окружение и дай отчёт»">▶</button>' +
        '<span class="sep"></span>' +
        '<button type="button" data-act="copy-all" title="Скопировать все ответы модели из chattest_chats в буфер">⎘</button>' +
        '<button type="button" data-act="copy-dom" title="Скопировать диагностику + DOM страницы в буфер">⧉</button>' +
        '<button type="button" data-act="wipe" title="Очистить /home машины (файлы, дефы, гибернация) — требует подтверждения: нажать дважды">⌫</button>';
      bar.addEventListener('click', (e) => {
        const b = e.target.closest('button[data-act]'); if (!b) return;
        e.preventDefault(); e.stopPropagation();
        switch (b.dataset.act) {
          case 'power': togglePower(); break;
          case 'wipe': wipeHome(b); break;
          case 'insert': api.sendReport(false).then(barNote); break;
          case 'insert-send': api.sendReport(true).then(barNote); break;
          case 'restart': W.OxMachine && W.OxMachine.stop(); api.unlock(); barNote('перезапуск + разблокировка'); break;
          case 'start': start().then((r) => barNote('промпт вставлен · ' + r.goal.slice(0, 30))); break;
          case 'copy-all': api.copyAllAnswers().then((ok) => barNote(ok ? 'все ответы скопированы' : 'копирование отклонено')); break;
          case 'copy-dom': api.copyDOM().then((ok) => barNote(ok ? 'DOM скопирован' : 'копирование отклонено')); break;
        }
      });
    }
    if (bar.parentNode !== box.parentNode || bar.nextElementSibling !== box) box.parentNode.insertBefore(bar, box);
    paintBar();
  }
  const mark = () => { try { document.documentElement.setAttribute('data-oxagent', '3'); } catch (_) {} };
  if (document.documentElement) mark(); else document.addEventListener('DOMContentLoaded', mark, {once: true});
  const ui = () => { try { attachBar(); } catch (e) { log('UI: ' + e); } };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ui, {once: true}); else ui();
  if (W.OxMachine && W.OxMachine.onStatus) W.OxMachine.onStatus(paintBar);
  if (W.OxMachine && W.OxMachine.onRender) W.OxMachine.onRender(drawRender);
  if (W.OxMachine && W.OxMachine.onDom) W.OxMachine.onDom(domOp);
  log('installed v3.6.7 (TVP prompt from tos2, journal between tables; auto-send=' + loop.send + ')');
  tick();
})();
