// ==UserScript==
// @name         ТамперОС
// @namespace    tamperos
// @version      0.5.11
// @description  Харнесс в браузере: своя машина (Pyodide) прямо на странице чата; находит ТВП в ответах, гоняет и петлёй отдаёт результат модели.
// @match        *://*/*
// @noframes
// @run-at       document-start
// @downloadURL  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/tamperos.user.js
// @updateURL    https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/tamperos.user.js
// @resource     worker  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/worker.js
// @resource     runner  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/runner_tamperos.py
// @resource     hxzip   https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/hxbrowser.zip
// @resource     vosworker https://cdn.jsdelivr.net/gh/vovach777/vos.js@cd76450/mach/machworker.js
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_deleteValue
// @grant        GM_registerMenuCommand
// @grant        GM_setClipboard
// @grant        GM_listValues
// @grant        GM_getResourceText
// @grant        GM_getResourceURL
// @grant        GM_info
// @grant        unsafeWindow
// ==/UserScript==
//
// Одна страница чата — один скрипт — своя машина (Pyodide в воркере) прямо в окружении этой страницы.
// GitHub нужен только для обновлений скрипта и его ресурсов (@updateURL/@resource на raw.githubusercontent.com).
// В хранилище Tampermonkey: tos.auto {<host>: true} — сайты с авто-прогоном; tos.win.<host>, tos.tl.<host>, tos.hx.<host>.
(function () {
  'use strict';
  const VERSION = typeof GM_info !== 'undefined' && GM_info.script ? GM_info.script.version : '?';
  const rid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 8);

  // Журнал диагностики: в консоль с префиксом [tamperos] и в кольцевой буфер этой вкладки.
  const LOG = [], LOG_MAX = 400, logSubs = new Set();
  // Одна и та же строка подряд (петля ждёт и повторяет статус) — не новая запись: у последней растёт счётчик «×N».
  let logLast = '', logRep = 0;
  function L(msg) {
    const ts = new Date().toISOString().slice(11, 23);
    if (msg === logLast && LOG.length) { logRep++; LOG[LOG.length - 1] = `${ts} ${msg} (×${logRep + 1})`; return; }
    logLast = msg; logRep = 0;
    const line = `${ts} ${msg}`;
    LOG.push(line); if (LOG.length > LOG_MAX) LOG.shift();
    console.log('[tamperos]', msg);
    for (const f of logSubs) try { f(line); } catch (_) {}
  }

  // Нарушения CSP на странице, как их сообщил браузер (для раздела «что разрешает сайт»). Только слушатель события.
  const CSPV = [];
  try { document.addEventListener('securitypolicyviolation', (e) => { if (CSPV.length < 30) CSPV.push({at: Date.now(), dir: e.effectiveDirective || e.violatedDirective || '?', uri: String(e.blockedURI || '').replace(/[?#].*$/, '')}); }, true); } catch (_) {}

  // ===================================================================== ПЕРЕХВАТ ПОТОКА
  // Скрипт стартует на document-start, чтобы обернуть fetch/XHR/EventSource страницы раньше, чем сайт ими
  // воспользуется. Обёртка ничего не меняет и не отправляет: запрос уходит как был, а мы читаем КЛОН ответа.
  // Какие ответы читать: шаблон из настройки tos.capture (RegExp по адресу), иначе сами: text/event-stream,
  // ndjson, или адрес похож на чат-API (/api/…chat|complet|generat|messages|stream…).
  const CAPS = [], CAPS_MAX = 12, CAP_BYTES = 4 << 20;
  let capWhat = '';
  const capRe = (() => { const v = GM_getValue('tos.capture', ''); try { return v ? new RegExp(v, 'i') : null; } catch (_) { return null; } })();
  const AUTO_URL = /\/api\/|chat|complet|generat|messages|stream|conversation/i;
  function wantCapture(url, ct) {
    if (capRe) return capRe.test(url);
    return /event-stream|ndjson|x-stream/i.test(ct || '') || (AUTO_URL.test(url || '') && !/\.(js|css|png|svg|ico|woff2?)(\?|$)/i.test(url || ''));
  }
  function newCap(kind, url, method) {
    const c = {id: CAPS.length ? CAPS[CAPS.length - 1].id + 1 : 1, kind, url: String(url), method: method || 'GET', t0: Date.now(),
      status: 0, ct: '', chunks: [], bytes: 0, done: false, error: null, cut: false};
    CAPS.push(c); if (CAPS.length > CAPS_MAX) CAPS.shift();
    return c;
  }
  function addChunk(c, text, bytes) {
    if (c.bytes > CAP_BYTES) { c.cut = true; return; }
    c.chunks.push({t: Date.now() - c.t0, text}); c.bytes += bytes != null ? bytes : text.length;
    if (capHook) try { capHook(c, false); } catch (_) {}
  }
  let capHook = null;   // мост подписывается: новый кусок / поток закончился → окно и hx, без опроса
  function finishCap(c, err) {
    c.done = true; c.error = err ? String(err) : null; c.ms = Date.now() - c.t0;
    const a = assemble(c); c.format = a.format; c.text = a.text; c.finish = a.finish || null; c.siteError = a.siteError || null; c.service = !!a.service;
    L(`поток #${c.id} ${c.kind} ${c.method} ${shortUrl(c.url)}: ${c.status} ${c.ct || '?'}, ${c.chunks.length} кусков, ${c.bytes} байт, ${c.ms} мс, формат ${c.format}, текст ${c.text.length} симв.${c.finish ? ', конец: ' + c.finish : ''}${c.error ? ', ошибка ' + c.error : ''}`);
    if (capHook) try { capHook(c, true); } catch (_) {}
  }
  const shortUrl = (u) => { try { const x = new URL(u, location.href); return x.host + x.pathname; } catch (_) { return String(u).slice(0, 80); } };
  // Текст ответа из одного JSON-события: самые частые места, где API кладут кусок ответа.
  function deltaOf(o) {
    if (!o || typeof o !== 'object') return null;
    const pick = [
      () => o.choices && o.choices[0] && o.choices[0].delta && o.choices[0].delta.content,   // OpenAI-совместимые
      () => o.choices && o.choices[0] && o.choices[0].text,
      () => o.choices && o.choices[0] && o.choices[0].message && o.choices[0].message.content,
      () => o.delta && (o.delta.text != null ? o.delta.text : o.delta.content),             // Anthropic и похожие
      // Cohere v2 (api.cohere.com/v2/chat): content-delta → delta.message.content.text; рассуждения (content.thinking) не ответ
      () => o.delta && o.delta.message && o.delta.message.content && !Array.isArray(o.delta.message.content) ? o.delta.message.content.text : null,
      () => o.message && typeof o.message.content === 'string' ? o.message.content : null,  // ollama
      () => o.response, () => o.token && (o.token.text != null ? o.token.text : o.token),
      () => o.content, () => o.text, () => o.data && deltaOf(o.data),
    ];
    for (const f of pick) { try { const v = f(); if (typeof v === 'string') return v; } catch (_) {} }
    return null;
  }
  // Почему поток закончился, если API это говорит: 'length'/'max_tokens' = ответ оборван по лимиту длины.
  function finishOf(o) {
    try {
      const c = o.choices && o.choices[0];
      return (c && c.finish_reason) || o.stop_reason || (o.delta && (o.delta.stop_reason || o.delta.finish_reason)) || o.done_reason ||
        (o.candidates && o.candidates[0] && o.candidates[0].finishReason) || (o.message && o.message.stop_reason) || null;
    } catch (_) { return null; }
  }
  // Сборка: SSE (строки data:), иначе NDJSON (по JSON на строку), иначе как есть.
  function assemble(c) {                // кэш по числу кусков: окно и hx спрашивают часто, а поток не изменился
    if (c._an === c.chunks.length && c._ac) return c._ac;
    c._an = c.chunks.length; return (c._ac = assemble0(c));
  }
  // ---- Gradio (Hugging Face Spaces): очередь gradio_api/queue/data, события {msg, event_id, output:{data}} ----
  // process_generating несёт либо весь вывод, либо разности [[действие, путь, значение], …] к прошлому выводу
  // (протоколы sse_v2.1/sse_v3, как apply_diff в клиенте Gradio). Ответ — последний полный текст, не склейка.
  const GR_MSG = /^(estimation|send_hash|send_data|process_starts|process_generating|process_completed|heartbeat|close_stream|log|progress|unexpected_error|server_stopped|queue_full)$/;
  const grIsOps = (v) => Array.isArray(v) && v.length > 0 && v.every((op) => Array.isArray(op) && typeof op[0] === 'string' && Array.isArray(op[1]));
  function grEdit(target, path, act, val) {
    if (!path.length) { if (act === 'replace') return val; if (act === 'append') return (target == null ? '' : target) + val; return target; }
    let cur = target;
    for (let i = 0; i < path.length - 1; i++) cur = cur[path[i]];
    const k = path[path.length - 1];
    if (act === 'replace') cur[k] = val;
    else if (act === 'append') cur[k] = (cur[k] == null ? '' : cur[k]) + val;
    else if (act === 'add') { if (Array.isArray(cur)) cur.splice(Number(k), 0, val); else cur[k] = val; }
    else if (act === 'delete') { if (Array.isArray(cur)) cur.splice(Number(k), 1); else delete cur[k]; }
    return target;
  }
  function grText(v) {                  // одно выходное значение → текст ответа модели
    if (typeof v === 'string') return v;
    if (Array.isArray(v)) {             // чатбот: [[человек, модель], …] или [{role, content}, …]
      for (let i = v.length - 1; i >= 0; i--) {
        const m = v[i];
        if (Array.isArray(m) && typeof m[1] === 'string') return m[1];
        if (m && m.role === 'assistant') return typeof m.content === 'string' ? m.content : Array.isArray(m.content) ? m.content.map((x) => (x && (x.text || x.content)) || '').join('') : '';
      }
      return null;
    }
    if (v && typeof v === 'object' && 'value' in v) return grText(v.value);
    return null;
  }
  // рассуждения модели <think>…</think> — не ответ: ни в документы ТВП, ни в «ответ модели»; незакрытый <think> — до конца
  const noThink = (t) => t.replace(/<think>[\s\S]*?<\/think>\s*/g, '').replace(/<think>[\s\S]*$/, '').replace(/^\s+/, '');
  function grAssemble(data) {
    const ev = new Map(); let last = null, err = null, gens = 0, done = false, svc = 0;
    for (const d of data) {
      let o; try { o = JSON.parse(d); } catch (_) { continue; }
      if (!o || typeof o.msg !== 'string') continue;
      const id = o.event_id || '_';
      if (o.msg === 'process_generating' || o.msg === 'process_completed') {
        const out = o.output || {};
        if (o.msg === 'process_completed') done = true;
        if (o.success === false || out.error) { err = String(out.error || 'success: false'); last = id; continue; }
        if (!Array.isArray(out.data)) continue;
        const cur = ev.get(id);
        if (!cur) ev.set(id, JSON.parse(JSON.stringify(out.data)));
        else ev.set(id, out.data.map((v, i) => (grIsOps(v) ? v.reduce((t, op) => grEdit(t, op[1], op[0], op[2]), cur[i])
          : Array.isArray(v) && !v.length && cur[i] !== undefined && o.msg === 'process_generating' ? cur[i] : JSON.parse(JSON.stringify(v)))));
        gens++; last = id;
      } else if (o.msg === 'unexpected_error') { err = String(o.message || 'unexpected_error'); last = id; }
      else svc++;
    }
    const outs = last != null ? ev.get(last) : null;
    let full = '';
    if (outs) for (const v of outs) { const t = grText(v); if (typeof t === 'string' && t.length > full.length) full = t; }
    const text = noThink(full);
    const m = /^\s*(Error:[^\n]*)/.exec(text);
    const siteError = err || (m && text.trim().length < 400 ? m[1].trim() : null);
    return {format: `gradio (${gens} выводов${done ? ', завершён' : ''}${svc ? ', служебных ' + svc : ''}${full.length !== text.length ? ', рассуждения убраны' : ''})`,
      text: siteError ? '' : text, siteError, service: !outs && !err};
  }
  function assemble0(c) {
    const raw = c.chunks.map((x) => x.text).join('');
    const lines = raw.split(/\r?\n/);
    const data = lines.filter((l) => l.startsWith('data:')).map((l) => l.slice(5).replace(/^ /, ''));
    if (data.some((d) => /^\{\s*"msg"\s*:/.test(d) && (() => { try { return GR_MSG.test(JSON.parse(d).msg); } catch (_) { return false; } })())) return grAssemble(data);
    let finish = null;
    const fromJson = (arr) => {
      let out = '', hits = 0, plain = 0;
      for (const d of arr) {
        if (!d || d === '[DONE]') continue;
        let o; try { o = JSON.parse(d); } catch (_) { out += d; plain++; continue; }
        const v = deltaOf(o); if (v != null) { out += v; hits++; }
        const f = finishOf(o); if (f) finish = f;
      }
      return {out, hits, plain};
    };
    if (data.length) { const r = fromJson(data); return {format: `sse (${data.length} data:, json ${r.hits}, текст ${r.plain})`, text: r.out, finish}; }
    const nd = lines.filter((l) => /^\s*\{/.test(l));
    if (nd.length && nd.length >= lines.filter((l) => l.trim()).length * 0.8) { const r = fromJson(nd); if (r.hits) return {format: `ndjson (${nd.length} строк, json ${r.hits})`, text: r.out, finish}; }
    try { const v = deltaOf(JSON.parse(raw)); if (v != null) return {format: 'json', text: v}; } catch (_) {}
    return {format: 'сырой текст', text: raw};
  }
  function installCapture() {
    const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
    const how = [];
    try {
      const orig = W.fetch;
      if (typeof orig === 'function' && !orig.__tos) {
        const wrapped = function (input, init) {
          const p = orig.apply(this, arguments);
          try {
            const url = typeof input === 'string' ? input : (input && input.url) || String(input);
            const method = (init && init.method) || (input && input.method) || 'GET';
            p.then((res) => {
              try {
                const ct = res.headers && res.headers.get('content-type') || '';
                if (!wantCapture(res.url || url, ct) || !res.body) return;
                const c = newCap('fetch', res.url || url, method); c.status = res.status; c.ct = ct;
                const rd = res.clone().body.getReader(), dec = new TextDecoder();
                const pump = () => rd.read().then(({done, value}) => {
                  if (done) { addChunk(c, dec.decode(), 0); return finishCap(c); }
                  addChunk(c, dec.decode(value, {stream: true}), value.byteLength); return pump();
                }, (e) => finishCap(c, e));
                pump();
              } catch (e) { L('перехват fetch: ' + e); }
            }, () => {});
          } catch (_) {}
          return p;
        };
        wrapped.__tos = true;
        W.fetch = wrapped;
        how.push('fetch');
      }
    } catch (e) { L('перехват fetch не встал: ' + e); }
    try {
      const X = W.XMLHttpRequest && W.XMLHttpRequest.prototype;
      if (X && !X.open.__tos) {
        const open = X.open, send = X.send;
        X.open = function (m, u) { this.__tosM = m; this.__tosU = u; return open.apply(this, arguments); };
        X.open.__tos = true;
        X.send = function () {
          try {
            const xhr = this; let c = null, seen = 0;
            const take = () => {
              if (!c) {
                const ct = xhr.getResponseHeader && xhr.getResponseHeader('content-type') || '';
                if (!wantCapture(xhr.responseURL || xhr.__tosU, ct)) return;
                c = newCap('xhr', xhr.responseURL || xhr.__tosU, xhr.__tosM); c.status = xhr.status; c.ct = ct;
              }
              if (xhr.responseType && xhr.responseType !== 'text') return;
              const t = xhr.responseText || '';
              if (t.length > seen) { addChunk(c, t.slice(seen)); seen = t.length; }
            };
            xhr.addEventListener('progress', take);
            xhr.addEventListener('loadend', () => { take(); if (c) finishCap(c, xhr.status ? null : 'сеть'); });
          } catch (_) {}
          return send.apply(this, arguments);
        };
        how.push('XHR');
      }
    } catch (e) { L('перехват XHR не встал: ' + e); }
    try {
      const ES = W.EventSource;
      if (ES && !ES.__tos) {
        const Wrapped = function (url, opts) {
          const es = new ES(url, opts);
          try {
            if (wantCapture(String(url), 'text/event-stream')) {
              const c = newCap('eventsource', String(url), 'GET'); c.ct = 'text/event-stream';
              es.addEventListener('message', (e) => addChunk(c, 'data: ' + e.data + '\n\n'));
              es.addEventListener('error', () => { if (es.readyState === 2 && !c.done) finishCap(c); });
            }
          } catch (_) {}
          return es;
        };
        Wrapped.prototype = ES.prototype; Wrapped.__tos = true;
        ['CONNECTING', 'OPEN', 'CLOSED'].forEach((k) => { Wrapped[k] = ES[k]; });
        W.EventSource = Wrapped;
        how.push('EventSource');
      }
    } catch (e) { L('перехват EventSource не встал: ' + e); }
    capWhat = how.join(', ');
    L(`перехват: ${how.join(', ') || 'ничего'}${capRe ? ', шаблон ' + capRe : ', авто'} (${typeof unsafeWindow !== 'undefined' ? 'unsafeWindow' : 'window'})`);
  }

  L(`старт v${VERSION}`);
  installCapture();
  const whenReady = (f) => (document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', f, {once: true}) : f());
  whenReady(() => bridge());

  // ===================================================================== МОСТ
  function bridge() {
    const autoSites = () => GM_getValue('tos.auto', {});
    const isAuto = () => !!autoSites()[location.host];

    GM_registerMenuCommand('ТВП: прогнать выделенное', () => {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed) return alert('Сначала выдели текст с ТВП-таблицами.');
      const div = document.createElement('div');
      div.appendChild(sel.getRangeAt(0).cloneContents());
      const doc = serialize(div);
      const anchor = sel.getRangeAt(0).endContainer;
      const el = anchor.nodeType === 1 ? anchor : anchor.parentElement;
      const box = makeBox(el.closest('pre,table,p,div') || el);
      const picked = {doc, source: 'выделение'};
      q(box, '.go').onclick = () => run(box, picked);
      run(box, picked);
    });
    GM_registerMenuCommand(`ТВП: авто-прогон на ${location.host} (${isAuto() ? 'вкл → выкл' : 'выкл → вкл'})`, () => {
      const a = autoSites();
      if (a[location.host]) delete a[location.host]; else a[location.host] = true;
      GM_setValue('tos.auto', a);
      alert(`Авто-прогон на ${location.host}: ${a[location.host] ? 'включён' : 'выключен'}. Обнови страницу.`);
    });
    GM_registerMenuCommand('ТамперОС: окно (показать / спрятать)', () => toggleWin());
    GM_registerMenuCommand('ТамперОС: диагностика (сразу в буфер)', () => Promise.resolve(showPanel('diag')).then(() => copyAuto(panel.q('.rt').textContent, (x) => { panel.q('.rst').textContent = x; }, 'диагностика с пробами')));
    GM_registerMenuCommand('ТамперОС: показать поле ввода и кнопку', () => showInputs());
    GM_registerMenuCommand('ТамперОС: скопировать сессию петли (сразу в буфер)', async () => {
      const s = sess || (await sAll()).sort((a, b) => (a.started < b.started ? 1 : -1))[0];
      if (!s) return alert('Сессий ТВП-петли на этом сайте ещё нет.');
      copyAuto(sMd(s), (x) => alert(`Сессия ${s.id} (${s.steps} шагов): ${x.replace(/нажми «скопировать»/, 'скопируй её во вкладке «сессии» кнопкой «скопировать»')}.`), 'сессия');
    });
    GM_registerMenuCommand('ТамперОС: селекторы этого сайта…', () => { wstate.tab = 'site'; wstate.hidden = true; toggleWin(); });
    GM_registerMenuCommand('ТамперОС: анализ страницы', () => showPanel('page'));
    GM_registerMenuCommand('ТамперОС: поток ответов (перехват)', () => showPanel('stream'));
    GM_registerMenuCommand('ТамперОС: шаблон адреса перехвата…', () => {
      const v = prompt('RegExp адреса, чьи ответы читать (пусто — авто: event-stream, ndjson, адрес чат-API)', GM_getValue('tos.capture', ''));
      if (v !== null) { GM_setValue('tos.capture', v.trim()); alert('Сохранено. Обнови страницу.'); }
    });
    GM_registerMenuCommand('ТамперОС: запись изменений страницы', () => { showPanel('diag', {probe: false}); startRec(); });

    // ---------- машина: Pyodide в воркере прямо на этой странице ----------
    // Одна страница чата — один скрипт — своя машина в окружении этой страницы. Никаких вкладок и каналов
    // между ними. Воркер = worker.js из @resource скрипта (blob-адрес), Pyodide он тянет с cdn.jsdelivr.net,
    // runner_tamperos.py и hxbrowser.zip тоже из @resource. /home — IndexedDB этого сайта (IDBFS), syncfs после
    // каждой операции. Таймаут слота = воркер останавливается и поднимается заново (переменные ядра теряются).
    // Машина поднимается только по первому запросу (▶, «Начать», вкладка «машина»): на обычных сайтах её нет.
    const K = {w: null, state: 'не запущена', info: {}, seq: 0, waiting: new Map(), slot: null, slotTimer: null, ready: null, err: '', boots: 0, ib: null};
    // Прерывание шага: если страница сама изолирована (crossOriginIsolated — заголовки COOP/COEP сайта), слот
    // прерывается через SharedArrayBuffer (KeyboardInterrupt, ядро живёт). Иначе таймаут = перезапуск воркера.
    // Изоляцию скрипт себе не добывает (никаких сервис-воркеров и внешних страниц): только если она уже есть.
    const isolated = () => { try { return !!(self.crossOriginIsolated || (typeof unsafeWindow !== 'undefined' && unsafeWindow.crossOriginIsolated)); } catch (_) { return false; } };
    const kMode = () => (K.ib ? 'прерывание шага' : 'таймаут = перезапуск');
    const kSay = (s, extra) => { K.state = s; Object.assign(K.info, extra || {}); L('машина: ' + s); wantRender(); };
    function res(name) { try { return GM_getResourceText(name); } catch (e) { return null; } }
    async function resBuf(name) {
      const u = GM_getResourceURL(name);
      if (!u) throw new Error('нет ресурса ' + name);
      const m = /^data:[^,]*;base64,(.*)$/.exec(u);       // data: разбираем сами: fetch(data:) может запретить CSP сайта
      if (m) { const b = atob(m[1]), a = new Uint8Array(b.length); for (let i = 0; i < b.length; i++) a[i] = b.charCodeAt(i); return a.buffer; }
      return (await fetch(u)).arrayBuffer();
    }
    // Отказ загрузки машины за доли секунды — обычно запрет страницы (CSP), а не сеть: время отказа пишем в ошибку.
    const fastNote = (ms) => ` (отказ через ${ms} мс${ms < 300 ? ': так быстро обычно отказывает CSP страницы, а не сеть' : ''})`;
    function kStart() {
      if (K.ready) return K.ready;
      K.boots++;
      const kT0 = Date.now();
      K.ready = (async () => {
        kSay('загрузка…');
        const src = res('worker'), runner = res('runner');
        if (!src || !runner) throw new Error('у скрипта нет ресурсов worker/runner (переустанови скрипт по ссылке)');
        let hxzip = null;
        try { hxzip = await resBuf('hxzip'); } catch (e) { L('hxbrowser.zip из ресурсов скрипта не прочитался: ' + e + ' — воркер попробует сам; без него не работает только вкладка hx v3'); }
        const url = URL.createObjectURL(new Blob([src], {type: 'text/javascript'}));
        let w;
        try { w = new Worker(url); }
        catch (e) {
          try { w = new (unsafeWindow.Worker)(url); }
          catch (e2) { throw new Error(`сайт не дал запустить воркер: ${e2.message || e.message} (обычно это CSP сайта: worker-src/script-src без blob:)`); }
        }
        K.w = w;
        return new Promise((resolve, reject) => {
          const t = setTimeout(() => reject(new Error('Pyodide не поднялся за 120 с (сеть до cdn.jsdelivr.net или CSP сайта: connect-src/script-src)')), 120000);
          w.onerror = (e) => { clearTimeout(t); reject(new Error('воркер упал: ' + (e.message || 'ошибка загрузки') + ' — похоже, сайт (CSP) не пускает cdn.jsdelivr.net')); };
          w.onmessage = (e) => {
            const m = e.data;
            if (m.k === 'ready') { clearTimeout(t); w.onmessage = onWorker; kSay('готова', {version: m.version}); resolve(true); return; }
            if (m.k === 'bootfail') { clearTimeout(t); reject(new Error('Pyodide не поднялся: ' + m.error + (m.csp && m.csp.length ? '' : ' — причина может быть в CSP сайта (script-src/connect-src для cdn.jsdelivr.net) или в сети; политику сайта скрипт не обходит'))); }
          };
          try { K.ib = isolated() && typeof SharedArrayBuffer === 'function' ? new Int32Array(new SharedArrayBuffer(4)) : null; } catch (_) { K.ib = null; }
          L(`машина: режим ${kMode()} (crossOriginIsolated=${isolated()})`);
          w.postMessage({k: 'init', runner, hxzip, ib: K.ib ? K.ib.buffer : undefined}, hxzip ? [hxzip] : []);
        });
      })().catch((e) => {
        if (/не поднялся: /.test(e.message) && !/отказ через/.test(e.message)) e = new Error(e.message + fastNote(Date.now() - kT0));
        K.ready = null; K.err = e.message; if (K.w) { K.w.terminate(); K.w = null; } kSay('ошибка: ' + e.message); throw e;
      });
      return K.ready;
    }
    function onWorker(e) {
      const m = e.data;
      if (m.k === 'slot') {
        K.slot = m; clearTimeout(K.slotTimer);
        K.slotTimer = setTimeout(() => {
          if (K.ib) { Atomics.store(K.ib, 0, 2); K.slotTimer = setTimeout(kRestart, 1000); }   // SIGINT; не дошло за 1 с — перезапуск
          else kRestart();
        }, m.t * 1000);
        return;
      }
      if (m.k === 'slotend') { clearTimeout(K.slotTimer); K.slot = null; return; }
      const cb = K.waiting.get(m.id);
      if (cb) { K.waiting.delete(m.id); cb(m); }
      if (!K.waiting.size && K.state === 'считает…') kSay('готова');
    }
    function kRestart() {
      const s = K.slot; K.slot = null;
      L(`таймаут слота ${s ? `[${s.table}] строка ${s.n}, >${s.t}s` : ''}: воркер остановлен, поднимаю новый`);
      if (K.w) K.w.terminate();
      K.w = null; K.ready = null;
      for (const [id, cb] of K.waiting) cb({k: 'killed', id, slot: s});
      K.waiting.clear();
      kSay('перезапуск после таймаута (переменные ядра потеряны)');
      kStart().catch(() => {});
    }
    async function kCall(msg, transfer) {
      await kStart();
      return new Promise((resolve) => {
        const id = ++K.seq; K.waiting.set(id, resolve);
        if (K.state === 'готова') kSay('считает…');
        K.w.postMessage({...msg, id}, transfer || []);
      });
    }
    // Запрос к машине этой страницы: {ok, result|error}.
    async function request(kind, doc, say, extra) {
      try {
        if (!K.w) say && say('поднимаю машину (Pyodide, первый раз ~10–30 с)…');
        if (kind === 'tvp') {
          const r = await kCall({k: 'tvp', doc});
          if (r.k === 'done') return {ok: true, result: {summary: r.summary, results: r.results, journal: r.journal}};
          if (r.k === 'killed') {
            const s = r.slot || {};
            return {ok: true, result: {summary: `⏱ [${s.table}] строка ${s.n}: timeout >${s.t}s — таймаут останавливает воркер, ` +
              `остаток прогона потерян\n📊 total: прогон прерван`, results: [], journal: '', killed: true}};
          }
          return {ok: false, error: 'машина: ' + r.error};
        }
        if (kind === 'save') {
          const clean = String(extra.path || 'tamperos-diag/note.txt').replace(/^\/+/, '');
          if (clean.split('/').includes('..')) throw new Error('плохой путь ' + extra.path);
          const data = new TextEncoder().encode(String(doc)).buffer;
          const r = await kCall({k: 'put', files: [{path: clean, data}]}, [data]);
          if (r.k !== 'done') throw new Error(r.error || 'не записалось');
          return {ok: true, result: {summary: 'сохранено: /home/' + clean, results: [], journal: ''}};
        }
        if (kind === 'hx') {
          const a = extra.hx || {};
          const r = await kCall({k: 'hx', op: a.op, sid: a.sid, goal: a.goal, reply: a.reply, text: a.text, contract: a.contract, again: a.again});
          if (r.k === 'done') return {ok: true, result: {summary: 'hx ' + a.op, hx: r.hx}};
          if (r.k === 'killed') return {ok: true, result: {summary: 'hx: шаг остановлен по таймауту', hx: {kind: 'killed'}}};
          return {ok: false, error: r.error || 'hx не ответил'};
        }
        throw new Error('неизвестный вид запроса ' + kind);
      } catch (e) { return {ok: false, error: e.message || String(e)}; }
    }
    // ---------- машина vos.js (tos3): sh из BusyBox и tcc в WebAssembly, свой воркер на странице ----------
    // Выключена по умолчанию (меню «ТамперОС: машина vos.js…»), пока её не проверили на живых сайтах. Воркер — mach 0.4.6
    // из vos.js (один файл, без eval), пакеты — с jsDelivr по закреплённым коммитам vos.js и vos-packages (Python отдельно).
    // Файлы машины (/home) живут в хранилище сайта (IndexedDB страницы, init{store}): переживают F5 и убитый воркер.
    // Две вкладки одного сайта сливают изменения; правка одного файла в обеих — конфликт: здесь остаётся своя
    // версия, чужая ложится рядом как «имя.conflict», и окно об этом говорит (V.files). Файлы vos.js —
    // с jsDelivr по закреплённому коммиту (тот же хост, что у Pyodide). Её файлы живут в памяти воркера: F5 их стирает.
    const VOS_BASE = 'https://cdn.jsdelivr.net/gh/vovach777/vos.js@cd76450/mach/';
    const VOS_PY = 'https://cdn.jsdelivr.net/gh/vovach777/vos-packages@a76e85c/python3/3.12.8-3/python3.vwpk';
    // IndexedDB и так своя у каждого сайта (воркер живёт на странице сайта); имя с хостом — чтобы было видно, чьё это.
    const VOS_STORE = 'tamperos:' + location.host;

    // ---------- что разрешает сайт: живые пробы, только по нажатию «диагностика» ----------
    // Отдельный пробный воркер из blob (машины не трогаем): WebAssembly, eval, new Function, fetch и importScripts
    // с cdn.jsdelivr.net (так грузятся vos.js и Pyodide), IndexedDB на своей пробной базе. Каждая проба со сроком,
    // зависшая не держит отчёт. Политику сайта не меняем и не обходим: пробуем то же, что делают машины, и пишем итог.
    const PYO_JS = 'https://cdn.jsdelivr.net/pyodide/v0.27.2/full/pyodide.js';   // тот же адрес, что PYODIDE_URL в worker.js
    const PR = {at: 0, ms: 0, running: false, r: {}};
    const PROBE_SRC = `// ТамперОС: пробы разрешений сайта (одноразовый воркер, машины не трогает)
const V = [];
if (typeof self.addEventListener === 'function') self.addEventListener('securitypolicyviolation', (e) => { if (V.length < 20) V.push((e.effectiveDirective || e.violatedDirective || '?') + ' запретил ' + String(e.blockedURI || '').replace(/[?#].*$/, '')); });
const err = (x) => { const t = (((x && x.name) || 'Error') + ': ' + ((x && x.message) || String(x))).replace(/\\s+/g, ' ').trim(); return t.length > 220 ? t.slice(0, 220) + '…' : t; };
const lim = (p, ms, what) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error('нет ответа за ' + ms / 1000 + ' с (' + what + ')')), ms))]);
self.onmessage = async (e) => {
  const {fetchUrl, importUrl} = e.data, out = {};
  const put = (k, v) => { out[k] = v; postMessage({k, v}); };
  try { new WebAssembly.Module(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0])); put('wasm', 'да'); } catch (x) { put('wasm', 'нет: ' + err(x)); }
  try { put('eval', (0, eval)('6*7') === 42 ? 'да' : 'нет: вернул не то'); } catch (x) { put('eval', 'нет: ' + err(x)); }
  try { put('fn', new Function('return 6*7')() === 42 ? 'да' : 'нет: вернул не то'); } catch (x) { put('fn', 'нет: ' + err(x)); }
  try {
    const t0 = Date.now(), name = 'tamperos-probe-' + Math.random().toString(36).slice(2);
    await lim(new Promise((res, rej) => {
      const q = indexedDB.open(name, 1);
      q.onupgradeneeded = () => q.result.createObjectStore('s');
      q.onerror = () => rej(q.error || new Error('open'));
      q.onblocked = () => rej(new Error('open заблокирован'));
      q.onsuccess = () => {
        const db = q.result, tx = db.transaction('s', 'readwrite');
        tx.objectStore('s').put('42', 'k');
        tx.onerror = () => rej(tx.error || new Error('put'));
        tx.oncomplete = () => {
          const g = db.transaction('s').objectStore('s').get('k');
          g.onerror = () => rej(g.error || new Error('get'));
          g.onsuccess = () => { db.close(); const d = indexedDB.deleteDatabase(name); d.onsuccess = d.onerror = d.onblocked = () => (g.result === '42' ? res() : rej(new Error('прочитано не то'))); };
        };
      };
    }), 4000, 'IndexedDB');
    put('idbw', 'да: открыть, записать, прочитать, удалить (' + (Date.now() - t0) + ' мс)');
  } catch (x) { put('idbw', 'нет: ' + err(x)); }
  { const t0 = Date.now(), ac = typeof AbortController === 'function' ? new AbortController() : null, tm = setTimeout(() => ac && ac.abort(), 5000);
    try { const r = await fetch(fetchUrl, {method: 'HEAD', cache: 'no-store', signal: ac ? ac.signal : undefined}); put('fetch', (r.ok ? 'да: ' : 'нет: ') + 'HTTP ' + r.status + ' (' + (Date.now() - t0) + ' мс)'); }
    catch (x) { put('fetch', 'нет: ' + err(x) + ' (' + (Date.now() - t0) + ' мс)'); }
    clearTimeout(tm); }
  put('v1', V.slice());
  // importScripts синхронный и может висеть: он последний, остальное уже отправлено
  { const t0 = Date.now(); try { importScripts(importUrl); put('imp', 'да (' + (Date.now() - t0) + ' мс)'); } catch (x) { put('imp', 'нет: ' + err(x) + ' (' + (Date.now() - t0) + ' мс)'); } }
  await new Promise((r) => setTimeout(r, 30));
  put('v2', V.slice());
  postMessage({k: 'end'});
};`;
    function runProbes(onUpdate) {
      if (PR.running) return PR.running;
      const t0 = Date.now(), r = PR.r = {}; PR.at = t0; PR.ms = 0;
      const up = () => { try { onUpdate && onUpdate(); } catch (_) {} };
      const v0 = CSPV.length;
      const pageSide = (async () => {
        r.coi = `crossOriginIsolated: ${isolated() ? 'да' : 'нет'}; SharedArrayBuffer: ${typeof SharedArrayBuffer === 'function' ? 'есть' : 'нет'}` +
          (isolated() ? ' — шаг Python прерывается без перезапуска' : ' — без изоляции шаг Python не прервать: по сроку машина перезапускается (файлы /home остаются)');
        try {
          const est = navigator.storage && navigator.storage.estimate ? await Promise.race([navigator.storage.estimate(), new Promise((q) => setTimeout(() => q(null), 3000))]) : undefined;
          r.est = est === undefined ? 'не проверено: navigator.storage.estimate нет' : est === null ? 'не проверено: нет ответа за 3 с' : `занято ${(est.usage / 1048576).toFixed(1)} МБ из ${(est.quota / 1048576).toFixed(0)} МБ`;
        } catch (e) { r.est = 'нет: ' + e.message; }
        const metas = [...document.querySelectorAll('meta[http-equiv]')].filter((m) => /content-security-policy/i.test(m.getAttribute('http-equiv'))).map((m) => (m.getAttribute('content') || '').trim());
        r.meta = metas.length ? metas.join(' | ') : 'нет (правила в заголовке ответа страницы скрипт не запрашивает)';
        up();
      })();
      const workerSide = new Promise((done) => {
        const url = URL.createObjectURL(new Blob([PROBE_SRC], {type: 'text/javascript'}));
        let w = null, how = '';
        try { w = new Worker(url); how = 'new Worker скрипта'; }
        catch (e) { try { w = new (unsafeWindow.Worker)(url); how = 'Worker страницы'; } catch (e2) { r.worker = 'нет: ' + (e2.message || e.message); } }
        if (!w) { URL.revokeObjectURL(url); up(); return done(); }
        let fin = false;
        const end = (why) => { if (fin) return; fin = true; clearTimeout(tm); try { w.terminate(); } catch (_) {} URL.revokeObjectURL(url);
          for (const k of ['wasm', 'eval', 'fn', 'idbw', 'fetch', 'imp']) if (!r[k]) r[k] = 'не проверено: ' + why;
          up(); done(); };
        const tm = setTimeout(() => end(r.worker ? 'проба не ответила за 15 с' : 'воркер не ответил за 15 с'), 15000);
        w.onerror = (e) => { if (!r.worker) r.worker = 'нет: ' + (e.message || 'воркер не запустился (обычно CSP: worker-src/script-src без blob:)'); end('воркер не запустился'); };
        w.onmessage = (e) => {
          const m = e.data || {};
          if (!r.worker) r.worker = 'да (' + how + ')';
          if (m.k === 'end') return end('');
          if (m.k === 'v1' || m.k === 'v2') r.wv = m.v; else r[m.k] = m.v;
          up();
        };
        w.postMessage({fetchUrl: VOS_BASE + 'packages/base.vwpk', importUrl: PYO_JS});
      });
      PR.running = Promise.all([pageSide, workerSide]).then(() => {
        PR.ms = Date.now() - t0; r.pv = CSPV.slice(v0).map((x) => `${x.dir} запретил ${x.uri}`); PR.running = false; up();
      });
      up();
      return PR.running;
    }
    const hostOf = (u) => { try { return new URL(u).host; } catch (_) { return u; } };
    function permsText() {
      if (!PR.at) return ['— что разрешает сайт — (пробы запускает кнопка «диагностика»)'];
      const r = PR.r, q = (v) => v || (PR.running ? 'проверяю…' : 'не проверено');
      const vs = [...new Set([...(r.wv || []), ...(r.pv || [])])];
      const old = CSPV.filter((x) => x.at < PR.at).map((x) => `${x.dir} запретил ${x.uri}`);
      return [`— что разрешает сайт (живые пробы ${new Date(PR.at).toISOString().slice(11, 19)}${PR.running ? ', идут…' : `, ${PR.ms} мс`}) —`,
        `воркер из blob: ${q(r.worker)}`,
        `WebAssembly в воркере: ${q(r.wasm)}${/^нет/.test(r.wasm || '') ? ' — без этого не работает ни одна машина (нужен \'wasm-unsafe-eval\' в script-src)' : ''}`,
        `eval в воркере: ${q(r.eval)}`,
        `new Function в воркере: ${q(r.fn)}`,
        `fetch с ${hostOf(VOS_BASE)} (так грузится vos.js, connect-src): ${q(r.fetch)}`,
        `importScripts с ${hostOf(PYO_JS)} (так грузится Pyodide, script-src): ${q(r.imp)}`,
        `IndexedDB в воркере (файлы машин): ${q(r.idbw)}`,
        `хранилище сайта: ${q(r.est)}`,
        q(r.coi),
        `CSP в meta страницы: ${q(r.meta)}`,
        `нарушения CSP во время проб: ${vs.length ? vs.join('; ') : PR.running ? 'пока нет' : 'не было'}`,
        ...(old.length ? [`нарушения CSP раньше на этой странице: ${[...new Set(old)].slice(-8).join('; ')}`] : [])];
    }
    const VOS_TIMEOUT = 60;
    const V = {w: null, ready: null, seq: 0, waiting: new Map(), state: 'не запущена', err: '', boots: 0, on: !!GM_getValue('tos.vos', false),
      files: {err: '', conflicts: [], merged: 0, loaded: null}};
    GM_registerMenuCommand(`ТамперОС: машина vos.js (sh, tcc) — ${V.on ? 'вкл → выкл' : 'выкл → вкл'}`, () => {
      V.on = !V.on; GM_setValue('tos.vos', V.on);
      if (!V.on) vStop('выключена');
      alert(`Машина vos.js ${V.on ? 'включена: команды sh и tcc на этой странице' : 'выключена'}. Меню обновится после F5.`);
    });
    function vStop(why) {
      if (V.w) V.w.terminate();
      V.w = null; V.ready = null;
      for (const [id, cb] of V.waiting) cb({k: 'fail', id, error: why});
      V.waiting.clear(); V.state = why; V.slot = null;
      for (const t of VS.timers.values()) clearTimeout(t);
      VS.timers.clear(); wantRender();
    }
    // Ядро vos.js глотает сетевую ошибку загрузки пакета и пишет «не найден base.vwpk»: файл на месте, не прошёл запрос.
    function vosBootText(msg, ms) {
      const m = /не найден base\.vwpk по адресу (\S+)/.exec(msg);
      if (!m) return msg + fastNote(ms);
      let host = m[1]; try { host = new URL(m[1]).host; } catch (_) {}
      return `не загрузился base.vwpk с хоста ${host} (${m[1]}): запрос не прошёл${fastNote(ms)}; причина может быть в CSP сайта или в сети, политику сайта скрипт не обходит`;
    }
    function vStart() {
      if (V.ready) return V.ready;
      V.boots++;
      const vT0 = Date.now();
      V.ready = new Promise((resolve, reject) => {
        const src = res('vosworker');
        if (!src) throw new Error('у скрипта нет ресурса vosworker (переустанови скрипт по ссылке)');
        const url = URL.createObjectURL(new Blob([src], {type: 'text/javascript'}));
        let w;
        try { w = new Worker(url); } catch (e) {
          try { w = new (unsafeWindow.Worker)(url); } catch (e2) { throw new Error(`сайт не дал запустить воркер vos.js: ${e2.message || e.message}`); }
        }
        V.w = w; V.state = 'загрузка…'; wantRender();
        const t = setTimeout(() => reject(new Error('vos.js не поднялась за 120 с (сеть до cdn.jsdelivr.net или CSP сайта)')), 120000);
        w.onerror = (e) => { clearTimeout(t); reject(new Error('воркер vos.js упал: ' + (e.message || 'ошибка загрузки'))); };
        w.onmessage = (e) => {
          const m = e.data;
          if (m.k === 'ready') {
            clearTimeout(t); V.state = 'готова'; V.files.loaded = !!m.storeLoaded;
            L(`vos.js: готова, команд BusyBox ${m.applets}; файлы ${m.storeLoaded ? 'подняты из хранилища сайта' : 'пока пустые (хранилище сайта ещё не заведено)'}`);
            wantRender(); resolve(true); return;
          }
          if (m.k === 'bootfail') { clearTimeout(t); reject(new Error('vos.js не поднялась: ' + vosBootText(String(m.error), Date.now() - vT0))); return; }
          if (m.k === 'slot') { vSlot(m); return; }
          if (m.k === 'slotend') { vSlotEnd(m); return; }
          // воркер SubQ (machworker.js) шлёт вывод по ходу {k:'out', id, fd, text} с тем же id, что у запроса: это не ответ
          if (m.k === 'out') return;
          const cb = V.waiting.get(m.id); if (cb) { V.waiting.delete(m.id); cb(m); }
        };
        w.postMessage({k: 'init', base: VOS_BASE, python3: VOS_PY, store: VOS_STORE, runner: res('runner') || ''});
      }).catch((e) => { V.err = e.message; vStop('ошибка: ' + e.message); throw e; });
      return V.ready;
    }
    // Таймаут: для ячейки сначала 0x03 (прерывание, переменные живут); не ответила за 3 с — значит, висит внутри C
    // (например sum(range(10**12))) и держит весь воркер: тогда воркер останавливается, файлы и переменные vos.js пропадают.
    // Срок слота ТВП в машине vos.js считает страница (в её Python нет setitimer): по сроку — intr со своим номером
    // слота (KeyboardInterrupt, ядро и журнал живут); слот не кончился ещё за 2 с (висит внутри C) — воркер останавливается.
    const VS = {timers: new Map()};
    function vSlot(m) {
      V.slot = m;
      const t1 = setTimeout(() => {
        if (V.w) V.w.postMessage({k: 'intr', slot: m.seq});
        VS.timers.set(m.seq, setTimeout(() => {
          const cb = V.waiting.get(m.id);
          L(`vos.js: слот [${m.table}] строка ${m.n} не прервался за ${m.t} с + 2 с — машина остановлена`);
          if (cb) { V.waiting.delete(m.id); cb({k: 'killed', slot: m}); }
          vStop('остановлена: слот висел внутри C');
        }, 2000));
      }, m.t * 1000);
      VS.timers.set(m.seq, t1);
    }
    function vSlotEnd(m) { clearTimeout(VS.timers.get(m.seq)); VS.timers.delete(m.seq); V.slot = null; }
    // Что с файлами vos.js после каждого ответа воркера: не сохранилось (storeError) — файл пропадёт после F5;
    // conflicts/conflictCopies — тот же файл правила и другая вкладка этого сайта; merged — подтянуты её изменения.
    const vShort = (p) => String(p).replace(/^\/home\//, '');
    function vFiles(m) {
      if (!m || m.k !== 'done') return;
      const F = V.files;
      if (m.storeError) {
        if (F.err !== m.storeError) L(`vos.js: ⚠ файлы не сохранены в хранилище сайта (${m.storeError}): последнее изменение пропадёт после F5`);
        F.err = m.storeError;
      } else if (m.saved && F.err) { L('vos.js: файлы снова сохраняются в хранилище сайта'); F.err = ''; }
      const copies = m.conflictCopies || [], paths = new Set(copies.map((c) => c.path));
      for (const c of copies) {
        F.conflicts.push({file: vShort(c.path), copy: vShort(c.copy), at: Date.now()});
        L(`vos.js: ⚠ конфликт: «${vShort(c.path)}» изменён и здесь, и в другой вкладке этого сайта; здесь осталась версия этой вкладки, версия другой — рядом в «${vShort(c.copy)}»`);
      }
      for (const p of m.conflicts || []) if (!paths.has(p)) {
        F.conflicts.push({file: vShort(p), copy: '', at: Date.now()});
        L(`vos.js: ⚠ конфликт: «${vShort(p)}» изменён здесь, а в другой вкладке этого сайта удалён или заменён папкой; здесь оставлен свой`);
      }
      // mach 0.4.9: конфликт, решённый в другой вкладке. Там оставили свою версию, а версию этой вкладки
      // положили рядом в X.conflict(-N); сюда это пришло слиянием: имя есть только в conflictFiles.
      const known = new Set([...copies.map((c) => vShort(c.copy)), ...copies.map((c) => vShort(c.path)), ...(m.conflicts || []).map(vShort)]);
      const pulled = (m.conflictFiles || []).map(vShort).filter((f) => !known.has(f) && /\.conflict(-\d+)?$/.test(f));
      for (const cp of pulled) {
        const file = cp.replace(/\.conflict(-\d+)?$/, '');
        F.conflicts.push({file, copy: cp, theirs: true, at: Date.now()});
        L(`vos.js: ⚠ конфликт: «${file}» изменён и здесь, и в другой вкладке этого сайта; в «${file}» теперь версия другой вкладки, версия этой вкладки — рядом в «${cp}»`);
      }
      if (m.merged && !copies.length && !(m.conflicts || []).length && !pulled.length) { F.merged++; L('vos.js: подтянуты изменения файлов из другой вкладки этого сайта'); }
      wantRender();
    }
    function vFilesText() {
      const F = V.files, out = [];
      if (F.err) out.push(`⚠ файлы vos.js не сохранены в хранилище сайта: ${F.err}. Последнее изменение пропадёт после F5 или закрытия вкладки.`);
      for (const c of F.conflicts.slice(-5)) out.push(c.theirs
        ? `⚠ конфликт с другой вкладкой: «${c.file}» изменён в обеих. В «${c.file}» теперь версия другой вкладки, версия этой вкладки — «${c.copy}».`
        : c.copy
        ? `⚠ конфликт с другой вкладкой: «${c.file}» изменён в обеих. Здесь осталась версия этой вкладки, версия другой — «${c.copy}».`
        : `⚠ конфликт с другой вкладкой: «${c.file}» изменён здесь, а там удалён. Здесь оставлен свой.`);
      return out.join('\n');
    }
    // поля о файлах из ответа воркера — вызывающему MACH (их видно и в окне, см. vFiles)
    const vFileFields = (r) => ({saved: r.saved, storeError: r.storeError, conflicts: r.conflicts, conflictCopies: r.conflictCopies,
      conflictFiles: r.conflictFiles, merged: r.merged});
    async function vCall(msg, transfer, sec) {
      if (!V.on) return {k: 'fail', error: 'машина vos.js выключена (меню «ТамперОС: машина vos.js…»)'};
      try { await vStart(); } catch (e) { return {k: 'fail', error: e.message}; }
      const limit = sec || VOS_TIMEOUT;
      return new Promise((resolve) => {
        const id = ++V.seq;
        const kill = (what) => { V.waiting.delete(id); resolve({k: 'fail', killed: true, error: `${what}: машина vos.js остановлена, переменные Python пропали; файлы — как после последней законченной команды`}); vStop('остановлена по таймауту'); };
        let timer = setTimeout(() => {
          if (msg.k !== 'cell') return kill(`команда дольше ${limit} с`);
          V.w.postMessage({k: 'intr'});
          timer = setTimeout(() => kill(`ячейка дольше ${limit} с и не прервалась (долгая операция внутри C)`), 3000);
        }, limit * 1000);
        V.waiting.set(id, (m) => { clearTimeout(timer); vFiles(m); resolve(m); });
        V.w.postMessage(Object.assign({}, msg, {id}), transfer || []);
      });
    }

    // Интерфейс машины (tos3): петля говорит с машиной только через MACH, чтобы бэкенд можно было сменить
    // (сейчас Pyodide в воркере, дальше — vos.js: sh из BusyBox, tcc и CPython над одними файлами).
    //   runDoc(doc, say) → {ok, result:{summary, results, journal}}   прогнать документ ТВП
    //   cell(code)       → {ok, out, value} | {ok:false, error}        ячейка Python, неймспейс живёт между ячейками
    //   cmd(line)        → {ok, out, err, code} | {ok:false, error}    команда shell (в Pyodide её нет)
    //   write(path, text) / read(path) / ls()                           файлы /home
    //   stop()                                                          остановить машину (файлы /home остаются)
    const MACH = {
      name: 'pyodide',
      status: () => ({backend: V.on ? 'pyodide + vos.js' : 'pyodide', state: K.state, mode: K.w ? kMode() : '', boots: K.boots, vos: V.on ? V.state : 'выключена',
        vosFiles: {store: VOS_STORE, unsaved: V.files.err, conflicts: V.files.conflicts.slice(), merged: V.files.merged}}),
      runDoc: (doc, say) => request('tvp', doc, say),
      async cell(code) {
        try { const r = await kCall({k: 'py', code: String(code)}); return r.k === 'done' ? {ok: true, out: r.out, value: r.value} : {ok: false, error: r.error || r.k}; }
        catch (e) { return {ok: false, error: e.message || String(e)}; }
      },
      // Команды — в машине vos.js (её файлы отдельно от /home Pyodide, пока у них нет общей файловой системы).
      async cmd(line) {
        const r = await vCall({k: 'cmd', line: String(line)});
        return r.k === 'done' ? Object.assign({ok: true, out: r.out, err: r.err, code: r.code, ms: r.ms, cut: r.cut}, vFileFields(r)) : {ok: false, error: r.error};
      },
      // Ячейки Python в vos.js (CPython 3.12.8 от clang): переменные живут между ячейками, stdout/stderr отдельно,
      // sh() внутри ячейки видит те же файлы, что cmd(). done: ok | error | interrupted. Ячейки Pyodide (cell) — как были.
      vos: {
        async cell(code, opt) {
          const r = await vCall({k: 'cell', code: String(code)}, null, opt && opt.timeout);
          return r.k === 'done' ? Object.assign({ok: r.done === 'ok', done: r.done, value: r.value, out: r.out, err: r.err, ms: r.ms, cut: r.cut}, vFileFields(r)) : {ok: false, done: 'error', error: r.error, killed: !!r.killed};
        },
        cmd: (line) => MACH.cmd(line),
        // Документ ТВП в python3 машины vos.js (тот же раннер, журнал живёт в ядре). Пока не по умолчанию: петля
        // гоняет документы в Pyodide.
        async runDoc(doc) {
          const r = await vCall({k: 'tvp', doc: String(doc)}, null, 600);
          if (r.k === 'done') return Object.assign({ok: true, result: {summary: r.summary, results: r.results, journal: r.journal}}, vFileFields(r));
          if (r.k === 'killed') {
            const s = r.slot || {};
            return {ok: true, result: {summary: `⏱ [${s.table}] строка ${s.n}: timeout >${s.t}s — слот не прервался, машина vos.js остановлена, ` +
              `переменные Python пропали, файлы — как после последней законченной команды\n📊 total: прогон прерван`, results: [], journal: '', killed: true}};
          }
          return {ok: false, error: 'машина vos.js: ' + r.error};
        },
      },
      async write(path, text) { const r = await request('save', text, null, {path}); return r.ok ? {ok: true, path: '/home/' + String(path).replace(/^\/+/, '')} : r; },
      async read(path) {
        const clean = String(path).replace(/^\/+/, '');
        if (clean.split('/').includes('..')) return {ok: false, error: 'плохой путь ' + path};
        const r = await MACH.cell(`open('/home/' + ${JSON.stringify(clean)}, encoding='utf-8').read()`);
        return r.ok ? {ok: true, text: r.value} : r;
      },
      async ls() { try { const r = await kCall({k: 'ls'}); return r.k === 'done' ? {ok: true, files: r.files} : {ok: false, error: r.error}; } catch (e) { return {ok: false, error: e.message}; } },
      stop() { if (K.w) K.w.terminate(); K.w = null; K.ready = null; for (const [id, cb] of K.waiting) cb({k: 'killed', id}); K.waiting.clear(); kSay('остановлена'); },
    };

    // ---------- поиск ТВП на странице ----------
    const RAW_SLOT = /^\s*\|.*`!.+`.*\|\s*$/m;
    const isOurs = (el) => !!(el.closest && el.closest('.tos-box'));
    const codeOf = (pre) => pre.querySelector('code') || pre;

    // Черновики из рассуждений модели (блок «thinking»/«reasoning» у сайта, как .thinking-container у MiniCPM5 на Gradio):
    // не документы, их не ищем и не гоняем. Настоящий документ — в самом ответе.
    const THINK_SEL = '.thinking-container, .thinking-block, [class*="thinking" i], [class*="reasoning" i], [data-testid*="thinking" i], [data-testid*="reasoning" i], [data-component*="reasoning" i], [data-component*="thinking" i], details.think, .think';
    const inThink = (el) => !!(el.closest && el.closest(THINK_SEL));
    // Документы из сообщений человека не документы модели (на Cohere он вставил стартовый промпт руками, и пример
    // из промпта приняли за документ): их не ищем и не гоняем.
    function closestSel(el, s) {
      if (!s || !el.closest) return null;
      try { return el.closest(s); } catch (_) { for (const p of s.split(',')) { try { const r = el.closest(p.trim()); if (r) return r; } catch (_) {} } return null; }
    }
    const inUser = (el) => !!closestSel(el, sel('user'));
    // Cohere: строку модели видно по блоку Reasoning или по кнопке «заново» (она только у последнего ответа); строки
    // человека бывают и в виде строк модели, но без этих признаков. Где признаков нет — чья строка, неясно: документ
    // оттуда сам не берём (новый ответ всё равно приходит потоком).
    const UNSURE_SEL = '[data-component="MessageRow"]:not(:has([data-component="Reasoning"])):not(:has(.icon-redo))';
    const inUnsure = (el) => !!closestSel(el, UNSURE_SEL);
    const skipWhy = (el) => inThink(el) ? 'черновик в рассуждениях' : inUser(el) ? 'сообщение человека' : inUnsure(el) ? 'строка без признаков модели' : '';
    // блоки со слотами, которые поиск документов пропустил, с причиной — для отчёта
    function skippedMarkers() {
      const out = [];
      for (const t of document.querySelectorAll('table')) if (!isOurs(t) && [...t.querySelectorAll('code')].some((c) => c.textContent.trim().startsWith('!')) && skipWhy(t)) out.push(skipWhy(t));
      for (const p of document.querySelectorAll('pre')) if (!isOurs(p) && !p.closest('table') && RAW_SLOT.test(codeOf(p).textContent) && skipWhy(p)) out.push(skipWhy(p));
      return out;
    }
    function markers() {
      const out = [];
      for (const t of document.querySelectorAll('table')) {
        if (isOurs(t) || skipWhy(t)) continue;
        if ([...t.querySelectorAll('code')].some((c) => c.textContent.trim().startsWith('!'))) out.push({el: t, raw: false});
      }
      for (const p of document.querySelectorAll('pre')) {
        if (isOurs(p) || p.closest('table') || skipWhy(p)) continue;
        if (RAW_SLOT.test(codeOf(p).textContent)) out.push({el: p, raw: true});
      }
      out.sort((a, b) => (a.el.compareDocumentPosition(b.el) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
      return out;
    }

    function depth(n) { let d = 0; while (n) { d++; n = n.parentNode; } return d; }
    function lca(a, b) {                       // ближайший общий предок; если один содержит другого — он сам
      for (let n = a; n; n = n.parentElement) if (n.contains(b)) return n;
      return document.body;
    }
    function textBetween(a, b) { const r = document.createRange(); r.setStartAfter(a); r.setEndBefore(b); return r.toString(); }

    // Кластеры: <pre> с ТВП — документ сам по себе. Отрендеренные таблицы подряд — один документ,
    // пока их общий предок не становится «мельче» (значит, это уже другое сообщение) и пока между
    // ними нет нового !init.
    function clusters() {
      const ms = markers(), out = [];
      let cur = [];
      const flush = () => { if (cur.length) out.push(cur); cur = []; };
      const tables = ms.filter((m) => !m.raw).map((m) => m.el);
      const pairDepth = [];
      for (let i = 0; i + 1 < tables.length; i++) pairDepth.push(depth(lca(tables[i], tables[i + 1])));
      const dmax = Math.max(0, ...pairDepth);
      let ti = 0;
      for (const m of ms) {
        if (m.raw) { flush(); out.push([m.el]); continue; }
        if (cur.length) {
          const prev = cur[cur.length - 1];
          if (pairDepth[ti - 1] < dmax || /(^|\n)\s*!init:/.test(textBetween(prev, m.el))) flush();
        }
        cur.push(m.el); ti++;
      }
      flush();
      return out;
    }

    function rootOf(cluster, all) {
      if (cluster.length === 1 && cluster[0].tagName === 'PRE') return cluster[0];
      let n = cluster.reduce((a, b) => lca(a, b));
      const others = all.filter((c) => c !== cluster).flat();
      for (let up = 0; up < 8; up++) {
        const t = n.textContent;
        if (/!table:|!init:|!def\s/.test(t) && !(n.tagName === 'TABLE')) break;
        const p = n.parentElement;
        if (!p || p === document.body || others.some((o) => p.contains(o))) break;
        n = p;
      }
      return n;
    }

    // ---------- DOM → текст ТВП ----------
    const SKIP = /^(SCRIPT|STYLE|BUTTON|SVG|NOSCRIPT|TEXTAREA|INPUT|SELECT)$/;
    const BLOCK = /^(P|DIV|LI|UL|OL|H[1-6]|BLOCKQUOTE|SECTION|ARTICLE|HEADER|FOOTER|DL|DT|DD|FIGURE)$/;
    function cellText(td) {
      const c = [...td.querySelectorAll('code')].find((x) => x.textContent.trim().startsWith('!'));
      // | внутри отрендеренной ячейки — обратно в \| (так его пишут в markdown, так его читает раннер)
      return (c ? '`' + c.textContent.trim() + '`' : td.textContent.replace(/\s+/g, ' ').trim()).replace(/\\?\|/g, '\\|');
    }
    function serialize(root) {
      if (root.tagName === 'PRE') return codeOf(root).textContent;   // блок кода: исходный markdown как есть
      const lines = []; let cur = '';
      const flush = () => { if (cur !== '') lines.push(...cur.split('\n')); cur = ''; };
      (function walk(node) {
        for (const ch of node.childNodes) {
          if (ch.nodeType === 3) { cur += ch.textContent; continue; }
          if (ch.nodeType !== 1 || SKIP.test(ch.tagName) || isOurs(ch)) continue;
          const tag = ch.tagName;
          if (tag === 'PRE') { flush(); lines.push(...codeOf(ch).textContent.replace(/\n$/, '').split('\n')); continue; }
          if (tag === 'TABLE') {
            flush();
            [...ch.rows].forEach((tr, i) => {
              lines.push('| ' + [...tr.cells].map(cellText).join(' | ') + ' |');
              if (i === 0) lines.push('|' + [...tr.cells].map(() => '---').join('|') + '|');
            });
            continue;
          }
          if (tag === 'CODE') { cur += '`' + ch.textContent + '`'; continue; }
          if (tag === 'BR') { cur += '\n'; continue; }
          const block = BLOCK.test(tag);
          if (block) flush();
          walk(ch);
          if (block) flush();
        }
      })(root);
      flush();
      return lines.join('\n').replace(/\n{3,}/g, '\n\n');
    }

    // ---------- документ из перехваченного потока ----------
    // Если сайт теряет куски при показе, а в потоке ответа они есть, берём документ из потока.
    const words = (x) => x.match(/[\p{L}\p{N}_]{2,}/gu) || [];
    function alike(src, seen) {               // доля слов с экрана, которые есть в потоке (как alike в hx)
      const w = words(seen).slice(0, 600); if (!w.length) return 0;
      const bag = new Set(words(src)); return w.filter((x) => bag.has(x)).length / w.length;
    }
    function fences(md) {
      const out = []; const re = /```[^\n]*\n([\s\S]*?)(?:```|$)/g; let m;
      while ((m = re.exec(md))) out.push(m[1].replace(/\n$/, ''));
      return out;
    }
    // Какой поток принадлежит ответу (решение Владимира: если поток пойман, документ ВСЕГДА из потока).
    // 1) По времени: ответ на экране появился или последний раз менялся, пока шёл поток, или в течение
    //    LINK_MS после его конца. Ответы, загруженные из истории (до любого потока), так не совпадут — им DOM.
    // 2) Если по времени подходит несколько потоков (кнопка «Продолжить» = второй поток к тому же ответу),
    //    их тексты склеиваются по порядку.
    // 3) Внутри потока для <pre> берётся тот блок кода ```…``` со слотами, чьи слова лучше всего совпадают с экраном;
    //    для отрендеренных таблиц — весь текст потока (это исходный markdown).
    // Процент совпадения только для диагностики: низкий значит, что сайт теряет текст при показе.
    const LINK_MS = 8000;
    function fromStream(root, seen) {
      const st = state.get(root) || {};
      const times = [st.firstSeen, st.changedAt].filter((x) => x);
      const inWin = (c) => { const end = c.done ? c.t0 + c.ms : Date.now(); return times.some((t) => t >= c.t0 && t <= end + LINK_MS); };
      const textOf = (c) => (c.done ? c.text : assemble(c).text);   // поток ещё идёт — собираем то, что есть
      const caps = CAPS.filter((c) => inWin(c) && textOf(c)).sort((a, b) => a.t0 - b.t0);
      if (!caps.length) return null;
      const text = caps.map(textOf).join('');
      let doc = text;
      if (root.tagName === 'PRE') {
        const cands = fences(text).filter((f) => RAW_SLOT.test(f));
        if (!cands.length) return null;
        doc = cands.map((f) => [f, alike(f, seen)]).sort((x, y) => y[1] - x[1])[0][0];
      }
      const screenInStream = alike(doc, seen);
      const lenRatio = doc.length ? seen.trim().length / doc.trim().length : 1;   // сколько текста потока дошло до экрана
      const warn = lenRatio < 0.95 ? ` ⚠ на экране только ${Math.round(lenRatio * 100)}% текста потока: сайт теряет текст при показе` : '';
      return {doc, caps, score: screenInStream,
        source: `перехват ${caps.map((c) => '#' + c.id).join('+')} ${shortUrl(caps[0].url)}${caps.some((c) => !c.done) ? ' (поток ещё идёт)' : ''}, ` +
          `слов экрана в потоке ${Math.round(screenInStream * 100)}%, длина экрана ${Math.round(lenRatio * 100)}% от потока${warn}`};
    }
    function pick(root, seen) {
      const s = fromStream(root, seen);
      if (s) return {doc: s.doc, source: s.source};
      return {doc: seen, source: CAPS.length ? 'DOM (для этого ответа поток не пойман: он появился вне времени перехваченных потоков)' : 'DOM (потоков не перехвачено)'};
    }

    // ---------- коробка с результатом ----------
    function makeBox(after, append) {
      const box = document.createElement('div');
      box.className = 'tos-box';
      box.style.cssText = 'all:initial;display:block;margin:6px 0;';
      const sh = box.attachShadow({mode: 'open'});
      sh.innerHTML = `<style>
        :host{all:initial}
        .w{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;border:1px solid #6a6;border-radius:6px;padding:6px 8px;background:#f4fbf4;color:#122}
        @media (prefers-color-scheme: dark){.w{background:#102010;color:#cfc;border-color:#3a3}}
        button{font:inherit;cursor:pointer;margin-right:6px}
        pre{white-space:pre-wrap;margin:4px 0}
        .st{opacity:.7}
        details summary{cursor:pointer;opacity:.8}
      </style><div class="w"><b>ТамперОС</b> <button class="go">▶ прогнать ТВП</button><button class="cs" hidden>копировать сводку</button><button class="ca" hidden>копировать всё</button><span class="st"></span>
        <pre class="sum"></pre><details hidden><summary>слоты</summary><pre class="det"></pre></details>
        <details class="sentd" hidden><summary>что мост отправил на машину</summary><pre class="sent"></pre></details></div>`;
      if (append) after.appendChild(box); else after.insertAdjacentElement('afterend', box);
      return box;
    }
    const q = (box, s) => box.shadowRoot.querySelector(s);

    async function run(box, picked) {
      const {doc, source} = typeof picked === 'string' ? {doc: picked, source: 'DOM'} : picked;
      L(`прогон ТВП: источник ${source}`);
      const say = (s) => { q(box, '.st').textContent = s; };
      q(box, '.go').disabled = true;
      say('отправляю…');
      q(box, '.sent').textContent = `[источник: ${source}]\n` + doc; q(box, '.sentd').hidden = false;
      const r = await request('tvp', doc, say);
      q(box, '.go').disabled = false;
      const btnCopy = (cls, text) => { const b = q(box, cls); b.hidden = false; b.onclick = () => {
        const t = typeof text === 'function' ? text() : text;
        // при отказе буфера текст показывается и выделяется здесь же, для долгого нажатия
        copyNow(t, say, q(box, '.sum'));
      }; };
      // Прогон не удался (машина не поднялась и т.п.): «копировать всё» тоже есть — ошибка, источник и документ,
      // чтобы переслать вручную (его просьба с Cohere, 2027-01-02).
      if (!r.ok) {
        say(''); q(box, '.sum').textContent = '💥 ' + r.error;
        q(box, '.cs').hidden = true;
        btnCopy('.ca', () => ['💥 прогон не удался: ' + r.error, `источник: ${source}`, '', '— что мост отправил —', `[источник: ${source}]\n` + doc].join('\n'));
        return;
      }
      say(`готово, ${new Date().toLocaleTimeString()}`);
      q(box, '.sum').textContent = r.result.summary + `\nисточник: ${source}`;
      const rows = r.result.results || [];
      // «копировать сводку» — коротко, для пересылки модели: строки 📊 и провалы. «копировать всё» — для диагностики.
      const short = shortReport(r.result);
      const full = () => fullReport(r.result, source, doc);
      btnCopy('.cs', short); btnCopy('.ca', full);
      const det = q(box, 'details');
      det.hidden = !rows.length;
      q(box, '.det').textContent = slotsText(r.result);
    }
    // Тексты отчёта прогона. «копировать всё» = fullReport: его же ТВП-петля отправляет модели.
    function slotsText(res) {
      return (res.results || []).map(([t, n, slot, shown, ok, why]) =>
        `${ok ? '✓' : '✗'} [${t}] ${n}: ${slot}  →  ${shown}${why && why !== shown ? '  (' + why + ')' : ''}`).join('\n') +
        (res.journal ? `\njournal = ${res.journal}` : '');
    }
    function shortReport(res) {
      const fails = (res.results || []).filter((x) => !x[4]).map(([t, n, slot, shown]) => `[${t}] строка ${n}: \`${slot}\` → ${shown}`);
      return res.summary + (fails.length ? '\n' + fails.join('\n') : '');
    }
    function fullReport(res, source, doc) {
      return [res.summary + `\nисточник: ${source}`, '', '— слоты —', slotsText(res), '', '— что мост отправил —', `[источник: ${source}]\n` + doc].join('\n');
    }

    // ---------- диагностика и анализ страницы ----------
    function diagText() {
      const now = Date.now();
      const keys = typeof GM_listValues === 'function' ? GM_listValues() : null;
      return [
        `ТамперОС диагностика · ${new Date().toISOString()} · ${location.href}`,
        `скрипт: ${typeof GM_info !== 'undefined' ? GM_info.script.version + ' · ' + GM_info.scriptHandler + ' ' + GM_info.version : '?'}`,
        `vos.js (sh, tcc): ${V.on ? V.state + (V.boots ? ' · запусков ' + V.boots : '') + (V.err ? ' · последняя ошибка: ' + V.err : '') + ` · хранилище ${VOS_STORE}` + (V.files.err ? ' · НЕ СОХРАНЕНО: ' + V.files.err : '') + (V.files.conflicts.length ? ' · конфликтов ' + V.files.conflicts.length : '') + (V.files.merged ? ' · слияний ' + V.files.merged : '') : 'выключена'}`,
        `машина Pyodide на этой странице: ${K.state} · режим ${K.w ? kMode() : (isolated() ? 'будет прерывание шага' : 'будет таймаут = перезапуск')}${K.info.version ? ' · Pyodide ' + K.info.version : ''}${K.boots ? ' · запусков ' + K.boots : ''}${K.err ? ' · последняя ошибка: ' + K.err : ''}`,
        ...permsText(),
        `авто-прогон здесь: ${isAuto() ? 'вкл' : 'выкл'}`,
        `перехват: ${capRe ? 'шаблон ' + capRe : 'авто'}; потоков поймано ${CAPS.length}${CAPS.length ? ': ' + CAPS.map((c) => `#${c.id} ${shortUrl(c.url)} ${c.done ? c.bytes + ' байт' : 'идёт'}`).join(', ') : ''}`,
        ...capSamples(),
        keys ? `ключи хранилища: ${keys.join(', ')}` : '',
        ...inputsText(),
        `ТВП-петля: ${tl.on ? 'вкл' : 'выкл'}, режим ${tl.mode === 'attach' ? 'подставка' : 'петля'}, ${tl.pending ? 'результат ждёт отправки, ' : ''}${tl.send ? `авто ${tl.steps}/${TLC.max}, на цель ${tl.goalSteps || 0}/${TLC.goalMax}` : 'ручная отправка'}, шагов всего ${tl.total || 0}, ${tl.status}`,
        '', '— журнал этой вкладки —', ...LOG,
      ].filter((x) => x !== '').join('\n');
    }
    // Поле ввода и кнопка «отправить», как их нашёл мост (подсветка: меню «ТамперОС: показать поле ввода и кнопку»).
    function inputsText() {
      const el = inputBox(), b = el && sendBtn(el, true), cands = inputCands();
      const short = (e) => e.tagName.toLowerCase() + attrs(e, /^(id|class|name|role|aria-label|placeholder)$/).replace(/\[class="([^"]{40})[^"]*"\]/, '[class="$1…"]');
      return [`поле ввода [${selSrc('input')}]: ${el ? hxPath(el) : 'НЕ НАЙДЕНО (ищу ' + sel('input') + ') — скрипт никуда не пишет'}`,
        `кандидаты в поле ввода: ${cands.length}` + cands.slice(-8).map((c) => `\n    ${c.el === el ? '✓' : '✗'} ${short(c.el)} — ${c.why || (c.el === el ? 'выбрано' : 'годно, но не последнее')}`).join(''),
        `кнопка «отправить» [${selSrc('send')}]: ${b ? hxPath(b) + `  «${label(b).slice(0, 40)}»` + (b.disabled ? ' (сейчас неактивна)' : '') : el ? 'не найдена — отправка нажатием Enter в поле' : '—'}`,
        ...['assistant', 'user', 'stop', 'cont'].map((k) => `${SEL_NAMES[k]} [${selSrc(k)}]: найдено ${qsa(sel(k)).length}${badSel(sel(k)) ? ' — НЕВЕРНЫЙ СЕЛЕКТОР' : ''}${selSite[k] ? ' · ' + selSite[k] : ''}`)];
    }
    function showInputs() {
      unmark();
      const el = inputBox(), b = el && sendBtn(el);
      if (el) mark(el, '#06c', 'поле ввода ТамперОС'); if (b) mark(b, '#c60', 'отправить');
      L(inputsText().join(' · '));
      setTimeout(unmark, 8000);
      if (!el) alert('Поле ввода не найдено. Пришли «ТамперОС: диагностика» (она уже в буфере).');
    }
    // Путь в DOM, как в диагностике hx: элемент и его предки снизу вверх, с id/class/role/aria-label/data-*.
    const cut = (x, n) => (x.length > n ? x.slice(0, n) + ' …[' + x.length + ']' : x);
    function attrs(e, re) {
      // значения вроде data-props на huggingface.co несут csrfToken: такие атрибуты в отчёт не идут
      return Array.from(e.attributes).filter((a) => re.test(a.name) && !/props|token|csrf|session|auth|secret|key/i.test(a.name)).map((a) => `[${a.name}="${cut(a.value, 100)}"]`).join('');
    }
    function hxPath(el) {
      const out = [];
      for (let e = el; e && e.nodeType === 1 && e !== document.body && out.length < 9; e = e.parentElement)
        out.push(e.tagName.toLowerCase() + attrs(e, /^(id|class|role|type|aria-label|data-)/));
      return out.join('\n    < ');
    }
    const label = (b) => ((b.getAttribute('aria-label') || '') + ' ' + (b.title || '') + ' ' + (b.textContent || '')).replace(/\s+/g, ' ').trim();
    // Текст, который сайт сам кладёт в буфер своей кнопкой Copy (находка Владимира в hx): это ответ ровно так, как его
    // написала модель. Перехватываем clipboard.writeText/write на время клика, буфер пользователя не трогается.
    function viaCopy(btn) {
      const page = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window, clip = page.navigator && page.navigator.clipboard;
      if (!btn || !clip) return Promise.resolve(null);
      return new Promise((resolve) => {
        const end = (t) => { clearTimeout(timer); delete clip.writeText; delete clip.write; resolve(typeof t === 'string' && t.trim() ? t : null); };
        const timer = setTimeout(() => end(null), 1500);
        const put = (name, f) => Object.defineProperty(clip, name, {configurable: true, value: f});
        try {
          put('writeText', (t) => { end(String(t)); return Promise.resolve(); });
          put('write', async (items) => { end(await (await items[0].getType('text/plain')).text()); });
          btn.click();
        } catch (_) { end(null); }
      });
    }
    // Кнопка Copy для документа: сначала у самого блока кода, потом ближайшая у сообщения.
    // Кнопка не должна принадлежать другому блоку кода: общий предок её и документа не содержит чужих <pre>.
    function copyBtnFor(root) {
      const isCopy = (b) => !isOurs(b) && /\bcopy\b|копир/i.test(label(b));
      const own = (b) => {
        const pr = b.closest('pre'); if (pr && pr !== root) return false;
        const top = lca(b, root);
        return Array.from(top.querySelectorAll('pre')).every((p) => p === root || root.contains(p) && root.tagName !== 'PRE');
      };
      for (let e = root, i = 0; e && e !== document.body && i < 6; e = e.parentElement, i++) {
        const b = Array.from(e.querySelectorAll('button,[role=button]')).filter((x) => isCopy(x) && own(x));
        if (b.length) return b[0];
      }
      return null;
    }
    function domPath(el) {
      const parts = [];
      for (let n = el; n && n.nodeType === 1 && n !== document.body && parts.length < 12; n = n.parentElement) {
        let p = n.tagName.toLowerCase();
        if (n.id) p += '#' + n.id;
        const cls = typeof n.className === 'string' ? n.className.trim().split(/\s+/).filter(Boolean).slice(0, 2) : [];
        if (cls.length) p += '.' + cls.join('.');
        const sib = n.parentElement ? [...n.parentElement.children].filter((c) => c.tagName === n.tagName) : [];
        if (sib.length > 1) p += `:nth-of-type(${sib.indexOf(n) + 1})`;
        parts.unshift(p);
      }
      return parts.join(' > ') || el.tagName.toLowerCase();
    }
    const vis = (el) => (typeof el.innerText === 'string' ? el.innerText : el.textContent);  // innerText = как видит глаз
    async function pageText() {
      const out = [`ТамперОС ${VERSION} анализ страницы · ${new Date().toISOString()} · ${location.origin + location.pathname}`, ...inputsText()];
      // чат во встроенном окне (Spaces на huggingface.co): скрипт в iframe не заходит (@noframes), адрес — без query
      for (const f of Array.from(document.querySelectorAll('iframe')).filter((x) => !isOurs(x))) {
        const r = f.getBoundingClientRect();
        if (r.width * r.height < innerWidth * innerHeight * 0.25) continue;
        let u = ''; try { const x = new URL(f.src, location.href); if (/^https?:$/.test(x.protocol)) u = x.origin + x.pathname; } catch (_) {}
        if (u) out.push(`чат во встроенном окне (iframe), открой его адрес отдельно: ${u}`);
      }
      const all = (sel) => Array.from(document.querySelectorAll(sel)).filter((e) => !isOurs(e));
      out.push(`на странице: <pre> ${all('pre').length}, <table> ${all('table').length}, <code> ${all('code').length}`);
      const ms = markers(), cs = clusters();
      out.push(`маркеров ТВП: ${ms.length} (таблиц со слотами ${ms.filter((m) => !m.raw).length}, блоков кода ${ms.filter((m) => m.raw).length}); документов: ${cs.length}`);
      { const sk = skippedMarkers(); if (sk.length) { const by = {}; sk.forEach((w) => { by[w] = (by[w] || 0) + 1; }); out.push(`пропущено блоков со слотами: ${sk.length} (${Object.entries(by).map(([w, n]) => w + ' ' + n).join(', ')})`); } }
      for (let i = 0; i < cs.length; i++) {
        const c = cs[i], root = rootOf(c, cs), sent = serialize(root);
        out.push('', `=== документ ${i + 1}: ${c.length} маркер(ов)`, `корень: ${hxPath(root)}`);
        c.forEach((m) => out.push(`маркер: ${hxPath(m)}`));
        out.push(`--- что мост отправит (${sent.length} симв.) ---`, sent);
        const seen = root.tagName === 'PRE' ? vis(codeOf(root)) : vis(root);
        out.push(`--- innerText (${seen.length} симв.) — так видит глаз ---`, seen);
        const btn = copyBtnFor(root), raw = await viaCopy(btn);
        out.push(`--- кнопка Copy сайта${btn ? ' «' + cut(label(btn), 40) + '»' : ''}: ${raw ? raw.length + ' симв.' : 'не дала текста'} ---`);
        if (raw) {
          out.push(raw);
          const norm = (x) => x.replace(/\r/g, '').trim();
          out.push(`--- отправка == Copy: ${norm(sent) === norm(raw) ? 'да' : 'нет'}; если нет, а Copy совпадает с экраном — портит извлечение, если и Copy такой же кривой — модель ---`);
        }
      }
      out.push('', 'кнопки управления (продолжить/стоп/ещё/copy):');
      all('button,[role=button]').filter((b) => /продолж|continue|stop|стоп|regenerat|перегенер|ещё|more|retry|copy|копир/i.test(label(b)))
        .slice(-12).forEach((b) => out.push(`«${cut(label(b), 50)}»: ${hxPath(b)}`));
      out.push('', 'запросы страницы (пути, без query): ' + Array.from(new Set((typeof performance.getEntriesByType === 'function' ? performance.getEntriesByType('resource') : [])
        .filter((r) => /fetch|xmlhttp|eventsource|other/.test(r.initiatorType))
        .map((r) => { try { const u = new URL(r.name); return u.host + u.pathname.replace(/[\w-]{20,}/g, '…'); } catch (_) { return '?'; } }))).slice(-15).join(', '));
      // область чата: самая большая прокручиваемая, деревом с короткими текстами (как в hx). Поля ввода не в счёт: на пустом
      // чате прокручиваемым оказывается только textarea. Тогда — контейнер чата вокруг поля ввода.
      const field = (e) => /^(TEXTAREA|INPUT|SELECT)$/.test(e.tagName) || e.isContentEditable;
      const ib = inputBox();
      const chat = all('*').filter((e) => !field(e) && e.scrollHeight > e.clientHeight + 4 && /auto|scroll/.test(getComputedStyle(e).overflowY))
        .sort((a, b) => b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0] ||
        (ib && ib.closest('main, [class*="chat"], [id*="chat"], #root, #app')) || document.querySelector('main') || document.body;
      out.push('', 'область чата: ' + hxPath(chat));
      let left = 260;
      const tree = (e, d) => {
        if (left-- <= 0 || /^(script|style|svg)$/i.test(e.tagName) || isOurs(e) || isCaptcha(e)) return;
        const own = Array.from(e.childNodes).filter((n) => n.nodeType === 3).map((n) => n.data.trim()).join(' ').trim();
        out.push('  '.repeat(d) + e.tagName.toLowerCase() + attrs(e, /^(id|class|role|aria-label|title|data-)/) + (own ? ` «${cut(own, 40)}»` : ''));
        for (const ch of e.children) tree(ch, d + 1);
      };
      tree(chat, 0);
      return out.join('\n');
    }
    // Разница по словам между потоком и экраном (LCS): [-…-] есть в потоке, нет на экране; {+…+} наоборот.
    function wordDiff(a, b) {
      const A = a.split(/\s+/).filter(Boolean).slice(0, 1500), B = b.split(/\s+/).filter(Boolean).slice(0, 1500);
      const n = A.length, m = B.length, D = new Uint16Array((n + 1) * (m + 1));
      for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--)
        D[i * (m + 1) + j] = A[i] === B[j] ? D[(i + 1) * (m + 1) + j + 1] + 1 : Math.max(D[(i + 1) * (m + 1) + j], D[i * (m + 1) + j + 1]);
      const ops = []; let i = 0, j = 0;
      while (i < n || j < m) {
        if (i < n && j < m && A[i] === B[j]) { ops.push(['=', A[i]]); i++; j++; }
        else if (j >= m || (i < n && D[(i + 1) * (m + 1) + j] >= D[i * (m + 1) + j + 1])) { ops.push(['-', A[i]]); i++; }
        else { ops.push(['+', B[j]]); j++; }
      }
      const out = []; let k = 0;
      while (k < ops.length) {
        if (ops[k][0] === '=') { k++; continue; }
        const from = Math.max(0, k - 3); let e = k; while (e < ops.length && ops[e][0] !== '=') e++;
        const ctx = (x, y) => ops.slice(x, y).map((o) => o[1]).join(' ');
        const del = ops.slice(k, e).filter((o) => o[0] === '-').map((o) => o[1]).join(' ');
        const add = ops.slice(k, e).filter((o) => o[0] === '+').map((o) => o[1]).join(' ');
        out.push(`  …${ctx(from, k)} ${del ? '[-' + del + '-]' : ''}${add ? '{+' + add + '+}' : ''} ${ctx(e, Math.min(ops.length, e + 3))}…`);
        k = e;
      }
      return out;
    }
    function streamText() {
      const out = [`ТамперОС поток ответов · ${new Date().toISOString()} · ${location.origin + location.pathname}`,
        `перехват: ${capRe ? 'шаблон ' + capRe : 'авто (event-stream, ndjson или адрес чат-API)'}; поймано потоков: ${CAPS.length}`];
      for (const c of CAPS.slice().reverse().slice(0, 5)) {
        out.push('', `=== поток #${c.id}: ${c.kind} ${c.method} ${shortUrl(c.url)} · ${c.status} ${c.ct || '?'} · ${c.chunks.length} кусков, ${c.bytes} байт, ${c.done ? c.ms + ' мс' : 'ещё идёт'}${c.cut ? ', обрезан' : ''}${c.error ? ', ошибка ' + c.error : ''}`);
        if (!c.text && c.done === false) { const a = assemble(c); c.format = a.format; c.text = a.text; }
        out.push(`формат: ${c.format || '?'}`);
        const raw = c.chunks.map((x, i) => `⟦${i} +${x.t}мс⟧${x.text}`).join('');
        out.push(`--- сырой поток с границами кусков (${raw.length} симв.) ---`, cut(raw, 15000));
        out.push(`--- собранный текст (${(c.text || '').length} симв.) ---`, cut(c.text || '', 8000));
      }
      const cs = clusters();
      cs.forEach((cl, i) => {
        const root = rootOf(cl, cs), seen = root.tagName === 'PRE' ? vis(codeOf(root)) : vis(root);
        const s = fromStream(root, seen);
        out.push('', `=== документ ${i + 1} на экране (${seen.length} симв.): ${s ? s.source : 'в потоках не найден'}`);
        if (s) {
          const d = wordDiff(s.doc, seen);
          out.push(d.length ? `разница поток → экран, ${d.length} мест ([-есть в потоке, нет на экране-] {+наоборот+}):` : 'поток и экран совпадают по словам', ...d);
        }
      });
      return out.join('\n');
    }
    // Поток, из которого текст не вынут (незнакомый формат): первые и последние события data: по 200 симв.,
    // чтобы следующий формат был виден сразу по присланной диагностике.
    function capSamples() {
      const out = [];
      for (const c of CAPS.slice(-6)) {
        if (!c.done) continue;
        if (c.siteError) { out.push(`  #${c.id} ${c.format || ''}: ошибка сайта: ${cut(c.siteError, 200)}`); continue; }
        if ((c.text || '').trim() || c.service) continue;
        const raw = c.chunks.map((x) => x.text).join('');
        let ev = raw.split(/\r?\n/).filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trim()).filter(Boolean);
        if (!ev.length) ev = raw.split(/\r?\n/).filter((l) => l.trim());
        const sh = (x) => cut(x.replace(/\s+/g, ' '), 200);
        out.push(`  #${c.id} формат ${c.format || '?'}: текст не вынут; событий ${ev.length}`);
        ev.slice(0, 3).forEach((x, i) => out.push(`    первое ${i + 1}: ${sh(x)}`));
        if (ev.length > 3) ev.slice(Math.max(3, ev.length - 3)).forEach((x, i, a) => out.push(`    с конца ${a.length - i}: ${sh(x)}`));
      }
      return out;
    }
    // ---------- буфер обмена ----------
    // Браузер (Safari особенно) пишет в буфер только внутри нажатия; после await или из меню Tampermonkey нажатия
    // уже нет. Поэтому два пути, и «скопировано» — только когда путь подтвердил успех:
    //  copyNow(text, say, sel) — синхронно в обработчике кнопки: clipboard.writeText, при отказе textarea + execCommand,
    //    потом GM_setClipboard. Не вышло — честная строка и выделенный текст (sel — элемент с текстом) для долгого нажатия.
    //  copyAuto(text, say, what) — без нажатия: только GM_setClipboard; без его подтверждения — «нажми „скопировать“».
    // say(строка) пишет итог туда, где человек его увидит.
    function gmCopy(t, cb) {
      if (typeof GM_setClipboard !== 'function') return false;
      let called = false;
      try { GM_setClipboard(t, 'text', () => { called = true; cb && cb(true); }); } catch (_) { return false; }
      if (cb) setTimeout(() => { if (!called) cb(false); }, 1500);
      return true;
    }
    function execCopy(t) {
      const ta = document.createElement('textarea');
      ta.value = t; ta.setAttribute('readonly', ''); ta.className = 'tos-box';
      ta.style.cssText = 'all:initial;position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;font-size:16px;';
      const prev = document.activeElement;
      try {
        (document.body || document.documentElement).appendChild(ta);
        ta.focus({preventScroll: true}); ta.select(); ta.setSelectionRange(0, t.length);
        return document.execCommand && document.execCommand('copy') === true;
      } catch (_) { return false; } finally { ta.remove(); try { if (prev && prev.focus) prev.focus({preventScroll: true}); } catch (_) {} }
    }
    // Текст для ручного копирования: поле textarea рядом с элементом after, текст в нём выделен. Выделение через Range
    // внутри shadow DOM браузеры вправе не принять (корень диапазона не документ), выделение в поле работает везде.
    function pickBox(after, t) {
      try {
        let ta = after.parentNode.querySelector(':scope > textarea.cpt');
        if (!ta) { ta = document.createElement('textarea'); ta.className = 'cpt'; ta.readOnly = true; ta.rows = 8; ta.style.cssText = 'width:100%;box-sizing:border-box;font:inherit;font-size:16px'; after.parentNode.insertBefore(ta, after); }
        ta.value = t; ta.focus({preventScroll: false}); ta.select(); ta.setSelectionRange(0, t.length);
        return true;
      } catch (_) { return false; }
    }
    function copyNow(t, say, sel) {
      const fail = () => {
        const el = typeof sel === 'function' ? sel() : sel, picked = !!el && pickBox(el, t);
        if (gmCopy(t, (ok) => say(ok ? 'Tampermonkey сообщил, что скопировал: проверь вставкой' + (picked ? '; если пусто — текст выделен в поле рядом, долгое нажатие → «Скопировать»' : '')
          : '⚠ не скопировалось' + (picked ? ': текст выделен в поле рядом, долгое нажатие → «Скопировать»' : ': выдели текст отчёта долгим нажатием и скопируй')))) { say('отправлено в буфер через Tampermonkey, жду подтверждения…'); return; }
        say('⚠ не скопировалось' + (picked ? ': текст выделен в поле рядом, долгое нажатие → «Скопировать»' : ': выдели текст отчёта долгим нажатием и скопируй'));
      };
      const clip = navigator.clipboard;
      if (clip && typeof clip.writeText === 'function') {
        let p; try { p = clip.writeText(t); } catch (_) { p = Promise.reject(); }
        Promise.resolve(p).then(() => say('скопировано в буфер'), () => { if (execCopy(t)) say('скопировано в буфер'); else fail(); });
        return;
      }
      if (execCopy(t)) return say('скопировано в буфер');
      fail();
    }
    function copyAuto(t, say, what) {
      const w = what || 'готово';
      if (gmCopy(t, (ok) => say(ok ? `${w}; Tampermonkey сообщил, что скопировал в буфер (если вставка пустая — нажми «скопировать»)` : `${w}; в буфер не подтверждено — нажми «скопировать»`))) say(`${w}; отправляю в буфер через Tampermonkey…`);
      else say(`${w}; нажми «скопировать»`);
    }
    // Отчёты (диагностика, анализ страницы, поток, запись изменений) — вкладка «отчёты» в окне ТамперОС,
    // а не отдельное окно: на телефоне второе окно уходило под первое и его не было видно.
    let panel = null;   // {kind, q(селектор)} — собранная вкладка «отчёты» или null
    function buildRep(box) {
      box.innerHTML = `<div class="rbt"><button class="rd">диагностика</button><button class="rp">анализ страницы</button><button class="rf">поток</button><button class="rr">● запись изменений</button><button class="rh">снять подсветку</button>
        <button class="rc">скопировать</button><button class="rs">сохранить в /home машины</button></div>
        <div class="rst muted"></div><pre class="rt"></pre>`;
      const $ = (c) => box.querySelector(c);
      panel = {kind: null, q: $};
      $('.rd').onclick = () => fill('diag'); $('.rp').onclick = () => fill('page'); $('.rf').onclick = () => fill('stream');
      $('.rr').onclick = () => { if (rec) stopRec('остановлено кнопкой'); else startRec(); };
      $('.rh').onclick = unmark;
      $('.rc').onclick = () => copyNow($('.rt').textContent, (x) => { $('.rst').textContent = x; }, $('.rt'));
      $('.rs').onclick = async () => {
        const name = `tamperos-diag/${location.host}-${new Date().toISOString().replace(/[:.]/g, '-')}-${panel.kind}.txt`;
        $('.rst').textContent = 'сохраняю…';
        const r = await request('save', $('.rt').textContent, (x) => { $('.rst').textContent = x; }, {path: name});
        $('.rst').textContent = r.ok ? `сохранено: /home/${name}` : '💥 ' + r.error;
      };
    }
    // Открыть окно на вкладке «отчёты» (развернуть, если свёрнуто или спрятано). kind — что показать сразу.
    function showPanel(kind, opt) {
      wstate.tab = 'rep'; wstate.hidden = false; wstate.collapsed = false; wstate.opened = true; saveW();
      ensureWin(true); winGeom();
      if (!panel) buildRep(win.shadowRoot.querySelector('.p.rep'));
      renderWin();
      return kind ? fill(kind, opt) : undefined;
    }
    // ---------- запись изменений DOM: куда ставить хук ----------
    // Пока идёт запись, сгенерируй ответ (или нажми «Продолжить»). Запись сама встанет через
    // QUIET_MS тишины после последнего изменения или через MAX_MS. Это диагностика: хук выбираешь ты.
    const QUIET_MS = 6000, MAX_MS = 180000;
    let rec = null, marks = [];
    function mark(el, color, label) {
      const r = el.getBoundingClientRect();
      const m = document.createElement('div');
      m.className = 'tos-box';
      m.style.cssText = `all:initial;position:absolute;z-index:2147483646;pointer-events:none;border:2px dashed ${color};` +
        `left:${r.left + scrollX - 2}px;top:${r.top + scrollY - 2}px;width:${r.width}px;height:${r.height}px;`;
      const t = document.createElement('div');
      t.textContent = label;
      t.style.cssText = `all:initial;position:absolute;left:0;top:-16px;font:11px monospace;background:${color};color:#fff;padding:0 4px;`;
      m.appendChild(t); document.body.appendChild(m); marks.push(m);
    }
    function unmark() { marks.forEach((m) => m.remove()); marks = []; }
    function controls() {
      const re = /продолж|continue|stop|стоп|останов|regenerat|перегенер|ещё|more|retry|повтор/i;
      return [...document.querySelectorAll('button,[role=button],a')].filter((b) => !isOurs(b) &&
        re.test((b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.title || '')));
    }
    function startRec() {
      unmark();
      const stats = new Map(); // элемент → {adds, edits, first, last, chars}
      const t0 = Date.now(); let last = t0;
      const bump = (el, kind, chars) => {
        if (!el || isOurs(el)) return;
        let st = stats.get(el);
        if (!st) { st = {adds: 0, edits: 0, first: Date.now() - t0, last: 0, chars: 0}; stats.set(el, st); }
        st[kind]++; st.last = Date.now() - t0; st.chars += chars; last = Date.now();
      };
      const ctl0 = controls().map((b) => b.textContent.trim());
      const mo = new MutationObserver((muts) => {
        for (const m of muts) {
          if (m.type === 'characterData') bump(m.target.parentElement, 'edits', (m.target.textContent || '').length - (m.oldValue || '').length);
          else for (const n of m.addedNodes) bump(m.target.nodeType === 1 ? m.target : m.target.parentElement, 'adds', (n.textContent || '').length);
        }
      });
      mo.observe(document.body, {childList: true, subtree: true, characterData: true, characterDataOldValue: true});
      const tick = setInterval(() => {
        const st = panel && panel.q('.rst');
        if (st) st.textContent = `запись: ${Math.round((Date.now() - t0) / 1000)} с, узлов с изменениями ${stats.size}`;
        if (stats.size && Date.now() - last > QUIET_MS) stopRec(`тишина ${QUIET_MS / 1000} с`);
        else if (Date.now() - t0 > MAX_MS) stopRec('лимит ' + MAX_MS / 1000 + ' с');
      }, 500);
      rec = {mo, tick, stats, t0, ctl0};
      L('запись изменений DOM начата');
      if (panel) { panel.kind = 'rec'; panel.q('.rt').textContent = 'Запись идёт. Сгенерируй ответ в чате (или нажми «Продолжить»), запись сама встанет после тишины.'; }
    }
    function stopRec(why) {
      if (!rec) return;
      const {mo, tick, stats, t0, ctl0} = rec; rec = null;
      mo.disconnect(); clearInterval(tick);
      L('запись изменений DOM остановлена: ' + why);
      const live = [...stats].filter(([el]) => el.isConnected);
      const top = live.sort((a, b) => (b[1].adds + b[1].edits) - (a[1].adds + a[1].edits)).slice(0, 10);
      const out = [`ТамперОС запись изменений · ${location.href} · ${Math.round((Date.now() - t0) / 1000)} с, остановка: ${why}`];
      out.push(`узлов с изменениями: ${stats.size} (из них ещё на странице ${live.length})`);
      // Узлы с одним разовым изменением (вставили контейнер сообщения и всё) в «поток» не берём,
      // иначе общий предок уезжает до всей ленты чата.
      const hot = top.filter(([, st]) => st.adds + st.edits >= 2);
      if (top.length) {
        const common = (hot.length ? hot : top).map(([el]) => el).reduce((a, b) => lca(a, b));
        out.push(`общий предок всех горячих узлов (кандидат на хук «весь поток»): ${domPath(common)}`, `  ${hxPath(common)}`);
        mark(common, '#d33', 'поток');
        // Ответ, разбитый на несколько блоков: горячие узлы с разными детьми общего предка.
        const parts = new Map();
        for (const [el] of (hot.length ? hot : top)) {
          if (el === common || !common.contains(el)) continue;
          let n = el; while (n.parentElement !== common) n = n.parentElement;
          parts.set(n, (parts.get(n) || 0) + 1);
        }
        out.push(`блоков под общим предком, куда шли изменения: ${parts.size}`);
        [...parts.keys()].forEach((p, i) => { out.push(`  блок ${i + 1}: ${domPath(p)}`); mark(p, '#36c', 'блок ' + (i + 1)); });
        out.push('', 'самые горячие узлы (добавления / правки текста / прирост символов / первое и последнее изменение, мс от старта):');
        top.forEach(([el, st], i) => out.push(`  ${i + 1}. +${st.adds} ~${st.edits} Δ${st.chars} [${st.first}…${st.last}] ${domPath(el)}`));
      } else out.push('изменений не было');
      const ctl = controls();
      out.push('', `кнопки управления (продолжить/стоп/ещё): ${ctl.length}`);
      ctl.forEach((b) => { out.push(`  «${b.textContent.trim().slice(0, 40) || b.getAttribute('aria-label')}» ${domPath(b)}`); mark(b, '#c80', 'кнопка'); });
      out.push(`  до записи были: ${ctl0.map((x) => '«' + x.slice(0, 30) + '»').join(', ') || 'нет'}`);
      const text = out.join('\n');
      L(`запись: ${stats.size} узлов, ${ctl.length} кнопок`);
      if (!panel) showPanel();
      panel.kind = 'rec';
      panel.q('.rt').textContent = text;
      copyAuto(text, (x) => { if (panel) panel.q('.rst').textContent = x + ' · красное — поток, синее — блоки, оранжевое — кнопки'; }, 'запись готова');
    }

    const live = (line) => { if (panel && panel.kind === 'diag') panel.q('.rt').textContent += '\n' + line; };
    function fill(kind, opt) {
      if (!panel) return showPanel(kind);
      { const old = panel.q('textarea.cpt'); if (old) old.remove(); }
      panel.kind = kind;
      panel.q('.rst').textContent = '';
      const t = panel.q('.rt');
      if (kind === 'diag') {
        t.textContent = diagText(); logSubs.add(live);
        if (opt && opt.probe === false) return;
        const st = (x) => { if (panel && panel.kind === 'diag') panel.q('.rst').textContent = x; };
        st('пробы «что разрешает сайт» идут, отчёт дополняется…');
        return runProbes(() => { if (panel && panel.kind === 'diag') panel.q('.rt').textContent = diagText(); }).then(() => st('пробы готовы: «скопировать» берёт полный отчёт'));
      }
      logSubs.delete(live);
      const st = (x) => { if (panel && panel.kind === kind) panel.q('.rst').textContent = x; };
      if (kind === 'stream') { const x = streamText(); t.textContent = x; copyAuto(x, st); return; }
      t.textContent = 'анализирую…';
      return pageText().then((x) => { t.textContent = x; copyAuto(x, st); });
    }

    // ---------- плавающее окно ----------
    // Перетаскивается за заголовок, сворачивается в полоску, прячется (вернуть: меню «ТамперОС: окно»).
    // Положение и состояние запоминаются для каждого сайта. Внутри вживую: перехваченные потоки, документы ТВП
    // из потоков и со страницы с кнопкой ▶ (прогон не зависит от того, нашлась ли кнопка в DOM), журнал.
    // Само появляется, только когда пойман поток или найден документ, чтобы не мешать на обычных сайтах.
    const WKEY = 'tos.win.' + location.host;
    let winGeom = () => {};
    let win = null, wstate = Object.assign({x: null, y: 80, collapsed: false, hidden: false, tab: 'loop', opened: false}, GM_getValue(WKEY, {}));
    const saveW = () => GM_setValue(WKEY, wstate);
    const docBoxes = new Map();   // ключ документа → коробка прогона в окне
    let lastClusters = [];        // документы ТВП со страницы по последнему скану (окно не ищет заново)
    // Окно рисуется только по событию (новый кусок потока, скан страницы, машина, hx), не чаще 4 раз в секунду
    // и только когда видно. В простое ни одного таймера.
    let rTimer = null;
    function wantRender(ms) {
      if (rTimer || (win ? wstate.hidden : wstate.hidden || !(CAPS.length || lastClusters.length))) return;
      rTimer = setTimeout(() => { rTimer = null; try { renderWin(); } catch (e) { L('окно: ' + e); } }, ms || 250);
    }
    function toggleWin() {
      wstate.hidden = !!(win && !wstate.hidden && win.isConnected); wstate.opened = true; saveW();
      if (!wstate.hidden) { ensureWin(true); renderWin(); } else if (win) win.style.display = 'none';
    }
    function ensureWin(force) {
      if (win && win.isConnected) { win.style.display = wstate.hidden ? 'none' : ''; return win; }
      if (!force && wstate.hidden) return null;
      win = document.createElement('div');
      panel = null; logSubs.delete(live);
      win.className = 'tos-box';
      win.style.cssText = 'all:initial;position:fixed;z-index:2147483647;';
      const sh = win.attachShadow({mode: 'open'});
      sh.innerHTML = `<style>
        .w{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;box-sizing:border-box;width:450px;min-width:260px;min-height:60px;max-width:100vw;max-height:100vh;background:#fff;color:#111;border:2px solid #6a6;border-radius:8px;box-shadow:0 4px 20px #0006;overflow:hidden;resize:both;display:flex;flex-direction:column}
        .w.col{resize:horizontal;min-height:0;height:auto!important}
        @media (prefers-color-scheme: dark){.w{background:#111;color:#cfc}}
        .hd{cursor:grab;background:#6a6;color:#fff;padding:3px 6px;display:flex;gap:6px;align-items:center;user-select:none;touch-action:none}
        .hd .v{font-size:15px;font-weight:bold}
        .hd .t{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
        .hd button{font:inherit;cursor:pointer;background:#fff3;color:#fff;border:0;border-radius:3px;padding:0 6px}
        .main{flex:1;display:flex;flex-direction:column;min-height:0}
        .tabs{display:flex;flex-wrap:wrap;gap:4px;padding:4px 6px;border-bottom:1px solid #8884}
        .tabs button{font:inherit;cursor:pointer}
        .tabs button.on{font-weight:bold;text-decoration:underline}
        .bd{flex:1;min-height:0;overflow:auto;padding:4px 6px}
        .it{border-bottom:1px dashed #8886;padding:4px 0}
        .it pre{white-space:pre-wrap;margin:2px 0;max-height:12em;overflow:auto;opacity:.85}
        .muted{opacity:.6}
        .rep button{font:inherit;cursor:pointer;margin:0 4px 4px 0}
        .rep pre{white-space:pre-wrap;margin:4px 0;border:1px solid #8884;padding:4px}
      </style><div class="w"><div class="hd"><span class="v"></span><span class="t">ТамперОС</span><button class="mx" title="развернуть / обычный размер">□</button><button class="min" title="свернуть">_</button><button class="cls" title="спрятать (вернуть: меню Tampermonkey → ТамперОС: окно)">×</button></div>
        <div class="main"><div class="tabs"><button data-t="loop">ТВП-петля</button><button data-t="streams">потоки</button><button data-t="docs">документы ТВП</button><button data-t="hx">hx v3</button><button data-t="machine">машина</button><button data-t="site">сайт</button><button data-t="sess">сессии</button><button data-t="log">журнал</button><button data-t="rep">отчёты</button></div>
        <div class="bd"><div class="p loop"></div><div class="p streams"></div><div class="p docs"></div><div class="p hx"></div><div class="p machine"></div><div class="p site"></div><div class="p sess"></div><pre class="p log"></pre><div class="p rep"></div></div></div></div>`;
      document.documentElement.appendChild(win);
      const $ = (c) => sh.querySelector(c), hd = $('.hd'), wb = $('.w');
      // Размер: тянуть за правый нижний угол (resize), запоминается для сайта вместе с позицией. Окно всегда
      // возвращается в видимую область (после смены размера экрана тоже). «□» — развернуть почти на весь экран.
      winGeom = () => {
        if (wstate.max) { win.style.left = '1vw'; win.style.top = '1vh'; wb.style.width = '98vw'; wb.style.height = '96vh'; wb.classList.remove('col'); return; }
        const w = Math.min(Math.max(wstate.w || 450, 260), innerWidth), h = wstate.h ? Math.min(Math.max(wstate.h, 120), innerHeight) : null;
        wb.style.width = w + 'px'; wb.style.height = h && !wstate.collapsed ? h + 'px' : (wstate.collapsed ? '' : Math.min(innerHeight * 0.7, 520) + 'px');
        wb.classList.toggle('col', !!wstate.collapsed);
        const x = wstate.x == null ? innerWidth - w - 20 : wstate.x;
        const hh = wstate.collapsed ? 30 : (h || Math.min(innerHeight * 0.7, 520));
        wstate.x = Math.min(Math.max(0, x), Math.max(0, innerWidth - w));          // при старте окно видно целиком
        wstate.y = Math.min(Math.max(0, wstate.y || 0), Math.max(0, innerHeight - hh));
        win.style.left = wstate.x + 'px'; win.style.top = wstate.y + 'px';
      };
      winGeom();
      addEventListener('resize', () => { if (win && win.isConnected) winGeom(); });
      let rsT = null;
      if (typeof ResizeObserver === 'function') new ResizeObserver(() => {
        if (wstate.max || wstate.collapsed) return;
        clearTimeout(rsT);
        rsT = setTimeout(() => { const r = wb.getBoundingClientRect(); if (r.width && r.height) { wstate.w = Math.round(r.width); wstate.h = Math.round(r.height); saveW(); } }, 400);
      }).observe(wb);
      $('.mx').onclick = () => { wstate.max = !wstate.max; saveW(); winGeom(); renderWin(); };
      let grab = null;
      hd.addEventListener('pointerdown', (e) => { if (e.target.tagName === 'BUTTON') return; const r = win.getBoundingClientRect(); grab = [e.clientX - r.left, e.clientY - r.top]; hd.setPointerCapture(e.pointerId); e.preventDefault(); });
      hd.addEventListener('pointermove', (e) => {
        if (!grab) return;
        if (wstate.max) { wstate.max = false; winGeom(); }
        wstate.x = Math.min(Math.max(0, e.clientX - grab[0]), innerWidth - 120);
        wstate.y = Math.min(Math.max(0, e.clientY - grab[1]), innerHeight - 30);
        win.style.left = wstate.x + 'px'; win.style.top = wstate.y + 'px';
      });
      const drop = () => { if (grab) { grab = null; saveW(); } };
      hd.addEventListener('pointerup', drop); hd.addEventListener('pointercancel', drop);
      $('.min').onclick = () => { wstate.collapsed = !wstate.collapsed; if (wstate.collapsed) wstate.max = false; saveW(); winGeom(); renderWin(); };
      $('.v').title = 'версия скрипта ТамперОС';
      $('.cls').onclick = () => { wstate.hidden = true; saveW(); win.style.display = 'none'; };
      sh.querySelectorAll('.tabs button[data-t]').forEach((b) => { b.onclick = () => { if (b.dataset.t === 'rep') return showPanel(panel && panel.kind ? null : 'page'); wstate.tab = b.dataset.t; saveW(); renderWin(); }; });
      logSubs.add((line) => { if (win && wstate.tab === 'log' && !wstate.collapsed) { const l = sh.querySelector('.log'); l.textContent += line + '\n'; } });
      return win;
    }
    // документы ТВП, которые видны в перехваченных потоках (блоки ``` со слотами или строки слотов в тексте)
    function streamDocs() {
      const out = [];
      for (const c of CAPS.slice().reverse()) {
        const text = c.done ? c.text : assemble(c).text;
        if (!text) continue;
        let docs = fences(text).filter((f) => RAW_SLOT.test(f));
        if (!docs.length && RAW_SLOT.test(text)) docs = [text];
        docs.forEach((d, i) => out.push({key: `s${c.id}.${i}`, doc: d, source: `перехват #${c.id} ${shortUrl(c.url)}${c.done ? '' : ' (поток ещё идёт)'}`, cap: c}));
      }
      return out;
    }
    const firstLine = (d) => (d.split('\n').find((l) => /!table:/.test(l)) || d.split('\n')[0] || '').trim();
    function renderWin() {
      const cs = lastClusters;
      const any = CAPS.length || cs.length || tl.on;
      if (!win && !(any && !wstate.hidden)) return;
      if (!ensureWin(false)) return;
      if (wstate.hidden) return;
      const sh = win.shadowRoot;
      sh.querySelector('.v').textContent = 'v' + VERSION;
      sh.querySelector('.main').style.display = wstate.collapsed ? 'none' : '';
      sh.querySelectorAll('.tabs button[data-t]').forEach((b) => b.classList.toggle('on', b.dataset.t === wstate.tab));
      sh.querySelectorAll('.p').forEach((p) => { p.style.display = p.classList.contains(wstate.tab) ? '' : 'none'; });
      const sd = streamDocs();
      sh.querySelector('.t').textContent = `ТамперОС · машина ${K.state}${K.w || K.ready ? ' (' + kMode() + ')' : ''} · перехват: ${capWhat || 'нет'} · потоков ${CAPS.length} · документов ${sd.length + cs.length}` +
        (V.files.err ? ' · ⚠ файлы vos.js не сохранены' : V.files.conflicts.length ? ` · ⚠ конфликт файлов vos.js: ${V.files.conflicts.length}` : '');
      { const mb = sh.querySelector('.tabs button[data-t="machine"]'); if (mb) mb.textContent = V.files.err || V.files.conflicts.length ? 'машина ⚠' : 'машина'; }
      if (wstate.collapsed) return;
      if (wstate.tab === 'streams') {
        if (CAPS.some((c) => !c.done)) wantRender(1000);     // «идёт N с» — только пока поток идёт
        const box = sh.querySelector('.streams');
        if (!CAPS.length) { box.innerHTML = ''; const m = document.createElement('div'); m.className = 'muted'; m.textContent = 'Потоков пока нет. Отправь сообщение в чат: если строка не появится, перехват на этом сайте не работает — пришли «ТамперОС: диагностика».'; box.appendChild(m); return; }
        box.textContent = '';
        for (const c of CAPS.slice().reverse()) {
          const it = document.createElement('div'); it.className = 'it';
          const h = document.createElement('div');
          h.textContent = `#${c.id} ${c.kind} ${c.method} ${shortUrl(c.url)} · ${c.status} · ${c.chunks.length} кусков, ${c.bytes} байт · ${c.done ? 'готов за ' + c.ms + ' мс' : 'идёт ' + Math.round((Date.now() - c.t0) / 1000) + ' с'}`;
          const t = document.createElement('pre');
          const text = c.done ? c.text : assemble(c).text;
          t.textContent = text.length > 600 ? '…' + text.slice(-600) : text;
          it.append(h, t); box.appendChild(it);
        }
      } else if (wstate.tab === 'docs') {
        const box = sh.querySelector('.docs');
        const items = sd.map((x) => ({key: x.key, label: x.source, get: () => ({doc: x.doc, source: x.source}), doc: x.doc}));
        cs.forEach((c, i) => {
          const root = rootOf(c, cs);
          const doc = serialize(root);
          items.push({key: 'd' + i, label: 'страница, документ ' + (i + 1), get: () => pick(root, serialize(root)), doc});
        });
        if (!items.length) { box.textContent = 'Документов ТВП пока не видно ни в потоках, ни на странице.'; return; }
        const keep = new Set(items.map((x) => x.key));
        for (const [k, b] of docBoxes) if (!keep.has(k)) { b.remove(); docBoxes.delete(k); }
        if (box.firstChild && box.firstChild.nodeType === 3) box.textContent = '';
        for (const x of items) {
          let b = docBoxes.get(x.key);
          if (!b) {
            b = makeBox(box, true);
            q(b, '.st').textContent = `${x.label}: ${firstLine(x.doc)}`;
            docBoxes.set(x.key, b);
          }
          q(b, '.go').onclick = () => run(b, x.get());
        }
      } else if (wstate.tab === 'loop') {
        tlPanel(sh.querySelector('.loop'));
      } else if (wstate.tab === 'hx') {
        hxPanel(sh.querySelector('.hx'));
      } else if (wstate.tab === 'machine') {
        mPanel(sh.querySelector('.machine'));
      } else if (wstate.tab === 'site') {
        sitePanel(sh.querySelector('.site'));
      } else if (wstate.tab === 'sess') {
        sessPanel(sh.querySelector('.sess'));
      } else if (wstate.tab === 'log') {
        const l = sh.querySelector('.log');
        if (!l.textContent) l.textContent = LOG.join('\n') + '\n';
      }
    }
    let capSeen = 0;
    capHook = (c, fin) => {
      wantRender();
      if (c.id > capSeen) { capSeen = c.id; if (chip && !chip.sticky) chipHide(); if (tl.on) tlHuman(); }   // новый запрос к модели: ты что-то отправил
      if (fin) { hxKick(0); tlKick(600); }
    };   // 600 мс: сайт дорисует «Продолжить»

    // ---------- харнесс hx в чате (как мост hx, но исполнитель — машина в браузере, без сервера) ----------
    // Порядок тот же, что у hx_bridge.user.js: New берёт цель из поля ввода, создаёт сессию и вставляет стартовый текст
    // (контракт + цель), его отправляешь сам в НОВОМ чате; дальше ▶ Step или петля: последний ответ модели → машина
    // выполняет его по контракту → наблюдение вставляется в поле ввода (и отправляется, если стоит галочка send).
    // Текст ответа берётся точный: из перехваченного потока, иначе через кнопку Copy сайта; разметку экрана hx не берёт
    // (блоки v3 переносят файлы в самом тексте, а markdown сайта их портит) — так же отказывает и hx.
    // Функции поля ввода (inputBox, setInput, pressSend) — из hx_bridge.user.js 0.1.25, автор кода — сессии Claude в hx.
    const HXK = 'tos.hx.' + location.host;
    const hx = Object.assign({session: '', send: false, contract: 'v3'}, GM_getValue(HXK, {}));
    const saveHx = () => GM_setValue(HXK, {session: hx.session, send: hx.send, contract: hx.contract});
    let hxLoop = false, hxBusy = false, hxSteps = 0, hxSentAt = 0, hxLastCap = 0, hxStatus = 'сессия не выбрана', hxLastObs = '', hxLimit = null;
    const HX_MAX_STEPS = 15;
    const hxOurs = new Set();
    let hxLastUser = GM_getValue('tos.hx.user.' + location.host, '');
    const HARNESS_TEXT = /^\s*(=== (EXIT CODE|TIMEOUT)|\[HARNESS)|\[HARNESS\]/;
    // Селекторы элементов чата. Порядок: свои для этого сайта (вкладка «сайт» окна, хранятся в tos.sel.<host>) →
    // встроенный адаптер для хоста (SITE_ADAPTERS) → общие правила. Пустое значение = следующий уровень.
    const SELX_GEN = {
      input: 'textarea, [contenteditable="true"]',
      send: '',                                       // общее правило — эвристика sendBtn() возле поля ввода
      assistant: '.msg-assistant, [data-message-author-role="assistant"], [data-role="assistant"], [data-testid*="assistant"], .message.assistant, .assistant-message, .bot-message .content-container, [data-component="MessageRow"]:has([data-component="Reasoning"]) [data-component="Message"] [data-component="Markdown"], [data-component="MessageRow"]:has(.icon-redo) [data-component="Message"] [data-component="Markdown"]',
      user: '.msg-user, [data-message-author-role="user"], [data-role="user"], [data-testid*="user-message"], .message.user, .user-message, [data-component="MessageRow"] [data-component="MessageBody"]',
      stop: 'button[aria-label*="Stop" i], button[data-testid*="stop" i], button[title*="Stop" i], button[aria-label*="Стоп" i], button[title*="Стоп" i]',
      cont: '',                                       // общее правило — кнопка «Продолжить/Continue» в последнем ответе модели
    };
    const SEL_NAMES = {input: 'поле ввода', send: 'кнопка «отправить»', assistant: 'сообщения модели', user: 'сообщения человека', stop: 'кнопка «стоп» генерации', cont: 'кнопка «Продолжить» оборванного ответа'};
    const SITE_ADAPTERS = {                          // встроенные адаптеры по хосту
      'oxalpha.com': {cont: '.ox-continue-btn'},     // по живому анализу страницы 2026-12-29: div.ox-continue-bar > button.ox-continue-btn
    };
    const SELK = 'tos.sel.' + location.host;
    let selSite = GM_getValue(SELK, {});
    const sel = (k) => selSite[k] || (SITE_ADAPTERS[location.host] || {})[k] || SELX_GEN[k];
    const selSrc = (k) => (selSite[k] ? 'свой для сайта' : (SITE_ADAPTERS[location.host] || {})[k] ? 'встроенный адаптер' : SELX_GEN[k] ? 'общий' : 'эвристика');
    // Список селекторов через запятую: браузер без :has() отвергает весь список, поэтому при ошибке — по частям.
    const selParts = (s) => s.split(',').map((x) => x.trim()).filter(Boolean);
    function qsa(s) {
      if (!s) return [];
      let a;
      try { a = Array.from(document.querySelectorAll(s)); } catch (_) {
        const set = new Set();
        for (const p of selParts(s)) { try { document.querySelectorAll(p).forEach((e) => set.add(e)); } catch (_) {} }
        a = [...set].sort((x, y) => (x.compareDocumentPosition(y) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
      }
      return a.filter((e) => !isOurs(e));
    }
    const badSel = (s) => { if (!s) return ''; try { document.querySelector(s); return ''; } catch (e) { return selParts(s).some((p) => { try { document.querySelector(p); return true; } catch (_) { return false; } }) ? '' : 'неверный селектор'; } };
    const SELX = new Proxy({}, {get: (t, k) => sel(k)});
    const hnorm = (x) => x.replace(/\s+/g, ' ').trim();
    function hhash(x) { let h = 5381; for (let i = 0; i < x.length; i++) h = ((h << 5) + h + x.charCodeAt(i)) | 0; return x.length + ':' + h; }
    const lastOfSel = (s) => { const n = qsa(s); return n.length ? n[n.length - 1] : null; };
    // Служебные поля капчи (ответ reCAPTCHA, hCaptcha, Turnstile) — не поле ввода ни на каком сайте, даже по своему
    // селектору: их не читаем, не пишем и значение в отчёт не кладём. Саму капчу скрипт не трогает.
    const CAPTCHA_SELF = '.g-recaptcha-response, [name="g-recaptcha-response"], [id^="g-recaptcha-response"], .h-captcha-response, [name="h-captcha-response"], [name="cf-turnstile-response"], [id*="captcha" i], [class*="captcha" i], [name*="captcha" i]';
    const CAPTCHA_BOX = '.grecaptcha-badge, .g-recaptcha, .h-captcha, .cf-turnstile';   // виджеты целиком; чужие обёртки со словом captcha в классе — нет
    const isCaptcha = (e) => { try { return !!(e.matches && (e.matches(CAPTCHA_SELF) || e.closest(CAPTCHA_BOX))); } catch (_) { return false; } };
    // Видимость: свои стили и предков; размер — только где браузер считает раскладку (в тестах без раскладки его нет).
    function visible(e) {
      if (e.closest('[hidden], [aria-hidden="true"]')) return false;
      for (let n = e; n && n.nodeType === 1; n = n.parentElement) { const cs = getComputedStyle(n); if (cs.display === 'none' || cs.visibility === 'hidden') return false; }
      const layout = document.documentElement.getBoundingClientRect().height > 0;
      if (layout) { const r = e.getBoundingClientRect(); if (r.width < 2 || r.height < 2) return false; }
      return true;
    }
    // Все кандидаты в поле ввода с причиной отказа ('' — годен): отчёт перечисляет их, inputBox берёт последний годный.
    function inputCands() {
      const asel = sel('assistant');
      return qsa(sel('input')).map((e) => {
        const why = isCaptcha(e) ? 'служебное поле капчи' : e.readOnly ? 'только чтение' : /system/i.test(e.id + (e.getAttribute('placeholder') || '')) ? 'системное сообщение' :
          asel && !badSel(asel) && e.closest(asel) ? 'внутри сообщения модели' : e.closest('[data-state="inactive"]') ? 'неактивная вкладка' : !visible(e) ? 'невидимо' : '';
        return {el: e, why};
      });
    }
    function inputBox() {
      const n = inputCands().filter((c) => !c.why);
      return n.length ? n[n.length - 1].el : null;
    }
    function setInput(text) {
      const el = inputBox();
      if (!el) return null;
      el.focus();
      if (el.tagName === 'TEXTAREA') {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(el, text);
        el.dispatchEvent(new Event('input', {bubbles: true}));
      } else {
        document.execCommand('selectAll', false, null);
        document.execCommand('insertText', false, text);
      }
      return el;
    }
    const readInput = () => { const el = inputBox(); return el ? (el.tagName === 'TEXTAREA' ? el.value : vis(el)) : ''; };
    // any — и неактивную (для отчёта: на пустом поле сайт держит кнопку выключенной)
    function sendBtn(el, any) {
      if (sel('send')) { const b = qsa(sel('send')).filter((x) => any || !x.disabled); return b.length ? b[b.length - 1] : null; }
      const root = el.closest('form') || el.parentElement && el.parentElement.parentElement || document;
      const btns = Array.from(root.querySelectorAll('button')).filter((b) => (any || !b.disabled) && !isOurs(b));
      const name = (b) => (b.getAttribute('aria-label') || '') + ' ' + (b.title || '');
      const cls = (b) => String(b.className && b.className.baseVal !== undefined ? b.className.baseVal : b.className || '') + ' ' + (b.getAttribute('data-testid') || '') + ' ' + (b.id || '');
      // Кнопка без подписи, только с классом (oxalpha: button.send-btn рядом с полем, и на пустом чате тоже)
      return btns.find((b) => /send|submit|отправ/i.test(name(b))) || btns.find((b) => /(^|[\s_-])send([\s_-]|$)|send-?btn|submit/i.test(cls(b)) && !/attach|upload|file|image/i.test(cls(b) + name(b))) ||
        btns.filter((b) => b.type === 'submit' && !/attach|upload|file|image/i.test(name(b))).pop() || null;
    }
    function pressSend(el) {
      const btn = sendBtn(el);
      if (btn) { btn.click(); return; }
      el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}));
    }
    function hxPaste(text, send) {
      hxOurs.add(hhash(hnorm(text)));
      const el = setInput(text);
      if (!el) { hxSay('нет поля ввода на странице'); return false; }
      hxSentAt = Date.now();
      if (send) setTimeout(() => pressSend(el), 250);
      return true;
    }
    const hxSay = (t) => { hxStatus = t; L('hx: ' + t); wantRender(); };
    const generating = () => qsa(sel('stop')).length > 0;
    // Точный текст последнего ответа: поток, пришедший после нашей вставки; иначе кнопка Copy у последнего ответа.
    function hxStreamReply() {
      for (let i = CAPS.length - 1; i >= 0; i--) {
        const c = CAPS[i];
        if (c.id <= hxLastCap || !c.done || c.t0 + 1000 < hxSentAt) continue;
        if ((c.text || '').trim()) return c;
      }
      return null;
    }
    async function hxExact() {
      const c = hxStreamReply();
      if (c) return {text: c.text, cap: c, how: `поток #${c.id}`};
      const el = lastOfSel(SELX.assistant);
      const raw = el && await viaCopy(copyBtnFor(el));
      if (raw) return {text: raw, cap: null, how: 'кнопка Copy сайта'};
      return null;
    }
    async function hxCall(op, extra) {
      const r = await request('hx', '', hxSay, {hx: Object.assign({op, sid: hx.session, contract: hx.contract}, extra || {})});
      if (!r.ok) throw new Error(r.error);
      return r.result.hx || {};
    }
    async function hxNew() {
      if (!hx.session) return hxSay('впиши имя сессии');
      let goal = readInput().trim();
      if (/^\[HARNESS RESUME PACK\]/.test(goal)) goal = '';
      if (goal) hxOurs.add(hhash(hnorm(goal)));
      try {
        const r = await hxCall('new', {goal});
        hxPaste(r.pack, false);
        hxLastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0;
        hxSay('стартовый текст в поле ввода: отправь его в НОВОМ чате');
      } catch (e) { hxSay('💥 ' + e.message); }
    }
    async function hxResume() {
      try { const r = await hxCall('resume'); hxPaste(r.pack, false); hxSay('текст для продолжения в поле ввода: отправь его в НОВОМ чате'); } catch (e) { hxSay('💥 ' + e.message); }
    }
    async function hxStep(auto) {
      if (hxBusy) return;
      if (!hx.session) return hxSay('впиши имя сессии');
      hxBusy = true;
      try {
        const ex = await hxExact();
        if (!ex) { hxSay('нет точного текста ответа (ни потока, ни кнопки Copy): разметку экрана hx не берёт'); if (auto) hxLoop = false; return; }
        if (ex.cap) hxLastCap = ex.cap.id;
        hxSay(`шаг: ответ из ${ex.how}, ${ex.text.length} симв.…`);
        const r = await hxCall('step', {reply: ex.text});
        hxLastObs = r.observation || '';
        if (r.kind === 'ran' || r.kind === 'rejected' || r.kind === 'duplicate') {
          hxPaste(r.observation, hx.send);
          hxSteps++;
          hxSay(r.kind === 'ran' ? `exit ${r.exit_code}${hx.send ? ', результат отправлен' : ', результат в поле ввода: отправь'}` : r.kind === 'duplicate' ? 'этот ответ уже был: результат из БД' : 'отказ по контракту: пояснение в поле ввода');
          if (auto && hxSteps >= HX_MAX_STEPS) { hxLoop = false; hxSay(`петля: ${HX_MAX_STEPS} шагов подряд, остановлена`); }
        } else if (r.kind === 'done') {
          hxSteps = 0; hxSay('DONE: задача закрыта, петля ждёт следующую цель');
        } else if (r.kind === 'talk') {
          hxSteps = 0; hxSay('модель спрашивает тебя: ответь в чате');
        } else if (r.kind === 'limit') {
          if (r.step_id != null && r.observation) hxPaste(r.observation, false);
          hxLimit = true; hxLoop = false;
          hxSay('лимит шагов hx: результат в поле ввода, «дальше» снимает лимит и отправляет');
        } else if (r.kind === 'killed') {
          hxLoop = false; hxSay('шаг остановлен по таймауту, машина перезапущена: переменные ядра потеряны');
        } else hxSay('ответ машины: ' + JSON.stringify(r).slice(0, 200));
      } catch (e) { hxLoop = false; hxSay('💥 ' + e.message); } finally { hxBusy = false; }
    }
    async function hxGoOn() {
      try { await hxCall('go_on'); hxLimit = null; const el = inputBox(); if (el && readInput().trim()) pressSend(el); hxSentAt = Date.now(); hxSay('лимит снят, отправлено'); } catch (e) { hxSay('💥 ' + e.message); }
    }
    // Без опроса: проверка идёт после изменений страницы (не чаще раза в 1,5 с) и когда поток ответа закончился,
    // и только если в этой вкладке выбрана сессия hx. Отпечаток — по textContent (innerText заставляет браузер
    // пересчитывать раскладку); видимый текст берётся, только когда отпечаток изменился.
    let hxSeen = '', hxStepped = '', hxUserTc = '', hxTimer = null;
    function hxKick(ms) {
      if (!hx.session || hxTimer) return;
      hxTimer = setTimeout(() => { hxTimer = null; try { hxTick(); } catch (e) { L('hx: ' + e); } }, ms == null ? 1500 : ms);
    }
    function hxTick() {
      if (!hx.session) return;
      const u = lastOfSel(SELX.user);                // сообщения человека — в журнал сессии, как в hx (/user)
      const utc = u ? hhash(u.textContent || '') : '';
      if (u && utc !== hxUserTc) {
        hxUserTc = utc;
        const t = vis(u).trim(), h = hhash(hnorm(t));
        if (t && h !== hxLastUser) {
          hxLastUser = h; GM_setValue('tos.hx.user.' + location.host, h);
          hxSteps = 0;
          if (!hxOurs.has(h) && !HARNESS_TEXT.test(t)) hxCall('user', {text: t}).catch((e) => hxSay('сообщение не записано: ' + e.message));
        }
      }
      if (!hxLoop || hxBusy) return;
      if (hxStreamReply()) { hxStep(true); return; }       // поток ответа завершён — шаг
      if (CAPS.length) return;                          // на сайте есть потоки: ждём поток, а не разметку
      const el = lastOfSel(SELX.assistant);
      const now = el ? hhash(el.textContent || '') : '';
      if (!now || generating()) { hxSeen = ''; if (now) hxKick(); return; }
      if (now !== hxSeen) { hxSeen = now; hxKick(2000); return; }   // ответ мог ещё расти: проверить ещё раз
      if (now !== hxStepped) { hxStepped = now; hxStep(true); }    // 2 с без изменений — шаг
    }
    function hxPanel(box) {
      if (!box.firstChild) {
        box.innerHTML = `<div><input class="ses" placeholder="имя сессии" size="14"> <button class="new" title="цель = текст в поле ввода чата (пусто: модель спросит); стартовый текст вставится в поле ввода">New</button>
          <button class="stp" title="выполнить последний ответ модели">▶ Step</button> <button class="res" title="текст для продолжения в новом чате">Resume</button>
          <label><input type="checkbox" class="lp"> loop</label> <label><input type="checkbox" class="snd"> send</label>
          <button class="go" hidden>дальше</button></div><div class="st"></div><pre class="obs"></pre>`;
        const $ = (c) => box.querySelector(c);
        $('.ses').value = hx.session;
        $('.ses').onchange = () => { hx.session = $('.ses').value.trim(); saveHx(); hxLastUser = GM_getValue('tos.hx.user.' + location.host, ''); };
        $('.snd').checked = hx.send;
        $('.snd').onchange = () => { hx.send = $('.snd').checked; saveHx(); };
        $('.lp').onchange = () => { hxLoop = $('.lp').checked; hxSteps = 0; hxSay(hxLoop ? 'петля: жду ответ модели' : 'петля выключена'); if (hxLoop) { hxStepped = hxSeen = ''; hxKick(0); } };
        $('.new').onclick = () => hxNew(); $('.stp').onclick = () => hxStep(false); $('.res').onclick = () => hxResume(); $('.go').onclick = () => hxGoOn();
      }
      const $ = (c) => box.querySelector(c);
      if ($('.lp').checked !== hxLoop) $('.lp').checked = hxLoop;
      $('.go').hidden = !hxLimit;
      $('.st').textContent = `${hx.session ? 'сессия ' + hx.session + ' · ' : ''}${hxStatus}`;
      $('.obs').textContent = hxLastObs ? cut(hxLastObs, 1500) : '';
    }

    // ---------- вкладка «сайт»: свои селекторы для этого сайта ----------
    // Для каждого элемента: поле с CSS-селектором, «выбрать» (следующий клик по странице указывает элемент,
    // клик не доходит до сайта; Esc — отмена), «проверить» (сколько нашлось + подсветка). Пусто = общее правило.
    let picking = null;
    const cssEsc = (x) => (typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(x) : String(x).replace(/[^\w-]/g, (c) => '\\' + c));
    function cssOf(el, k) {
      if (k === 'send') el = el.closest('button,[role=button]') || el;
      if (k === 'input') el = el.closest('textarea,[contenteditable="true"],input') || el;
      const tag = el.tagName.toLowerCase();
      const okCls = (c) => /^[A-Za-z_-][\w-]*$/.test(c) && !/\d{3,}/.test(c) && c.length < 40;
      const cls = Array.from(el.classList).filter(okCls).slice(0, 3);
      const attr = (names) => { for (const n of names) { const v = el.getAttribute(n); if (v && v.length < 40) return `${tag}[${n}="${v.replace(/"/g, '\\"')}"]`; } return null; };
      if ((k === 'input' || k === 'send') && el.id && !/\d{3,}/.test(el.id)) return '#' + cssEsc(el.id);
      return attr(['data-testid', 'data-message-author-role', 'data-role', 'aria-label', 'name']) ||
        (cls.length ? tag + '.' + cls.map(cssEsc).join('.') : null) || attr(['role', 'type']) || tag;
    }
    function pickEl(k, done) {
      if (picking) picking.stop();
      let hov = null;
      const over = (e) => { if (isOurs(e.target)) return; unmark(); hov = e.target; mark(hov, '#a0a', 'клик — ' + SEL_NAMES[k]); };
      const click = (e) => {
        if (isOurs(e.target)) return;
        e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
        stop(); done(cssOf(e.target, k));
      };
      const key = (e) => { if (e.key === 'Escape') { stop(); done(null); } };
      const stop = () => { document.removeEventListener('mouseover', over, true); document.removeEventListener('click', click, true); document.removeEventListener('keydown', key, true); unmark(); picking = null; };
      document.addEventListener('mouseover', over, true); document.addEventListener('click', click, true); document.addEventListener('keydown', key, true);
      picking = {stop};
    }
    function sitePanel(box) {
      if (!box.firstChild) {
        box.innerHTML = `<div class="muted">Свои селекторы для ${location.host}. Пусто — общее правило. «выбрать» — потом кликни элемент на странице.</div>` +
          Object.keys(SEL_NAMES).map((k) => `<div style="margin:3px 0"><b>${SEL_NAMES[k]}</b><br><input data-k="${k}" style="width:62%" placeholder="${(SELX_GEN[k] || 'эвристика возле поля ввода').replace(/"/g, '&quot;').slice(0, 60)}"> <button data-pick="${k}">выбрать</button> <button data-test="${k}">проверить</button> <span data-st="${k}"></span></div>`).join('') +
          `<div><button class="sv">сохранить</button> <button class="rs">сбросить всё</button> <span class="ss"></span></div>`;
        const $ = (c) => box.querySelector(c);
        const inp = (k) => box.querySelector(`input[data-k="${k}"]`), st = (k, t) => { box.querySelector(`[data-st="${k}"]`).textContent = t; };
        for (const k of Object.keys(SEL_NAMES)) {
          inp(k).value = selSite[k] || '';
          box.querySelector(`[data-pick="${k}"]`).onclick = () => { st(k, 'кликни элемент на странице (Esc — отмена)…'); pickEl(k, (css) => { if (css) { inp(k).value = css; test(k); } else st(k, 'отменено'); }); };
          box.querySelector(`[data-test="${k}"]`).onclick = () => test(k);
        }
        function test(k) {
          const s = inp(k).value.trim() || sel(k);
          if (!s) return st(k, 'эвристика: ' + (k === 'send' && inputBox() && sendBtn(inputBox()) ? 'нашлась' : 'не нашлась'));
          if (badSel(s)) return st(k, 'неверный селектор');
          const n = qsa(s); unmark(); n.slice(-20).forEach((e, i) => mark(e, '#a0a', `${SEL_NAMES[k]} ${i + 1}`)); setTimeout(unmark, 6000);
          st(k, `найдено ${n.length}`);
        }
        $('.sv').onclick = () => {
          const v = {}; let bad = '';
          for (const k of Object.keys(SEL_NAMES)) { const x = inp(k).value.trim(); if (x) { if (badSel(x)) bad += ' ' + SEL_NAMES[k]; else v[k] = x; } }
          if (bad) return ($('.ss').textContent = 'неверный селектор:' + bad);
          selSite = v; GM_setValue(SELK, v); $('.ss').textContent = 'сохранено для ' + location.host; L('селекторы сайта: ' + JSON.stringify(v));
        };
        $('.rs').onclick = () => { selSite = {}; GM_setValue(SELK, {}); for (const k of Object.keys(SEL_NAMES)) inp(k).value = ''; $('.ss').textContent = 'сброшено: общие правила'; };
      }
    }

    // ---------- вкладка «машина»: состояние, /home (IndexedDB этого сайта), загрузка, zip, консоль ----------
    let mFilesAt = 0;
    async function mFiles(box) {
      const r = await kCall({k: 'ls'});
      const f = r.files || [];
      box.querySelector('.files').textContent = f.length ? f.map(([p, n]) => `${p}  (${n} б)`).join('\n') : '(пусто)';
      mFilesAt = Date.now();
    }
    async function mPut(box, list) {
      const files = [];
      for (const f of list) files.push({path: f.webkitRelativePath || f.name, data: await f.arrayBuffer()});
      const r = await kCall({k: 'put', files}, files.map((f) => f.data));
      box.querySelector('.ms').textContent = r.k === 'done' ? `загружено файлов: ${r.count}` : 'ошибка: ' + r.error;
      mFiles(box);
    }
    function mPanel(box) {
      if (!box.firstChild) {
        box.innerHTML = `<div class="ms0"></div><div class="ms1"></div><b>Pyodide</b>
          <div><button class="up">запустить</button> <button class="rs" title="остановить воркер и поднять заново (переменные ядра пропадут, /home останется)">перезапустить</button>
          <button class="ls">обновить список</button> <button class="dz">выгрузить /home в zip</button></div>
          <div>загрузить: <label>файлы <input type="file" class="uf" multiple></label> <label>папку <input type="file" class="ud" webkitdirectory multiple></label> <label>zip <input type="file" class="uz" accept=".zip"></label></div>
          <pre class="files">(список появится после запуска)</pre>
          <div><textarea class="code" rows="3" style="width:100%;box-sizing:border-box">import sys, os
print(sys.version)
os.listdir('.')</textarea><button class="run">выполнить в Pyodide</button></div><pre class="out"></pre><div class="ms"></div>
          <div class="vos"><b>vos.js</b><br><input class="sh" style="width:70%" value="tcc hello.c -o hello && ./hello" placeholder="команда sh (машина vos.js)"> <button class="shr">выполнить в sh</button>
          <textarea class="vpy" rows="3" style="width:100%;box-sizing:border-box">import sys
print(sys.version)
sh("ls -l")</textarea><button class="vpr">выполнить в Python vos.js</button></div><pre class="vfs" style="color:#e0a040;white-space:pre-wrap"></pre><button class="vfc" hidden>понятно, убрать предупреждения</button><pre class="sho"></pre>`;
        const $ = (c) => box.querySelector(c), say = (t) => { $('.ms').textContent = (/^💥/.test(t) ? 'Pyodide: ' : '') + t; };
        $('.up').onclick = () => kStart().then(() => mFiles(box)).catch((e) => say('💥 ' + e.message));
        $('.rs').onclick = () => { if (K.w) K.w.terminate(); K.w = null; K.ready = null; for (const [id, cb] of K.waiting) cb({k: 'fail', id, error: 'перезапуск'}); K.waiting.clear(); kStart().then(() => mFiles(box)).catch((e) => say('💥 ' + e.message)); };
        $('.ls').onclick = () => mFiles(box).catch((e) => say('💥 ' + e.message));
        $('.uf').onchange = (e) => mPut(box, e.target.files);
        $('.ud').onchange = (e) => mPut(box, e.target.files);
        $('.uz').onchange = async (e) => {
          const f = e.target.files[0]; if (!f) return;
          const data = await f.arrayBuffer();
          const r = await kCall({k: 'unzip', data}, [data]);
          say(r.k === 'done' ? `распаковано записей: ${r.count}` : 'ошибка zip: ' + r.error); mFiles(box);
        };
        $('.dz').onclick = async () => {
          const r = await kCall({k: 'zip'});
          if (r.k !== 'done') return say('ошибка zip: ' + r.error);
          const a = document.createElement('a');
          a.href = URL.createObjectURL(new Blob([r.data], {type: 'application/zip'}));
          a.download = `tamperos-home-${location.host}-${new Date().toISOString().slice(0, 10)}.zip`;
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 10000);
          say(`zip: ${r.data.byteLength} байт`);
        };
        $('.shr').onclick = async () => {
          $('.sho').textContent = 'выполняю… (первый раз vos.js качает BusyBox и tcc)';
          if (!V.on) { $('.sho').textContent = 'машина vos.js выключена: меню «ТамперОС: машина vos.js…»'; return; }
          await vCall({k: 'write', path: 'hello.c', data: new TextEncoder().encode('#include <stdio.h>\nint main(void) { printf("Hello from tcc in this page\\n"); return 0; }\n').buffer}).catch(() => {});
          const r = await MACH.cmd($('.sh').value);
          $('.sho').textContent = r.ok ? `${r.out}${r.err ? '[stderr]\n' + r.err : ''}[код ${r.code}, ${r.ms} мс]` : 'vos.js: 💥 ' + r.error;
        };
        $('.vpr').onclick = async () => {
          if (!V.on) { $('.sho').textContent = 'машина vos.js выключена: меню «ТамперОС: машина vos.js…»'; return; }
          $('.sho').textContent = 'выполняю… (первый раз vos.js качает Python, около 9 МБ)';
          const r = await MACH.vos.cell($('.vpy').value);
          $('.sho').textContent = r.error ? 'vos.js: 💥 ' + r.error : `${r.out}${r.err ? '[stderr]\n' + r.err : ''}${r.value != null ? '→ ' + r.value + '\n' : ''}[${r.done}, ${r.ms} мс]`;
        };
        $('.vfc').onclick = () => { V.files.conflicts = []; wantRender(); };
        $('.run').onclick = async () => {
          const r = await kCall({k: 'py', code: $('.code').value});
          $('.out').textContent = r.k === 'done' ? (r.out + (r.value ? '→ ' + r.value : '')) : r.k === 'killed' ? '⏱ остановлено' : 'Pyodide: 💥 ' + r.error;
          mFiles(box);
        };
      }
      box.querySelector('.ms0').textContent = `машина Pyodide (кнопки ▶ и петля): ${K.state}${K.info.version ? ' · Pyodide ' + K.info.version : ''} · /home хранится в IndexedDB сайта ${location.host}`;
      box.querySelector('.ms1').textContent = `машина vos.js (sh, tcc): ${V.on ? V.state + (V.state === 'готова' ? ' · её /home тоже в IndexedDB сайта (отдельно от Pyodide)' : '') : 'выключена (меню)'}`;
      box.querySelector('.vos').hidden = box.querySelector('.sho').hidden = !V.on;
      { const t = V.on ? vFilesText() : ''; box.querySelector('.vfs').textContent = t; box.querySelector('.vfs').hidden = !t; box.querySelector('.vfc').hidden = !V.files.conflicts.length; }
      if (K.w && K.state === 'готова' && Date.now() - mFilesAt > 3000) mFiles(box).catch(() => {});
    }

    // ---------- журнал сессий ТВП-петли (как сессии hx): IndexedDB этого сайта, база tamperos, хранилище sessions ----------
    // Сессия пишется по ходу каждого шага и переживает F5 и новый чат. События: sent (что харнес отдал в поле ввода),
    // reply (полный ответ модели: из потока, кнопки Copy или экрана), run (документ, отчёт «копировать всё»), note.
    const SDB = {db: null};
    function sdb() {
      if (SDB.db) return SDB.db;
      SDB.db = new Promise((res, rej) => {
        let rq; try { rq = indexedDB.open('tamperos', 1); } catch (e) { return rej(e); }
        rq.onupgradeneeded = () => { const d = rq.result; if (!d.objectStoreNames.contains('sessions')) d.createObjectStore('sessions', {keyPath: 'id'}); };
        rq.onsuccess = () => res(rq.result); rq.onerror = () => rej(rq.error);
      });
      SDB.db.catch((e) => { L('журнал сессий: IndexedDB недоступна: ' + e); SDB.db = null; });
      return SDB.db;
    }
    async function sPut(s) {
      try {
        const d = await sdb();
        await new Promise((res, rej) => { const tx = d.transaction('sessions', 'readwrite'); tx.objectStore('sessions').put(s); tx.oncomplete = res; tx.onerror = () => rej(tx.error); });
      } catch (e) { L('журнал сессий: не записался: ' + e); }
    }
    async function sAll() {
      try {
        const d = await sdb();
        return await new Promise((res, rej) => { const rq = d.transaction('sessions').objectStore('sessions').getAll(); rq.onsuccess = () => res(rq.result || []); rq.onerror = () => rej(rq.error); });
      } catch (e) { return []; }
    }
    let sess = null;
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
      sess.updated = new Date().toISOString(); sess.steps = tl.total || 0;
      sPut(sess); wantRender();
    }
    function sStatus(st) { if (!sess) return; sess.status = st; sLog('note', {text: st}); }
    const FENCE = '~~~~~~';
    function sMd(s) {
      const out = [`# Сессия ТВП ${s.id}`, '', `- сайт: ${s.url}`, `- цель: ${s.goal || '—'}`, `- начало: ${s.started}`, `- шагов: ${s.steps}`, `- статус: ${s.status}`, ''];
      let step = 0;
      for (const e of s.events) {
        const tm = e.t.slice(11, 19);
        if (e.kind === 'sent') out.push(`## → харнес отправил модели (${e.what || 'сообщение'}) · ${tm}`, FENCE, e.text, FENCE, '');
        else if (e.kind === 'reply') out.push(`## ← ответ модели (${e.how}) · ${tm}`, FENCE, e.text, FENCE, '');
        else if (e.kind === 'run') { step++; out.push(`## ⚙ прогон шага ${step}: ${e.total} · ${tm}${e.sent ? ' · отправлен модели' : ' · остался в поле ввода'}`, FENCE, e.report, FENCE, ''); }
        else if (e.kind === 'human') out.push(`## ✋ человек написал в чат (новый сегмент сессии) · ${tm}`, FENCE, e.text, FENCE, '');
        else if (e.kind === 'note') out.push(`> ${tm} ${e.text}`, '');
      }
      return out.join('\n');
    }
    const sJsonl = (s) => s.events.map((e) => JSON.stringify(Object.assign({session: s.id}, e))).join('\n') + '\n';
    function sDownload(name, text, type) {
      const a = document.createElement('a');
      a.href = URL.createObjectURL(new Blob([text], {type}));
      a.download = name; document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    }
    // Resume: стартовый промпт с той же целью + что уже сделано (последние результаты и ответ), в НОВОМ чате.
    function sResumeText(s) {
      const runs = s.events.filter((e) => e.kind === 'run').slice(-2);
      const last = s.events.filter((e) => e.kind === 'reply').slice(-1)[0];
      return TL_PROMPT(s.goal) + `\n\nПРОДОЛЖЕНИЕ сессии ${s.id}: в прошлом чате было ${s.steps} шагов.` +
        (runs.length ? '\nПоследние результаты машины:\n' + runs.map((r) => cut(r.report, 1500)).join('\n---\n') : '') +
        (last ? '\nТвой последний ответ там:\n' + cut(last.text, 1500) : '') + '\nПродолжай с того места.';
    }
    function sessPanel(box) {
      if (!box.firstChild) {
        box.innerHTML = `<div><button class="rf">обновить</button> <span class="muted">сессии ТВП-петли на ${location.host} (IndexedDB сайта)</span></div><div class="ls"></div><div class="cst muted"></div><pre class="view" style="max-height:40vh;overflow:auto"></pre>`;
        box.querySelector('.rf').onclick = () => { box.querySelector('.ls').textContent = ''; sessPanel(box); };
      }
      const ls = box.querySelector('.ls');
      if (ls.dataset.at && Date.now() - ls.dataset.at < 3000) return;
      ls.dataset.at = Date.now();
      sAll().then((all) => {
        all.sort((a, b) => (a.started < b.started ? 1 : -1));
        ls.textContent = all.length ? '' : 'сессий пока нет: «Начать» во вкладке «ТВП-петля» создаёт сессию';
        for (const s of all.slice(0, 30)) {
          const it = document.createElement('div'); it.className = 'it';
          it.innerHTML = `<div class="h"></div><button data-a="v">смотреть</button> <button data-a="c">скопировать</button> <button data-a="md">.md</button> <button data-a="j">.jsonl</button> <button data-a="r" title="стартовый промпт с той же целью и итогом прошлых шагов — вставляется в поле ввода нового чата">Resume</button>`;
          it.querySelector('.h').textContent = `${s.id}${sess && sess.id === s.id ? ' (текущая)' : ''} · шагов ${s.steps} · ${s.status} · ${cut(s.goal || '—', 80)}`;
          it.querySelector('[data-a="v"]').onclick = () => { box.querySelector('.view').textContent = sMd(s); };
          it.querySelector('[data-a="c"]').onclick = () => { const v = box.querySelector('.view'); v.textContent = sMd(s); copyNow(v.textContent, (x) => { box.querySelector('.cst').textContent = `${s.id}: ${x}`; }, v); };
          it.querySelector('[data-a="md"]').onclick = () => sDownload(`tamperos-session-${s.id}.md`, sMd(s), 'text/markdown');
          it.querySelector('[data-a="j"]').onclick = () => sDownload(`tamperos-session-${s.id}.jsonl`, sJsonl(s), 'application/x-ndjson');
          it.querySelector('[data-a="r"]').onclick = () => {
            sess = s; tl.goal = s.goal; saveTl();
            if (tlPaste(sResumeText(s), false)) { sLog('sent', {what: 'Resume в новом чате', text: sResumeText(s)}); tlFresh(); tl.userH = userH(); tlSay('Resume в поле ввода: отправь его в НОВОМ чате, петля продолжит эту сессию'); }
          };
          ls.appendChild(it);
        }
      });
    }

    // ---------- ТВП-петля: харнесс как hx, но язык вычислений — ТВП ----------
    // «Начать»: стартовый промпт (формат ТВП + правила + цель) в поле ввода и отправка. Дальше по кругу:
    // ответ модели (из перехваченного потока, иначе кнопка Copy сайта, иначе разметка экрана) → документ ТВП →
    // прогон на машине → отчёт «копировать всё» в поле ввода → отправка. Логика — как у моста hx 0.1.25 (см. README,
    // «0.4.8: петля как у hx»): TLC.max автошагов подряд → пауза TLC.pause с и дальше сама; TLC.goalMax шагов на цель
    // без твоего слова → ждёт тебя; твоё сообщение в чате сбрасывает счёт; повтор документа не гоняется; Esc — стоп.
    // Отличия от hx по слову Владимира: ручная отправка шагов не считает; без документа петля молчит, напоминание —
    // только заготовкой у поля ввода.
    // Стартовый промпт — черновик (пример внутри прогнан раннером: 3/3); формулировку утверждает Владимир.
    const TL_PROMPT = (goal) => `Ты подключена к реальной машине. Документы ТВП, которые ты пишешь, по-настоящему выполняются, результат приходит тебе следующим сообщением как есть.

ФОРМАТ ТВП (строго, свой не изобретай):
- Весь документ оформляй одним блоком кода.
- !init: ключ=значение через запятую, только в начале. Пример: !init: TIMEOUT=5
- !def имя(аргументы) — без двоеточия в конце, тело с отступом на следующих строках. Сюда выноси import, try/except и всё многострочное. Пустых строк внутри тела не оставляй: это ошибка разбора.
- !table: имя — перед каждой таблицей.
- Таблица markdown. Слот — ячейка с кодом в обратных кавычках:
  \`!выражение\` — вычисление, результат сохраняется как prep__<таблица>__<номер> (номер считается с 1 по успешным вычислениям);
  \`!?выражение\` — проверка, должна вернуть True.
- В слоте одно выражение, без return и import. Символ | внутри слота пиши как \\| (голый | разрезает ячейку — это ошибка разбора).
- prep__… и переменные видны только в своей таблице. В другую таблицу передавай через journal: \`!journal["сумма"] = prep__demo__1\`, там читай journal["сумма"].
- print в отчёт не попадает: пусть слот вернёт значение.
- Можно ждать промисы браузера: \`!def async имя(аргументы)\` и await в слотах, например \`!(await js.fetch(url)).status\`.

ПРИМЕР (рабочий):
!init: TIMEOUT=5
!def two()
    return 1 + 1
!def try_sh()
    import subprocess
    try:
        return subprocess.run(["sh", "-c", "echo hi"], capture_output=True, text=True).stdout
    except Exception as e:
        return type(e).__name__ + ": " + str(e)
!table: demo
| что | слот |
|---|---|
| вычисление | \`!two()\` |
| проверка | \`!?prep__demo__1 == 2\` |
| шелл | \`!try_sh()\` |

ПРАВИЛА:
1. Не выдумывай результаты. Не знаешь — проверь слотом.
2. Один ответ — один документ. Перед ним одна строка: что проверяешь и гипотеза.
3. Пришли провалы — сначала разберись почему, потом чини. Тот же документ не повторяй.
4. Когда цель достигнута — напиши DONE и итог списком, без документа.

ЦЕЛЬ: ${goal || 'спроси меня, какая цель.'}`;
    const TLK = 'tos.tl.' + location.host;
    // max: шагов подряд с автоотправкой до паузы (у hx — bridge max_steps 15, меняется в меню); pause: пауза, после
    // которой петля идёт сама (hx PAUSE_WAIT); goalMax: шагов на цель без слова человека (hx max_steps сервера, 70).
    const TLC = {max: GM_getValue('tos.maxsteps', 15), goalMax: 70, pause: 30, empty: [10, 30, 60, 120, 300]};
    const tl = Object.assign({goal: '', send: true, mode: 'attach'}, GM_getValue(TLK, {}), {on: false, busy: false, steps: 0, goalSteps: 0, hist: [], loops: 0, empty: 0, hold: null, sentAt: 0, lastCap: 0, status: 'не запущена', last: '', limit: false, seen: '', stepped: '', timer: null, userH: '', humanAt: 0});
    GM_registerMenuCommand('ТамперОС: максимум автошагов петли…', () => {
      const n = parseInt(prompt('Сколько шагов подряд петля отправляет сама до паузы:', String(TLC.max)), 10);
      if (n > 0) { TLC.max = n; GM_setValue('tos.maxsteps', n); wantRender(); }
    });
    // Что петля сама положила в поле ввода (как ours у hx): такое сообщение в чате — не слово человека.
    // Сравнение по буквам и цифрам: сайт рисует наш текст по-своему (markdown, «показать ещё»).
    const tlKey = (t) => String(t || '').replace(/[^\p{L}\p{N}]+/gu, '').toLowerCase();
    const tlOurs = [];
    function tlIsOurs(t) {
      const u = tlKey(t);
      if (!u) return true;
      return tlOurs.some((k) => {
        if (k === u) return true;
        const m = Math.min(k.length, u.length);
        if (m >= 200) return u.includes(k.slice(0, 200)) || k.includes(u.slice(0, 200));
        return m >= 8 && (u.includes(k) || k.includes(u)) && m / Math.max(k.length, u.length) > 0.5;
      });
    }
    const userH = () => { const u = lastOfSel(SELX.user); return u ? hhash(vis(u).trim()) : ''; };
    // Сообщение человека (последнее сообщение пользователя сменилось и это не наш текст): как /user у hx —
    // счёт шагов с нуля, повторы забыты, пауза снята, в журнал.
    function tlHuman() {
      const u = lastOfSel(SELX.user);
      if (!u) return false;
      const t = vis(u).trim(), h = hhash(t);
      if (!t || h === tl.userH) return false;
      tl.userH = h;
      if (tlIsOurs(t)) return false;
      tl.steps = tl.goalSteps = tl.loops = tl.empty = 0; tl.hist = []; tl.humanAt = Date.now();
      tlDropHold(); chipHide();
      sLog('human', {text: t});
      return true;
    }
    // Пауза с отсчётом (holdLoop у hx): по истечении — action; «дальше» — сразу; твоё сообщение — снимает.
    function tlHold(why, sec, action) {
      tlDropHold();
      const h = tl.hold = {why, action, until: Date.now() + sec * 1000};
      h.timer = setTimeout(() => { if (tl.hold === h) tlGoNow(); }, sec * 1000);
      h.tick = setInterval(() => wantRender(), 1000);
      tlSay(why);
    }
    function tlDropHold() { const h = tl.hold; if (!h) return; clearTimeout(h.timer); clearInterval(h.tick); tl.hold = null; wantRender(); }
    function tlGoNow() { const h = tl.hold; tlDropHold(); if (h && h.action) h.action(); }
    // Заготовка у поля ввода: петля сама в чат не пишет, когда модель ответила без документа (это может быть твой
    // обычный разговор с моделью). Нажмёшь — текст в поле (и отправка, если «отправлять сам»); отправишь что-то сам — исчезнет.
    let chip = null;
    function chipHide() { if (chip) { chip.host.remove(); window.removeEventListener('resize', chip.place); chip = null; } }
    // action: что сделать по нажатию; sticky: плашку не убирает начало нового запроса к модели (её убирает своё действие).
    function chipShow(label, text, what, action, sticky) {
      chipHide();
      const el = inputBox(); if (!el) return;
      const host = document.createElement('div'); host.className = 'tos-box tos-chip';
      const sh = host.attachShadow ? host.attachShadow({mode: 'open'}) : host;
      sh.innerHTML = `<style>button{font:12px system-ui,sans-serif;background:#313244;color:#cdd6f4;border:1px solid #585b70;border-radius:12px;padding:3px 10px;cursor:pointer;opacity:.92}span{cursor:pointer;color:#a6adc8;margin-left:6px;font:12px system-ui}</style><button></button><span title="убрать">✕</span>`;
      sh.querySelector('button').textContent = label;
      const place = () => { const r = el.getBoundingClientRect(); Object.assign(host.style, {position: 'fixed', zIndex: 2147483646, left: Math.max(4, r.left) + 'px', top: Math.max(4, r.top - 30) + 'px'}); };
      place(); window.addEventListener('resize', place);
      sh.querySelector('button').onclick = action ? () => action() : () => {
        chipHide();
        if (tl.mode === 'attach') { tlArm(text, what); return; }
        if (tl.on) { tl.wait = false; tl.seen = tl.stepped = ''; }
        if (tlPaste(text, tl.send)) { sLog('sent', {what, text}); tlSay(tl.send ? 'заготовка отправлена, жду ответ' : 'заготовка в поле ввода: отправь'); }
      };
      sh.querySelector('span').onclick = () => { chipHide(); if (sticky && tl.pending) { tl.pending = ''; markDrop(); sLog('note', {text: 'результат машины снят тобой, не отправлен'}); tlSay('результат машины снят, не уйдёт'); } };
      document.body.appendChild(host);
      chip = {host, place, sticky: !!sticky};
    }
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && tl.on && !picking) tlStop('остановлена (Esc)'); }, true);
    const saveTl = () => GM_setValue(TLK, {goal: tl.goal, send: tl.send, mode: tl.mode});
    // ---- режим «подставка» (tos3, эксперимент по образцу tos2): петля сама ничего не отправляет ----
    // Ответ с документом машина гоняет сама, результат ждёт (tl.pending). Когда ты отправляешь сообщение (Enter в поле
    // или кнопка сайта), харнес перехватывает отправку и отправляет одним сообщением: [стартовый промпт, если включил
    // «Начать» и он ещё не ушёл] + [результат машины] + твой текст. Пустое поле и готовый результат: плашка «отправить
    // результат» над полем. Ничего не уходит без твоего нажатия — капче нечему срабатывать.
    function tlArm(text, what) { tl.pending = (tl.pending ? tl.pending + '\n\n' : '') + text; tl.pendingWhat = what; tl.markPlaced = false; markPlace(); tlBadge(); tlSay(`${what}: уйдёт вместе с твоим следующим сообщением`); }
    // Метка в пустом поле (его мысль: «отблочить кнопку чтобы было что отправить»): сайт сам включает кнопку «отправить»,
    // disabled руками не снимается. На касании метка меняется на полный результат, твой текст вокруг неё идёт после.
    // Стёр метку — к этому сообщению результат не добавляется; метку вернёт плашка или следующий результат.
    const MARK = '📎 результат машины';
    function markPlace(force) {
      const el = inputBox(); if (!el || !tl.pending || tl.preamble) return;
      const v = fieldRead(el);
      if (v.includes(MARK)) { tl.markPlaced = true; return; }
      if (v.trim() && !force) return;                 // там твой текст без метки: результат добавится на касании
      fieldWrite(el, v.trim() ? MARK + ' ' + v : MARK); tl.markPlaced = true;
    }
    function markDrop() { const el = inputBox(); if (el && fieldRead(el).includes(MARK)) fieldWrite(el, fieldRead(el).split(MARK).join('').trim()); tl.markPlaced = false; }
    // добавить ли результат машины к этому тексту поля
    const withResult = (user) => !!tl.pending && (user.includes(MARK) || !tl.markPlaced);
    function tlBadge() {
      if (!tl.pending && !tl.preamble) { if (chip && chip.sticky) chipHide(); return; }
      const label = tl.preamble ? '📎 стартовый промпт уйдёт с твоим первым сообщением' : '📎 результат машины уйдёт с твоим сообщением · положить в поле';
      chipShow(label, '', '', () => { if (!tl.preamble) tlPutPending(); }, true);
    }
    function tlCompose(user) {
      const u = user.split(MARK).join(' ').replace(/[ \t]+\n/g, '\n').trim(), parts = [];
      if (tl.preamble) parts.push(TL_PROMPT(u || tl.goal || ''));
      if (withResult(user)) parts.push(tl.pending);
      if (u && !tl.preamble) parts.push(u);
      return eol(parts.join('\n\n'));       // textarea отдаёт \r\n и \r как \n: иначе своё не узнать в поле
    }
    const eol = (x) => x.replace(/\r\n?/g, '\n');
    const needStage = (user) => tl.preamble ? !!user.split(MARK).join('').trim() : withResult(user);
    // ---- отправка в «подставке» (0.5.9, мысль Владимира: «остановить отправку а шпарить поверх нее») ----
    // Скрипт сам ничего не нажимает. На касании твоей кнопки «отправить» (pointerdown, раньше click) или на твоём Enter
    // он дописывает в поле стартовый промпт и/или результат машины, а отправляет сайт по твоему настоящему нажатию
    // (click с isTrusted). На экране, в запросе и в истории чата один и тот же текст; запрос к серверу не переписывается.
    // Касание отменено (палец ушёл, click не пришёл) — в поле снова твой текст, результат ждёт дальше.
    let stg = null, stgTimer = null, busyTapAt = 0;   // stg: {text, user, wasPre, el, h, chip}
    const fieldRead = (el) => (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT' ? el.value : vis(el));
    // Без focus(): на айфоне он поднял бы клавиатуру, кнопка уехала бы из-под пальца и click промахнулся бы.
    function fieldWrite(el, text) {
      if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, text);
        el.dispatchEvent(new Event('input', {bubbles: true}));
      } else { el.textContent = text; el.dispatchEvent(new Event('input', {bubbles: true})); }
    }
    function stageSend(el, user, chip) {
      const text = tlCompose(user);
      if (!text) return null;
      // Поле не растёт до click: высота замораживается, кнопка рядом не сдвигается (снимается после отправки или отмены).
      const h = el.style.height, oh = el.getBoundingClientRect().height;
      if (!chip && el.tagName === 'TEXTAREA' && oh) el.style.height = oh + 'px';
      stg = {text, user, wasPre: tl.preamble, withRes: withResult(user), el, h, chip: !!chip, frozen: !chip && el.tagName === 'TEXTAREA' && !!oh,
        at: Date.now(), cap: CAPS.length ? CAPS[CAPS.length - 1].id : 0};   // ответ модели — потоки после этого мгновения
      fieldWrite(el, text);
      // Поле может поменять значение по-своему (перевод строки, пробелы у input): своим считаем то, что оно вернуло,
      // если это тот же текст с точностью до переводов строк. Сайт обрезал или не принял — остаётся исходный, и
      // проверка перед click погасит нажатие.
      const back = fieldRead(el);
      if (back !== text && eol(back) === text) stg.text = back;
      return stg;
    }
    const unfreeze = (x) => { if (x && x.frozen) x.el.style.height = x.h; };
    function stageRevert(why, tail) {
      const x = stg; if (!x) return; stg = null; clearTimeout(stgTimer); unfreeze(x);
      if (fieldRead(x.el).startsWith(x.text)) fieldWrite(x.el, x.user + (tail || ''));
      tlSay(`подставка снята (${why}): в поле снова твой текст, ${x.wasPre ? 'стартовый промпт' : 'результат машины'} ждёт`);
    }
    function stageCommit(how) {
      const x = stg; if (!x) return; stg = null; clearTimeout(stgTimer);
      setTimeout(() => unfreeze(x), 400);
      const text = x.chip ? fieldRead(x.el) : x.text;
      const user = (x.chip ? (text.startsWith(x.text) ? text.slice(x.text.length) : '') : x.user).split(MARK).join('');
      const wasPre = x.wasPre;
      if (wasPre) { const goal = x.user.trim() || tl.goal || ''; tl.goal = goal; sNew(goal); }
      if (user.trim()) { sLog('human', {text: user.trim()}); tl.humanAt = Date.now(); tl.steps = tl.goalSteps = tl.loops = 0; tl.hist = []; }
      sLog('sent', {what: (wasPre ? 'стартовый промпт' : tl.pendingWhat || 'результат машины') + (user.trim() && !wasPre ? ' + твой текст' : '') + ` (твоё нажатие: ${how})`, text});
      tl.preamble = false; if (x.withRes) { tl.pending = ''; tl.markPlaced = false; } chipHide();
      // метка не должна остаться в поле после отправки (сайт очищает поле сам; если нет — убираем метку)
      setTimeout(() => { const el = inputBox(); if (el && !tl.markPlaced && fieldRead(el).includes(MARK)) { fieldWrite(el, fieldRead(el).split(MARK).join('').trim()); L('ТВП-петля: метка осталась в поле после отправки — убрана'); } }, 600);
      tl.on = true; tl.wait = false; tl.seen = tl.stepped = '';
      tlOurs.push(tlKey(text)); if (tlOurs.length > 40) tlOurs.shift();
      tl.sentAt = x.at; tl.lastCap = x.cap; tl.userH = '';
      tlSay(wasPre ? 'стартовый промпт и твоя цель ушли твоим нажатием, жду ответ' : 'результат машины ушёл с твоим сообщением, жду ответ');
    }
    // Плашка «положить в поле»: при пустом поле кнопка сайта бывает неактивна, поэтому результат кладётся в поле,
    // а отправляешь ты сам кнопкой сайта. Скриптовых нажатий в «подставке» нет совсем.
    function tlPutPending() {
      if (stg || !tl.pending) return;
      markPlace(true);
      tlSay(`в поле метка «${MARK}»: нажми «отправить» сайта, результат встанет на её место (свой текст можно дописать рядом)`);
    }
    const atSendBtn = (e) => {
      const el = inputBox(); if (!el) return null;
      const b = sendBtn(el, true), t = e.target;
      return b && t && (t === b || b.contains(t)) ? {el, b} : null;
    };
    // Машина ещё считает документ последнего ответа: первое нажатие гасится, второе (в течение 10 с) уходит без результата.
    function busyStop(e) {
      if (!(tl.on && tl.busy)) return false;
      if (Date.now() - busyTapAt < 10000) { busyTapAt = 0; tlSay('машина ещё считала: сообщение ушло без её результата, результат придёт позже'); return false; }
      busyTapAt = Date.now();
      e.preventDefault(); e.stopImmediatePropagation();
      tlSay('ещё считаю документ из ответа — нажми, когда будет готово; нажми ещё раз сейчас, чтобы отправить без результата');
      chipShow('⏳ машина считает · нажми «отправить», когда будет готово', '', '', () => {}, true);
      return true;
    }
    function tlDown(e) {
      if (tl.mode !== 'attach' || stg || !(tl.pending || tl.preamble) || tl.busy) return;
      const x = atSendBtn(e); if (!x) return;
      const user = fieldRead(x.el);
      if (!needStage(user)) return;                // стартовому промпту нужна цель; метку стёр — результат ждёт
      stageSend(x.el, user);
    }
    // Метка не уходит голой: подмена не удалась — нажатие гасится.
    function markGuard(e, el) {
      const v = fieldRead(el);
      if (stg ? v === stg.text : !v.includes(MARK)) return false;
      e.preventDefault(); e.stopImmediatePropagation();
      if (stg) stageRevert('подмена не удалась: в поле не тот текст'); 
      tlSay(`⚠ не отправлено: в поле осталась метка «${MARK}», а подставить результат не вышло — нажми ещё раз или сотри метку`);
      return true;
    }
    function tlUp(e) {
      if (!stg || stg.chip) return;
      clearTimeout(stgTimer);
      if (e.type === 'pointercancel' || e.type === 'touchcancel') return stageRevert('касание отменено');
      stgTimer = setTimeout(() => stageRevert('нажатие не дошло до кнопки'), 800);
    }
    // Твоя отправка без подставки (результата нет, петля ждёт тебя): это твоё сообщение и новый ход. Нужна там, где
    // сообщения человека на странице не находятся (на Cohere первые строки человека выглядят как строки модели).
    function tlHumanSend(text, how, base) {
      if (!tl.on || stg || tl.pending || tl.preamble || !text.trim() || tlIsOurs(text.trim())) return;
      tl.userH = hhash(text.trim()); tl.humanAt = Date.now();
      tl.steps = tl.goalSteps = tl.loops = tl.empty = 0; tl.hist = []; tlDropHold(); chipHide();
      tl.sentAt = base.at; tl.lastCap = base.cap;     // отсчёт с момента нажатия: поток ответа мог начаться раньше, чем мы узнали, что ушло
      sLog('human', {text: text.trim()}); L(`ТВП-петля: твоё сообщение ушло (${how}) — новый ход`);
    }
    function tlClick(e) {
      if (tl.mode !== 'attach') return;
      const x = atSendBtn(e); if (!x) return;
      if (busyStop(e)) return;
      if (!stg && !tl.pending && !tl.preamble) tlHumanSend(fieldRead(x.el), 'кнопка', {at: Date.now(), cap: CAPS.length ? CAPS[CAPS.length - 1].id : 0});
      if (!stg && (tl.pending || tl.preamble) && !tl.busy) {       // click без касания (мышь без pointerdown, клавиатура)
        const user = fieldRead(x.el);
        if (needStage(user)) stageSend(x.el, user);
      }
      if (markGuard(e, x.el)) return;
      if (stg) stageCommit('кнопка');
    }
    function tlEnter(e) {
      if (tl.mode !== 'attach' || e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
      const el = inputBox(); if (!el || !(e.target === el || el.contains(e.target))) return;
      if (busyStop(e)) return;
      if (stg && stg.chip) { const x = stg; setTimeout(() => { if (stg === x && !fieldRead(x.el).startsWith(x.text)) stageCommit('Enter'); }, 400); return; }
      if (stg || !(tl.pending || tl.preamble)) {
        if (markGuard(e, el)) return;
        if (!stg) { const v = fieldRead(el), base = {at: Date.now(), cap: CAPS.length ? CAPS[CAPS.length - 1].id : 0}; setTimeout(() => { if (v.trim() && !fieldRead(el).startsWith(v)) tlHumanSend(v, 'Enter', base); }, 400); }   // ушло — сайт очистил поле
        return;
      }
      const user = fieldRead(el);
      if (!needStage(user)) { markGuard(e, el); return; }
      const x = stageSend(el, user); if (!x) return;
      if (markGuard(e, el)) return;
      // Ушло ли: сайт после отправки очищает поле. Не ушло (на айфоне Enter — перевод строки) — вернуть твой текст.
      const gone = () => stg === x && !fieldRead(x.el).startsWith(x.text);
      setTimeout(() => { if (gone()) stageCommit('Enter'); }, 0);
      setTimeout(() => { if (stg !== x) return; const v = fieldRead(x.el); if (v.startsWith(x.text)) stageRevert('Enter не отправил', v.slice(x.text.length)); else stageCommit('Enter'); }, 400);
    }
    document.addEventListener('pointerdown', tlDown, true);
    document.addEventListener('pointerup', tlUp, true);
    document.addEventListener('pointercancel', tlUp, true);
    document.addEventListener('keydown', tlEnter, true);
    document.addEventListener('click', tlClick, true);
    // В «подставке» любая твоя отправка — новый ход: потоки после неё — ответ модели.
    document.addEventListener('keydown', (e) => { if (tl.mode === 'attach' && tl.on && !tl.passing && e.key === 'Enter' && !e.shiftKey) { tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; } }, true);
    const tlSay = (t) => { tl.status = t; L('ТВП-петля: ' + t); wantRender(); };
    function tlPaste(text, send) {
      tlOurs.push(tlKey(text)); if (tlOurs.length > 40) tlOurs.shift();
      const el = setInput(text);
      if (!el) { tlSay('нет поля ввода на странице: «ТамперОС: показать поле ввода и кнопку»'); return false; }
      tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0;
      if (send) setTimeout(() => pressSend(el), 250);
      return true;
    }
    function tlStart() {
      if (tl.mode === 'attach') {
        tlFresh(); tl.total = 0; tl.userH = userH(); tl.preamble = true; tl.pending = '';
        tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; tl.sentAt = Infinity;   // до твоей первой отправки потоки — не ответ
        tlBadge(); tlSay('включено: стартовый промпт уйдёт вместе с твоим первым сообщением (это и будет цель)');
        return;
      }
      const goal = (tl.goal || readInput()).trim();
      if (!tlPaste(TL_PROMPT(goal), tl.send)) return;
      sNew(goal); sLog('sent', {what: 'стартовый промпт', text: TL_PROMPT(goal)});
      tlFresh(); tl.total = 0; tl.userH = userH();
      tlSay(tl.send ? 'стартовый промпт отправлен, жду ответ модели' : 'стартовый промпт в поле ввода: отправь его');
    }
    // После DONE петля не выключается, а ждёт тебя: напишешь в этот чат сам (новая цель, уточнение) — это
    // продолжение той же сессии, счётчик шагов с нуля, петля снова гоняет документы. «стоп» выключает совсем.
    // Всё, что сбрасывается при новом старте / подхвате (как resumed() у hx).
    function tlFresh() {
      tlDropHold(); chipHide(); tl.pending = ''; tl.preamble = false;
      tl.on = true; tl.steps = tl.goalSteps = tl.loops = tl.empty = 0; tl.hist = []; tl.limit = tl.wait = false; tl.cont = null; tl.seen = tl.stepped = '';
    }
    function tlDone(why) {
      tlDropHold();
      tl.wait = true; tl.limit = false; tl.doneAt = Date.now();
      tlSay(why + ' — жду тебя: напиши в чат, петля продолжит; «стоп» — выключить');
      sStatus(why + ', жду человека');
    }
    function tlStop(why) { tlDropHold(); chipHide(); tl.on = false; tl.wait = tl.limit = false; clearTimeout(tl.timer); tl.timer = null; tlSay(why || 'остановлена'); sStatus(why || 'остановлена'); }
    // «взять последний ответ»: выполнить последний ответ модели прямо сейчас (новейший законченный поток,
    // иначе кнопка Copy или экран) — подхватить петлю без нового старта, например после F5. Сессия — та же:
    // текущая, а после F5 последняя сессия этого сайта.
    async function tlTakeLast() {
      if (tl.busy) return;
      if (!sess) { const all = (await sAll()).sort((a, b) => (a.started < b.started ? 1 : -1)); if (all[0]) { sess = all[0]; tl.goal = sess.goal || tl.goal; } }
      if (sess) tl.total = Math.max(tl.total || 0, sess.steps || 0);
      tlFresh(); tl.userH = userH();
      const done = CAPS.filter((c) => c.done && (c.status || 200) < 400 && (c.text || '').trim());
      const c = done[done.length - 1];
      if (c) { tl.lastCap = c.id; tl.sentAt = Date.now(); sLog('note', {text: 'петля подхвачена с последнего ответа (поток #' + c.id + ')'}); return tlStep(c.text, `поток #${c.id}`); }
      const el = lastOfSel(SELX.assistant);
      if (!el) return tlSay('не нашёл ответа модели на странице: «сайт» → «сообщения модели»');
      tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; tl.sentAt = Date.now();
      const raw = await viaCopy(copyBtnFor(el));
      sLog('note', {text: 'петля подхвачена с последнего ответа на экране'});
      tl.stepped = hhash(el.textContent || '');
      return tlStep(raw || serialize(el), raw ? 'кнопка Copy сайта' : 'разметка экрана');
    }
    // «дальше» (↻ сейчас у hx): с паузы по лимиту — отправить результат; на лимите цели это ещё и «go on» (счёт цели с нуля).
    function tlGoOn() {
      if (tl.hold) return tlGoNow();
      const el = inputBox(); if (!el) return tlSay('нет поля ввода');
      if (tl.goalSteps >= TLC.goalMax) tl.goalSteps = 0;
      tl.limit = false; tl.steps = 0; tl.on = true;
      if (readInput().trim()) { tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; pressSend(el); }
      else if (!tlPaste(tl.last, true)) return;
      tlSay('дальше: отправлено, жду ответ'); sLog('note', {text: '«дальше»: результат отправлен модели'});
    }
    // Поток ответа на наше сообщение: все потоки, начатые после отправки. Пока хоть один идёт — ждём конца.
    // Из законченных берём тот, где больше текста (рядом бывают служебные запросы: заголовок чата, счётчики).
    // Ответ модели — не обычный GET: список моделей, счётчики, куки-баннеры приходят GET-ом. GET-поток (EventSource,
    // text/event-stream как очередь Gradio, ndjson) — ответ может быть.
    const answerish = (c) => (c.method || 'GET').toUpperCase() !== 'GET' || c.kind === 'eventsource' || /event-stream|ndjson|x-stream/i.test(c.ct || '');
    function tlStreams() { return CAPS.filter((c) => c.id > tl.lastCap && c.t0 + 1000 >= tl.sentAt && !c.service && answerish(c)); }   // служебные потоки очереди — не ответ
    function tlStreamReply() {
      const cs = tlStreams();
      if (!cs.length || cs.some((c) => !c.done)) return null;
      const good = cs.filter((c) => (c.status || 200) < 400 && (c.text || '').trim());
      if (!good.length) return null;
      return good.sort((x, y) => y.text.length - x.text.length)[0];
    }
    function tlKick(ms) {
      if (!tl.on || tl.timer) return;
      tl.timer = setTimeout(() => { tl.timer = null; try { tlTick(); } catch (e) { L('ТВП-петля: ' + e); } }, ms == null ? 1500 : ms);
    }
    function tlTick() {
      if (tl.on) tlHuman();
      if (tl.on && tl.limit && !tl.busy && CAPS.some((c) => c.t0 > tl.pausedAt)) {
        // на паузе по лимиту ты отправил результат сам (кнопкой сайта или Enter) — это то же, что «дальше»
        tlDropHold(); if (tl.goalSteps >= TLC.goalMax) tl.goalSteps = 0;
        tl.limit = false; tl.steps = 0; tl.sentAt = tl.pausedAt;
        sLog('note', {text: 'результат отправлен вручную на паузе по лимиту — петля продолжает'});
        tlSay('ты отправил результат сам — петля продолжает');
      }
      if (tl.on && tl.wait && !tl.busy) {
        if (!(tl.humanAt > tl.doneAt)) { if (CAPS.some((c) => c.t0 > tl.doneAt)) tlSay('жду тебя: новое сообщение человека в чате не видно'); return; }
        tl.wait = false; tl.sentAt = tl.doneAt; tl.seen = tl.stepped = '';
        tlSay('ты написал в чат — петля продолжает, жду ответ модели');
      }
      if (!tl.on || tl.busy || tl.limit || tl.wait || tl.hold) return;
      if (tl.sentAt === Infinity) { tlSay('жду твоё первое сообщение: стартовый промпт уйдёт вместе с ним'); return; }
      const cs = tlStreams();
      const live = cs.find((c) => !c.done);
      if (live) { tlSay(`жду конца ответа: поток #${live.id} идёт, ${assemble(live).text.length} симв.`); return; }
      const se = cs.find((x) => x.done && x.siteError);
      if (se && !tlStreamReply()) { tl.lastCap = Math.max(...cs.map((x) => x.id)); sLog('note', {text: `сайт ответил ошибкой вместо ответа модели (поток #${se.id}): ${se.siteError}`}); tlDone(`⚠ ошибка сайта вместо ответа модели: ${cut(se.siteError, 160)} — документ не жду`); return; }
      const c = tlStreamReply();
      if (c) { tl.lastCap = Math.max(...cs.map((x) => x.id)); return tlReply(c.text, `поток #${c.id}`, c); }
      const bad = cs.find((x) => (x.status || 0) >= 400);
      if (bad) { tl.lastCap = Math.max(...cs.map((x) => x.id)); tlStop(`сайт ответил ${bad.status} на запрос модели (${shortUrl(bad.url)}): ${cut((bad.text || '').trim(), 120)}`); return; }
      if (cs.length) { tl.lastCap = Math.max(...cs.map((x) => x.id)); return tlEmpty(); }   // все потоки кончились, текста нет
      if (CAPS.length) { if (Date.now() - tl.sentAt > 1500) tlSay('жду ответ модели (потока после отправки ещё нет)'); return; }
      const el = lastOfSel(SELX.assistant);
      if (!el || Date.now() - tl.sentAt < 1500) { tlSay('жду ответ модели'); return; }
      const now = hhash(el.textContent || '');
      if (generating()) { tl.seen = ''; tlSay('жду конца ответа (модель ещё пишет)'); tlKick(); return; }
      if (now !== tl.seen) { tl.seen = now; tlSay('жду, пока ответ на экране перестанет меняться'); tlKick(2000); return; }   // ответ мог ещё расти
      if (now === tl.stepped) return;
      tl.stepped = now;
      viaCopy(copyBtnFor(el)).then((raw) => tlReply(raw || serialize(el), raw ? 'кнопка Copy сайта' : 'разметка экрана', null));
    }
    // ---- обрыв ответа по лимиту длины: «Продолжить» и склейка, документ гоняем только по целому ответу ----
    const TL_MAX_CONT = 3;
    const tlClicked = new WeakSet();   // уже нажатые «Продолжить» (если сайт оставил кнопку на месте, второй раз не считаем обрывом)
    const CONT_LABEL = /^\s*(продолжить|продолжить генерацию|continue|continue generating)\s*$/i;
    const LIMIT_TEXT = /reached the length limit|length limit|достигнут лимит длины|ответ обрезан по длине/i;
    function contBtn() {
      const la = lastOfSel(sel('assistant'));
      const s = sel('cont');
      const inLast = (b) => !la || la.contains(b);
      if (s) { const b = qsa(s).filter((x) => !x.disabled && inLast(x)); if (b.length) return b[b.length - 1]; }
      if (!la) return null;
      return Array.from(la.querySelectorAll('button,[role=button]')).filter((b) => !isOurs(b) && !b.disabled && CONT_LABEL.test(label(b))).pop() || null;
    }
    function tlTruncated(text, cap) {
      if (cap && cap.finish && /^(length|max_tokens|max_output_tokens|model_length)$/i.test(cap.finish)) return 'конец потока: ' + cap.finish;
      const b = contBtn();
      if (b && !tlClicked.has(b)) return 'в ответе кнопка «Продолжить»';
      const la = lastOfSel(sel('assistant'));
      if (LIMIT_TEXT.test(String(text).slice(-400)) || (la && la !== tl.truncEl && LIMIT_TEXT.test((la.textContent || '').slice(-400)))) return 'в конце ответа сказано про лимит длины';
      return '';
    }
    // Шов: служебную строку про лимит убираем; если обрыв пришёлся внутрь блока кода, а продолжение снова
    // открывает блок (```lang), лишнее открытие выкидываем; середина строки склеивается как есть.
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
    function tlReply(text, how, cap) {
      const trunc = tlTruncated(text, cap);
      if (trunc) {
        tl.cont = tl.cont || {parts: [], hows: []};
        tl.cont.parts.push(text); tl.cont.hows.push(how);
        const n = tl.cont.parts.length;
        sLog('reply', {how: `${how}, оборван по длине (${trunc}), часть ${n}`, text});
        if (n > TL_MAX_CONT) { tl.cont = null; tlStop(`ответ оборван по длине ${n} раз подряд — стоп (${trunc})`); return; }
        const btn = contBtn();
        if (tl.mode === 'attach') {          // сама не жмёт и не пишет: плашка, нажмёшь — нажмёт «Продолжить» сайта или вставит continue
          tl.truncEl = lastOfSel(sel('assistant'));
          chipShow('ответ оборван по длине · продолжить', '', '', () => {
            chipHide(); tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; tl.seen = tl.stepped = '';
            const b = contBtn();
            if (b && !tlClicked.has(b)) { tlClicked.add(b); b.click(); } else { const el = setInput('continue'); if (el) pressSend(el); }
            sLog('note', {text: `обрыв по длине (${trunc}) → продолжение ${n}: по твоему нажатию`}); tlSay('продолжение запрошено, жду');
          });
          tlSay(`ответ оборван по длине (${trunc}): документ не гоняю, плашка «продолжить» у поля ввода`);
          return;
        }
        tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; tl.seen = tl.stepped = '';
        let via;
        tl.truncEl = lastOfSel(sel('assistant'));
        if (btn && !tlClicked.has(btn)) { tlClicked.add(btn); btn.click(); via = 'нажал «Продолжить»'; }
        else if (tlPaste('continue', true)) via = 'отправил «continue»';
        else { tl.cont = null; tlStop('ответ оборван по длине, а продолжить нечем: нет ни кнопки, ни поля ввода'); return; }
        sLog('note', {text: `обрыв по длине (${trunc}) → продолжение ${n}: ${via}`});
        tlSay(`ответ оборван по длине → продолжение ${n}/${TL_MAX_CONT}: ${via}, жду`);
        return;
      }
      tl.empty = 0;
      if (tl.cont) {
        const parts = tl.cont.parts.concat([text]), hows = tl.cont.hows.concat([how]);
        tl.cont = null;
        sLog('note', {text: `склеил ответ из ${parts.length} частей (${hows.join(' + ')})`});
        return tlStep(tlGlue(parts), hows.join(' + ') + ', склеено');
      }
      return tlStep(text, how);
    }
    // Пустой ответ (как у hx: ждём 10, 30, 60, 120, 300 с, потом «повторить» сайта). Попросить модель словами петля
    // сама не может — это заготовка у поля ввода, как и напоминание формата.
    const TL_EMPTY = 'Твой ответ пришёл пустым. Ответь на предыдущее сообщение ещё раз.';
    const RETRY_LABEL = /^\s*(try again|retry|regenerate|повторить|попробовать снова|попробовать ещё раз|сгенерировать заново)\s*$/i;
    const siteRetry = () => qsa('button,[role=button]').filter((b) => !isOurs(b) && !b.disabled && RETRY_LABEL.test(label(b))).pop() || null;
    function tlEmpty() {
      const n = tl.empty || 0;
      sLog('reply', {how: 'пустой ответ', text: ''});
      if (tl.mode === 'attach') { tlDone('модель ответила пусто'); return; }
      if (n >= TLC.empty.length) { chipShow('попросить ответить ещё раз', TL_EMPTY, 'просьба ответить ещё раз'); tlDone(`${n + 1} пустых ответов подряд`); return; }
      tl.empty = n + 1;
      tlHold(`модель ответила пусто (${n + 1}) — через ${TLC.empty[n]} с нажму «повторить» сайта, если он есть`, TLC.empty[n], () => {
        const b = siteRetry();
        if (b) { tl.sentAt = Date.now(); tl.lastCap = CAPS.length ? CAPS[CAPS.length - 1].id : 0; tl.seen = tl.stepped = ''; b.click(); sLog('note', {text: 'пустой ответ: нажал «повторить» сайта'}); tlSay('нажал «повторить» сайта, жду ответ'); return; }
        chipShow('попросить ответить ещё раз', TL_EMPTY, 'просьба ответить ещё раз'); tlDone('модель ответила пусто, кнопки «повторить» у сайта нет');
      });
    }
    // Ответ без документа и без DONE: петля сама ничего не пишет (может, это твой разговор с моделью вне харнеса) —
    // ждёт тебя, а у поля ввода появляется заготовка «напомнить формат ТВП».
    const TL_REMIND = 'В твоём ответе нет документа ТВП, машине нечего выполнять. Напоминаю формат: весь документ одним блоком кода; !table: имя перед таблицей; слот — ячейка с кодом в обратных кавычках: `!выражение` или `!?проверка`; многострочное — в !def имя() без двоеточия. Если цель уже достигнута — напиши слово DONE и итог списком, документ тогда не нужен.';
    // DONE — отдельным словом заглавными где угодно: «DONE», «**DONE**», «## DONE», «DONE.», «DONE:».
    const tlIsDone = (text) => /(^|[^A-Za-z_])DONE([^A-Za-z_]|$)/.test(text);
    // Итог без DONE: заголовок или строка «Итог/Итоги/Вывод/Резюме/Summary/Conclusion».
    const tlLooksFinal = (text) => /(^|\n)[\s#>*_\-]*(итог|итоги|вывод|выводы|резюме|summary|conclusion)(?![\p{L}])/iu.test(text);
    function whyNoDoc(text) {
      if (!fences(text).length && !/\|/.test(text)) return 'нет ни блока кода, ни таблицы';
      if (/(^|\|)\s*!\??[^`|]+\|/m.test(text) && !/`!/.test(text)) return 'слоты без обратных кавычек';
      if (!/!table:/.test(text)) return 'нет строки !table:';
      return 'нет ни одного слота `!…` в таблице';
    }
    async function tlStep(text, how) {
      if (tl.busy) return;
      tl.busy = true;
      sLog('reply', {how, text});
      try {
        let docs = fences(text).filter((f) => RAW_SLOT.test(f));
        if (!docs.length && RAW_SLOT.test(text)) docs = [text];
        if (!docs.length) {
          if (tlIsDone(text)) { tl.steps = 0; tlDone('DONE: модель закончила, итог в чате'); return; }
          const why = whyNoDoc(text);
          chipShow('напомнить формат ТВП', TL_REMIND, 'напоминание формата (заготовка): ' + why);
          tlDone(`в ответе (${how}) нет документа ТВП: ${why}${tlLooksFinal(text) ? ', похоже на итог' : ''} — у поля ввода заготовка «напомнить формат»`);
          return;
        }
        const doc = docs[docs.length - 1], source = how;
        // Повторы — как у hx (trajectory.before): тот же документ сразу после удачного не гоняем, а отдаём прежний
        // результат; 3+ раз среди последних 8 — не гоняем; 4 таких подряд или 6 из 8 — зовём человека.
        const key = doc.trim(), recent = tl.hist.slice(-8), count = recent.filter((r) => r.key === key).length + 1;
        if (count >= 6) { tlDone('[ПОВТОР] этот документ уже 6 раз среди последних 8 — зову тебя'); return; }
        if (count >= 3) {
          tl.hist.push({key, failed: false}); tl.loops = (tl.loops || 0) + 1;
          if (tl.loops >= 4) { tlDone('[ПОВТОР] четыре шага подряд попали в цикл — зову тебя'); return; }
          return tlGive(`[ПОВТОР] Этот документ уже ${count} раз среди последних 8, сейчас он не выполнялся. Сделай другой шаг; если шаг нужен снова, измени документ.`, `повтор ${count} из 8`, null);
        }
        tl.loops = 0;
        const prev = recent[recent.length - 1];
        if (prev && prev.key === key && !prev.failed && prev.rep) {
          tl.hist.push({key, failed: false});
          return tlGive(prev.rep + '\n\n[ПОВТОР] Этот шаг слово в слово повторяет предыдущий, поэтому второй раз он не выполнялся: выше прежний ответ. Продолжай с него. Если шаг и правда нужно выполнить ещё раз, измени документ.', 'повтор слово в слово', null);
        }
        const no = (tl.total || 0) + 1;
        tlSay(`шаг ${no}: документ из ${how}, ${doc.length} симв., прогон…`);
        const r = await MACH.runDoc(doc, (x) => tlSay(`шаг ${no}: ${x}`));
        if (!r.ok) { tlStop('прогон не удался: ' + r.error); return; }
        const rep = fullReport(r.result, source, doc);
        const failed = (r.result.results || []).some((x) => !x[4]) || /💥/.test(r.result.summary || '');
        tl.hist.push({key, failed, rep}); if (tl.hist.length > 8) tl.hist.splice(0, tl.hist.length - 8);
        tl.last = rep; tl.total = no;
        const total = (r.result.summary.match(/total: [^\n]*/) || [''])[0];
        tlGive(rep, `шаг ${no}: ${total}`, {doc, total});
      } catch (e) { tlStop('💥 ' + e.message); } finally { tl.busy = false; }
    }
    // Отдать ответ харнеса модели. Счёт — только автоотправка (по слову Владимира: ручная отправка не считается):
    // steps — шаги подряд (пауза TLC.pause с, потом дальше сама), goalSteps — прогоны на цель (ждём тебя).
    function tlGive(text, what, run) {
      if (tl.mode === 'attach') {
        tl.last = text;
        if (run) sLog('run', {doc: run.doc, report: text, total: run.total, sent: false});
        else sLog('note', {text: what + ': ответ харнеса ждёт твоей отправки'});
        tlArm(text, what);
        return;
      }
      if (tl.send) { tl.steps++; if (run) tl.goalSteps = (tl.goalSteps || 0) + 1; } else tl.steps = tl.goalSteps = 0;
      const hitGoal = tl.send && tl.goalSteps >= TLC.goalMax, hitLimit = tl.send && !hitGoal && tl.steps >= TLC.max;
      const send = tl.send && !hitGoal && !hitLimit;
      if (!tlPaste(text, send)) { tlStop('не нашлось поле ввода, чтобы отдать результат'); return; }
      tl.last = text;
      if (run) sLog('run', {doc: run.doc, report: text, total: run.total, sent: send});
      else sLog('sent', {what, text});
      if (hitGoal) { tl.limit = true; tl.pausedAt = Date.now(); tlSay(`${TLC.goalMax} шагов на эту цель без твоего слова: результат в поле ввода — напиши в чат или «дальше»`); }
      else if (hitLimit) { tl.limit = true; tl.pausedAt = Date.now(); tlHold(`${TLC.max} шагов подряд: результат в поле ввода, отправлю сам через ${TLC.pause} с («дальше» — сейчас)`, TLC.pause, () => tlGoOn()); }
      else tlSay(`${what}${tl.send ? ', отправлено, жду ответ' : ', результат в поле ввода: отправь'}`);
    }
    function tlPanel(box) {
      if (!box.firstChild) {
        box.innerHTML = `<div><textarea class="goal" rows="2" style="width:100%;box-sizing:border-box" placeholder="цель (пусто — возьму текст из поля ввода чата)"></textarea></div>
          <div>режим: <label><input type="radio" name="tlm" class="ma"> подставка при отправке</label> <label><input type="radio" name="tlm" class="ml"> петля</label></div>
          <div><button class="st0" title="подставка: стартовый промпт уйдёт с твоим первым сообщением; петля: вставить стартовый промпт и отправить">Начать</button> <button class="stop">стоп</button>
          <button class="go" hidden>дальше</button> <button class="tk" title="выполнить последний ответ модели сейчас и продолжить петлю (например после F5)">взять последний ответ</button> <label><input type="checkbox" class="snd"> отправлять сам</label>
          <button class="pr" title="показать стартовый промпт">промпт</button></div><div class="s"></div><pre class="obs"></pre>`;
        const $ = (c) => box.querySelector(c);
        $('.goal').value = tl.goal; $('.goal').onchange = () => { tl.goal = $('.goal').value.trim(); saveTl(); };
        $('.snd').checked = tl.send; $('.snd').onchange = () => { tl.send = $('.snd').checked; saveTl(); };
        $('.ma').checked = tl.mode === 'attach'; $('.ml').checked = tl.mode !== 'attach';
        $('.ma').onchange = $('.ml').onchange = () => { tl.mode = $('.ma').checked ? 'attach' : 'loop'; saveTl(); tlBadge(); wantRender(); };
        $('.st0').onclick = () => { tl.goal = $('.goal').value.trim(); saveTl(); tlStart(); };
        $('.stop').onclick = () => tlStop('остановлена кнопкой');
        $('.go').onclick = () => tlGoOn();
        $('.tk').onclick = () => { tl.goal = $('.goal').value.trim() || tl.goal; tlTakeLast(); };
        $('.pr').onclick = () => { $('.obs').textContent = TL_PROMPT(tl.goal || '…'); };
      }
      const $ = (c) => box.querySelector(c);
      const left = tl.hold ? Math.max(0, Math.ceil((tl.hold.until - Date.now()) / 1000)) : null;
      const att = tl.mode === 'attach';
      $('.snd').parentElement.hidden = att;
      $('.go').hidden = att || !(tl.limit || tl.hold);
      $('.go').textContent = 'дальше' + (left != null ? ` · ${left} с` : '');
      $('.s').textContent = att ? `${tl.on ? '● подставка вкл' : '○ выкл'} · шаг ${tl.total || 0}${tl.preamble ? ' · стартовый промпт ждёт отправки' : tl.pending ? ' · результат ждёт отправки' : ''} · ${tl.status}`
        : `${tl.on ? (tl.wait ? '◐ петля ждёт тебя' : tl.hold ? '◑ пауза' : '● петля идёт') : '○ петля стоит'} · шаг ${tl.total || 0}${tl.send ? ` · авто ${tl.steps}/${TLC.max} · на цель ${tl.goalSteps || 0}/${TLC.goalMax}` : ' · ручная отправка'} · ${tl.status}`;
      if (tl.last) $('.obs').textContent = cut(tl.last, 1500);
    }

    // ---------- наблюдение за страницей ----------
    const state = new WeakMap(); // root → {box, text, timer}
    let lastScan = 0, lastCount = -1;
    function scan() {
      lastScan = Date.now();
      try { scanOnce(); } catch (e) { L('ошибка поиска ТВП на странице: ' + (e && e.stack || e)); }
    }
    function scanOnce() {
      const cs = clusters();
      lastClusters = cs; wantRender();
      if (cs.length !== lastCount) { L(`на странице документов ТВП: ${cs.length} (маркеров ${cs.reduce((a, c) => a + c.length, 0)})`); lastCount = cs.length; }
      for (const c of cs) {
        const root = rootOf(c, cs);
        const text = serialize(root);
        let st = state.get(root);
        if (!st) { st = {box: null, text: null, ran: null, firstSeen: Date.now(), changedAt: 0}; state.set(root, st); }
        if (!st.box || !st.box.isConnected) {
          if (st.box) L('сайт убрал кнопку ТамперОС (перерисовал ответ), ставлю снова');
          const anchor = root.tagName === 'PRE' ? root : c[c.length - 1];
          st.box = makeBox(anchor);
          q(st.box, '.go').onclick = () => { st.ran = st.text; run(st.box, pick(root, st.text)); };
          if (st.ran) q(st.box, '.st').textContent = 'страница перерисовалась, нажми ▶ ещё раз';
        }
        if (text !== st.text) {                 // текст ещё растёт (стрим ответа) — ждём, пока успокоится
          st.text = text; st.changedAt = Date.now();
          clearTimeout(st.timer);
          st.timer = setTimeout(() => {
            if (isAuto() && st.ran !== st.text) { st.ran = st.text; run(st.box, pick(root, st.text)); }
          }, 1500);
        }
      }
    }
    // Скан — только когда менялись <pre>/<table>/<code> (или в страницу добавили узел, где они есть):
    // 700 мс тишины, но не дольше 5 с, если страница меняется без конца (таймер, анимация, «печатает…»).
    let pending = null, firstPending = 0;
    const TVP_SEL = 'pre,table,code';
    const relevant = (m) => {
      const t = m.target.nodeType === 1 ? m.target : m.target.parentElement;
      if (!t || isOurs(t)) return false;
      if (t.closest(TVP_SEL)) return true;
      for (const n of m.addedNodes) if (n.nodeType === 1 && !isOurs(n) && (n.matches(TVP_SEL) || n.querySelector(TVP_SEL))) return true;
      for (const n of m.removedNodes) if (n.nodeType === 1 && (n.matches(TVP_SEL) || n.querySelector(TVP_SEL) || n.classList.contains('tos-box'))) return true;
      return false;
    };
    new MutationObserver((muts) => {
      if ((hx.session || tl.on) && !muts.every((m) => isOurs(m.target.nodeType === 1 ? m.target : m.target.parentElement || document.body))) { hxKick(); tlKick(); }
      if (!muts.some(relevant)) return;
      clearTimeout(pending);
      if (!firstPending) firstPending = Date.now();
      if (Date.now() - firstPending > 5000) { firstPending = 0; pending = null; scan(); }
      else pending = setTimeout(() => { firstPending = 0; pending = null; scan(); }, 700);
    }).observe(document.body, {childList: true, subtree: true, characterData: true});
    scan();

    function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
    // для тестов
    if (window.__TAMPEROS_TEST__) window.__tamperos_k = {K, kStart, kCall, request, MACH};
    if (window.__TAMPEROS_TEST__) window.__tamperos_s = {sAll, sMd, getSess: () => sess};
    if (window.__TAMPEROS_TEST__) window.__tamperos_tl = {tl, TLC, tlTakeLast, tlStart, tlStop, tlGoOn, TL_PROMPT, inputsText, sel, selSrc, inputBox, sendBtn, tlPutPending, tlArm};
    if (window.__TAMPEROS_TEST__) window.__tamperos_hx = {state: () => ({hxLoop, hxBusy, hxStatus, hxLastObs, hx}), hxNew, hxStep, setLoop: (v) => { hxLoop = v; }};
    if (window.__TAMPEROS_TEST__) window.__tamperos = {L, serialize, clusters, rootOf, markers, diagText, pageText, streamText, showPanel, startRec, stopRec, CAPS, pick, renderWin, toggleWin, getWin: () => win, wstate: () => wstate};
  }
})();
