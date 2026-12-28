// ==UserScript==
// @name         ТамперОС
// @namespace    tamperos
// @version      0.3.0
// @description  Харнесс в браузере: находит ТВП-таблицы в ответах любого чата и гоняет их на машине ТамперОС (Pyodide в отдельной вкладке).
// @match        *://*/*
// @noframes
// @run-at       document-start
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_deleteValue
// @grant        GM_addValueChangeListener
// @grant        GM_removeValueChangeListener
// @grant        GM_openInTab
// @grant        GM_registerMenuCommand
// @grant        GM_setClipboard
// @grant        GM_listValues
// @grant        GM_info
// @grant        unsafeWindow
// ==/UserScript==
//
// Один скрипт, две роли:
//   * на странице машины (есть <meta name="tamperos-machine"> И адрес совпадает с настройкой) — ХОСТ;
//   * на всех остальных сайтах — МОСТ.
// Канал между вкладками — хранилище Tampermonkey (общее для всех доменов, CSP сайта его не касается):
//   tos.hb            пульс хоста раз в секунду: {host, t, state}
//   tos.req           запрос моста: {id, try, kind:'tvp', doc, from, t}
//   tos.res.<id>      ответ хоста: {phase:'ack'} → {phase:'done', ok, result|error} или {phase:'done', n} + куски
//   tos.res.<id>.<i>  куски большого ответа (строка JSON, по CHUNK символов)
//   tos.opening       когда мост последний раз открывал машину (чтобы не открыть десять вкладок)
//   tos.auto          {<host сайта>: true} — сайты, где ТВП гоняется сам, без кнопки
//   tos.machineUrl    адрес страницы машины
(function () {
  'use strict';
  const DEFAULT_MACHINE = 'https://vovach777.github.io/tamperos/';
  const HB_FRESH_MS = 4000, OPEN_COOLDOWN_MS = 30000, ACK_MS = 3000, RES_MS = 180000, CHUNK = 200000;

  const machineUrl = GM_getValue('tos.machineUrl', DEFAULT_MACHINE);
  const here = location.origin + location.pathname;
  const onMachineUrl = here.startsWith(machineUrl.replace(/[?#].*$/, ''));
  let isMachine = false;   // окончательно решается, когда DOM готов (нужен <meta name="tamperos-machine">)
  const rid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 8);

  // Журнал диагностики: в консоль с префиксом [tamperos] и в кольцевой буфер этой вкладки.
  const LOG = [], LOG_MAX = 400, logSubs = new Set();
  function L(msg) {
    const line = `${new Date().toISOString().slice(11, 23)} ${msg}`;
    LOG.push(line); if (LOG.length > LOG_MAX) LOG.shift();
    console.log('[tamperos]', msg);
    for (const f of logSubs) try { f(line); } catch (_) {}
  }

  GM_registerMenuCommand('ТамперОС: адрес машины…', () => {
    const v = prompt('Адрес страницы машины ТамперОС', GM_getValue('tos.machineUrl', DEFAULT_MACHINE));
    if (v) { GM_setValue('tos.machineUrl', v.trim()); alert('Сохранено. Обнови страницы, чтобы скрипт взял новый адрес.'); }
  });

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
    if (onMachineUrl) return false;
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
  }
  function finishCap(c, err) {
    c.done = true; c.error = err ? String(err) : null; c.ms = Date.now() - c.t0;
    const a = assemble(c); c.format = a.format; c.text = a.text;
    L(`поток #${c.id} ${c.kind} ${c.method} ${shortUrl(c.url)}: ${c.status} ${c.ct || '?'}, ${c.chunks.length} кусков, ${c.bytes} байт, ${c.ms} мс, формат ${c.format}, текст ${c.text.length} симв.${c.error ? ', ошибка ' + c.error : ''}`);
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
      () => o.message && typeof o.message.content === 'string' ? o.message.content : null,  // ollama
      () => o.response, () => o.token && (o.token.text != null ? o.token.text : o.token),
      () => o.content, () => o.text, () => o.data && deltaOf(o.data),
    ];
    for (const f of pick) { try { const v = f(); if (typeof v === 'string') return v; } catch (_) {} }
    return null;
  }
  // Сборка: SSE (строки data:), иначе NDJSON (по JSON на строку), иначе как есть.
  function assemble(c) {
    const raw = c.chunks.map((x) => x.text).join('');
    const lines = raw.split(/\r?\n/);
    const data = lines.filter((l) => l.startsWith('data:')).map((l) => l.slice(5).replace(/^ /, ''));
    const fromJson = (arr) => {
      let out = '', hits = 0, plain = 0;
      for (const d of arr) {
        if (!d || d === '[DONE]') continue;
        let o; try { o = JSON.parse(d); } catch (_) { out += d; plain++; continue; }
        const v = deltaOf(o); if (v != null) { out += v; hits++; }
      }
      return {out, hits, plain};
    };
    if (data.length) { const r = fromJson(data); return {format: `sse (${data.length} data:, json ${r.hits}, текст ${r.plain})`, text: r.out}; }
    const nd = lines.filter((l) => /^\s*\{/.test(l));
    if (nd.length && nd.length >= lines.filter((l) => l.trim()).length * 0.8) { const r = fromJson(nd); if (r.hits) return {format: `ndjson (${nd.length} строк, json ${r.hits})`, text: r.out}; }
    try { const v = deltaOf(JSON.parse(raw)); if (v != null) return {format: 'json', text: v}; } catch (_) {}
    return {format: 'сырой текст', text: raw};
  }
  function installCapture() {
    if (onMachineUrl) return;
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

  L(`старт ${typeof GM_info !== 'undefined' ? 'v' + GM_info.script.version : ''} адрес машины=${machineUrl}`);
  installCapture();
  const whenReady = (f) => (document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', f, {once: true}) : f());
  whenReady(() => {
    isMachine = onMachineUrl && !!document.querySelector('meta[name="tamperos-machine"]');
    L(`роль=${isMachine ? 'хост' : 'мост'}`);
    if (isMachine) host(); else bridge();
  });

  // ===================================================================== ХОСТ
  function host() {
    const hostId = rid();
    let pageState = 'loading', leader = false;
    const seen = new Set();
    const toPage = (o) => window.postMessage(JSON.stringify(o), location.origin);
    // Журнал хоста идёт ещё и в «Журнал» на странице машины.
    logSubs.add((line) => toPage({tos: 'log', text: line}));

    // ВАЖНО: не сравнивать e.source с window. В Tampermonkey с @grant скрипт живёт в песочнице,
    // его window — обёртка, а e.source — настоящее окно страницы, они никогда не равны.
    // Из-за этого v0 выкидывал все ответы страницы, и мост висел на «машина считает…».
    window.addEventListener('message', (e) => {
      if (e.origin !== location.origin || typeof e.data !== 'string' || !e.data.startsWith('{"tos"')) return;
      let m; try { m = JSON.parse(e.data); } catch (_) { return; }
      if (m.tos === 'state') {
        if (m.state !== pageState) L(`страница: ${pageState} → ${m.state}`);
        pageState = m.state;
      } else if (m.tos === 'res') {
        L(`страница ответила на ${m.id}: ${m.ok ? 'ok' : 'ошибка ' + m.error}`);
        sendRes(m.id, m.ok ? {ok: true, result: m.result} : {ok: false, error: m.error});
      }
    });
    const hello = setInterval(() => toPage({tos: 'hello'}), 500);
    toPage({tos: 'hello'});

    // Пульс и выбор главной вкладки: если открыто две машины, работает одна, вторая ждёт.
    function beat() {
      const hb = GM_getValue('tos.hb', null);
      if (!hb || hb.host === hostId || Date.now() - hb.t > HB_FRESH_MS) {
        if (!leader) L(`эта вкладка — машина (host=${hostId})`);
        leader = true;
        GM_setValue('tos.hb', {host: hostId, t: Date.now(), state: pageState});
      } else {
        if (leader) L(`главной стала другая вкладка-машина (host=${hb.host}), эта ждёт`);
        leader = false;
      }
      if (pageState !== 'loading') clearInterval(hello);
      document.title = (leader ? '' : '(запасная) ') + 'ТамперОС — ' + pageState;
    }
    beat(); setInterval(beat, 1000);
    window.addEventListener('beforeunload', () => {
      const hb = GM_getValue('tos.hb', null);
      if (hb && hb.host === hostId) GM_deleteValue('tos.hb');
    });

    GM_addValueChangeListener('tos.req', (name, oldV, req) => {
      if (!req || !req.id) return;
      if (!leader) return L(`запрос ${req.id} пропущен: эта вкладка запасная`);
      if (seen.has(req.id)) return L(`запрос ${req.id} (попытка ${req.try}) уже взят`);
      seen.add(req.id);
      L(`запрос ${req.id} с ${req.from}: ${req.kind}, ${String(req.doc || '').length} симв., попытка ${req.try}; ack → страница`);
      GM_setValue('tos.res.' + req.id, {phase: 'ack', host: hostId, t: Date.now()});
      toPage({tos: 'req', id: req.id, kind: req.kind, doc: req.doc, from: req.from, path: req.path, hx: req.hx});
    });

    function sendRes(id, obj) {
      const s = JSON.stringify(obj);
      if (s.length <= CHUNK) { GM_setValue('tos.res.' + id, {phase: 'done', ...obj}); L(`ответ ${id} записан в tos.res.${id}, ${s.length} симв.`); return; }
      const n = Math.ceil(s.length / CHUNK);
      L(`ответ ${id}: ${s.length} симв., кусками ×${n}`);
      for (let i = 0; i < n; i++) GM_setValue(`tos.res.${id}.${i}`, s.slice(i * CHUNK, (i + 1) * CHUNK));
      GM_setValue('tos.res.' + id, {phase: 'done', n});
    }
  }

  // ===================================================================== МОСТ
  function bridge() {
    let hb = GM_getValue('tos.hb', null);
    L(`пульс при старте: ${hb ? `host=${hb.host} state=${hb.state} возраст=${Date.now() - hb.t} мс` : 'нет'}`);
    GM_addValueChangeListener('tos.hb', (n, o, v) => {
      if (!v) L('пульс снят (машина закрылась)');
      else if (!hb || hb.host !== v.host || hb.state !== v.state) L(`пульс: host=${v.host} state=${v.state}`);
      hb = v;
    });
    const alive = () => hb && Date.now() - hb.t < HB_FRESH_MS;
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
    GM_registerMenuCommand('ТамперОС: открыть машину', () => GM_openInTab(machineUrl, {active: true}));
    GM_registerMenuCommand('ТамперОС: окно (показать / спрятать)', () => toggleWin());
    GM_registerMenuCommand('ТамперОС: диагностика', () => showPanel('diag'));
    GM_registerMenuCommand('ТамперОС: анализ страницы', () => showPanel('page'));
    GM_registerMenuCommand('ТамперОС: поток ответов (перехват)', () => showPanel('stream'));
    GM_registerMenuCommand('ТамперОС: шаблон адреса перехвата…', () => {
      const v = prompt('RegExp адреса, чьи ответы читать (пусто — авто: event-stream, ndjson, адрес чат-API)', GM_getValue('tos.capture', ''));
      if (v !== null) { GM_setValue('tos.capture', v.trim()); alert('Сохранено. Обнови страницу.'); }
    });
    GM_registerMenuCommand('ТамперОС: запись изменений страницы', () => { showPanel('diag'); startRec(); });

    // ---------- канал ----------
    async function ensureMachine(say) {
      if (alive()) return true;
      const last = GM_getValue('tos.opening', 0);
      if (Date.now() - last > OPEN_COOLDOWN_MS) {
        GM_setValue('tos.opening', Date.now());
        say('открываю машину в фоновой вкладке…');
        L(`пульса нет — открываю ${machineUrl}`);
        GM_openInTab(machineUrl, {active: false, insert: true, setParent: true});
      } else say('жду машину…');
      for (let i = 0; i < 90; i++) {           // до 90 с: первая загрузка Pyodide и перезагрузка от coi-serviceworker
        await sleep(1000);
        if (alive()) return true;
      }
      return false;
    }

    function request(kind, doc, say, extra) {
      return new Promise(async (resolve) => {
        if (!(await ensureMachine(say))) { L('машина не отозвалась за 90 с'); return resolve({ok: false, error: 'машина не отозвалась (нет пульса). Открой её через меню Tampermonkey.'}); }
        const id = rid(), key = 'tos.res.' + id;
        const t0 = Date.now();
        let acked = false, ackHost = null, done = false, tries = 0;
        const finish = (r) => {
          if (done) return; done = true;
          GM_removeValueChangeListener(lid); clearTimeout(tAll); clearInterval(watch);
          GM_deleteValue(key);
          L(`запрос ${id}: ${r.ok ? 'ответ получен' : 'ошибка: ' + r.error} за ${Date.now() - t0} мс`);
          resolve(r);
        };
        const lid = GM_addValueChangeListener(key, (n, o, v) => {
          if (!v) return;
          L(`пришёл ${key}: phase=${v.phase}${v.host ? ' host=' + v.host : ''}${v.n ? ' кусков=' + v.n : ''}`);
          if (v.phase === 'ack') { acked = true; ackHost = v.host; say('машина считает…'); return; }
          if (v.phase !== 'done') return;
          if (v.n) {                            // большой ответ кусками
            let s = '';
            for (let i = 0; i < v.n; i++) {
              const part = GM_getValue(`${key}.${i}`, null);
              GM_deleteValue(`${key}.${i}`);
              if (part === null) return finish({ok: false, error: `потерян кусок ${i + 1}/${v.n} ответа`});
              s += part;
            }
            try { return finish(JSON.parse(s)); } catch (e) { return finish({ok: false, error: 'битый ответ: ' + e}); }
          }
          finish(v);
        });
        const send = () => {
          tries++;
          GM_setValue('tos.req', {id, try: tries, kind, doc, from: location.host, t: Date.now(), ...(extra || {})});
          L(`отправлен tos.req ${id}: ${kind}, ${String(doc).length} симв., попытка ${tries}, пульс ${hb ? `host=${hb.host} state=${hb.state} возраст=${Date.now() - hb.t} мс` : 'нет'}`);
          setTimeout(() => {
            if (acked || done) return;
            L(`нет ack на ${id} за ${ACK_MS} мс (попытка ${tries})`);
            if (tries < 3) send(); else finish({ok: false, error: 'машина не подтвердила запрос'});
          }, ACK_MS);
        };
        // Вкладка-машина сменилась после подтверждения (перезагрузка coi-serviceworker, закрыли вкладку):
        // запрос пропал вместе с ней, шлём заново новой машине.
        const watch = setInterval(() => {
          if (acked && !done && hb && hb.host !== ackHost && alive()) { L(`машина сменилась (${ackHost} → ${hb.host}), повтор ${id}`); acked = false; tries = 0; say('машина перезапустилась, повторяю…'); send(); }
        }, 1000);
        const tAll = setTimeout(() => finish({ok: false, error: 'нет ответа за ' + RES_MS / 1000 + ' с'}), RES_MS);
        send();
      });
    }

    // ---------- поиск ТВП на странице ----------
    const RAW_SLOT = /^\s*\|.*`!.+`.*\|\s*$/m;
    const isOurs = (el) => !!(el.closest && el.closest('.tos-box'));
    const codeOf = (pre) => pre.querySelector('code') || pre;

    function markers() {
      const out = [];
      for (const t of document.querySelectorAll('table')) {
        if (isOurs(t)) continue;
        if ([...t.querySelectorAll('code')].some((c) => c.textContent.trim().startsWith('!'))) out.push({el: t, raw: false});
      }
      for (const p of document.querySelectorAll('pre')) {
        if (isOurs(p) || p.closest('table')) continue;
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
      return c ? '`' + c.textContent.trim() + '`' : td.textContent.replace(/\s+/g, ' ').trim();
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
      if (!r.ok) { say(''); q(box, '.sum').textContent = '💥 ' + r.error; return; }
      say(`готово, ${new Date().toLocaleTimeString()}`);
      q(box, '.sum').textContent = r.result.summary + `\nисточник: ${source}`;
      const rows = r.result.results || [];
      // «копировать сводку» — коротко, для пересылки модели: строки 📊 и провалы. «копировать всё» — для диагностики.
      const fails = rows.filter((x) => !x[4]).map(([t, n, slot, shown]) => `[${t}] строка ${n}: \`${slot}\` → ${shown}`);
      const short = r.result.summary + (fails.length ? '\n' + fails.join('\n') : '');
      const full = () => [q(box, '.sum').textContent, '', '— слоты —', q(box, '.det').textContent, '', '— что мост отправил —', q(box, '.sent').textContent].join('\n');
      const btnCopy = (cls, text) => { const b = q(box, cls); b.hidden = false; b.onclick = () => { copyOut(typeof text === 'function' ? text() : text); say('скопировано'); }; };
      btnCopy('.cs', short); btnCopy('.ca', full);
      const det = q(box, 'details');
      det.hidden = !rows.length;
      q(box, '.det').textContent = rows.map(([t, n, slot, shown, ok, why]) =>
        `${ok ? '✓' : '✗'} [${t}] ${n}: ${slot}  →  ${shown}${why && why !== shown ? '  (' + why + ')' : ''}`).join('\n') +
        (r.result.journal ? `\njournal = ${r.result.journal}` : '');
    }

    // ---------- диагностика и анализ страницы ----------
    function diagText() {
      const now = Date.now();
      const keys = typeof GM_listValues === 'function' ? GM_listValues() : null;
      return [
        `ТамперОС диагностика · ${new Date().toISOString()} · ${location.href}`,
        `скрипт: ${typeof GM_info !== 'undefined' ? GM_info.script.version + ' · ' + GM_info.scriptHandler + ' ' + GM_info.version : '?'}`,
        `адрес машины: ${machineUrl}`,
        `пульс: ${hb ? `host=${hb.host} state=${hb.state} возраст=${now - hb.t} мс (${alive() ? 'живой' : 'старый'})` : 'нет'}`,
        `авто-прогон здесь: ${isAuto() ? 'вкл' : 'выкл'}`,
        `перехват: ${capRe ? 'шаблон ' + capRe : 'авто'}; потоков поймано ${CAPS.length}${CAPS.length ? ': ' + CAPS.map((c) => `#${c.id} ${shortUrl(c.url)} ${c.done ? c.bytes + ' байт' : 'идёт'}`).join(', ') : ''}`,
        keys ? `ключи хранилища: ${keys.join(', ')}` : '',
        '', '— журнал этой вкладки —', ...LOG,
      ].filter((x) => x !== '').join('\n');
    }
    // Путь в DOM, как в диагностике hx: элемент и его предки снизу вверх, с id/class/role/aria-label/data-*.
    const cut = (x, n) => (x.length > n ? x.slice(0, n) + ' …[' + x.length + ']' : x);
    function attrs(e, re) {
      return Array.from(e.attributes).filter((a) => re.test(a.name)).map((a) => `[${a.name}="${cut(a.value, 100)}"]`).join('');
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
      const out = [`ТамперОС анализ страницы · ${new Date().toISOString()} · ${location.origin + location.pathname}`];
      const all = (sel) => Array.from(document.querySelectorAll(sel)).filter((e) => !isOurs(e));
      out.push(`на странице: <pre> ${all('pre').length}, <table> ${all('table').length}, <code> ${all('code').length}`);
      const ms = markers(), cs = clusters();
      out.push(`маркеров ТВП: ${ms.length} (таблиц со слотами ${ms.filter((m) => !m.raw).length}, блоков кода ${ms.filter((m) => m.raw).length}); документов: ${cs.length}`);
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
      // область чата: самая большая прокручиваемая, деревом с короткими текстами (как в hx)
      const chat = all('*').filter((e) => e.scrollHeight > e.clientHeight + 4 && /auto|scroll/.test(getComputedStyle(e).overflowY))
        .sort((a, b) => b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0] || document.querySelector('main') || document.body;
      out.push('', 'область чата: ' + hxPath(chat));
      let left = 260;
      const tree = (e, d) => {
        if (left-- <= 0 || /^(script|style|svg)$/i.test(e.tagName) || isOurs(e)) return;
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
    const copyOut = (t) => { try { if (typeof GM_setClipboard === 'function') GM_setClipboard(t, 'text'); else navigator.clipboard.writeText(t); } catch (_) {} };
    let panel = null;
    function showPanel(kind) {
      if (!panel) {
        panel = document.createElement('div');
        panel.className = 'tos-box';
        panel.style.cssText = 'all:initial;position:fixed;right:10px;bottom:10px;z-index:2147483647;';
        const sh = panel.attachShadow({mode: 'open'});
        sh.innerHTML = `<style>
          .w{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;width:min(60em,90vw);background:#fff;color:#111;border:2px solid #6a6;border-radius:8px;padding:8px;box-shadow:0 4px 20px #0006}
          @media (prefers-color-scheme: dark){.w{background:#111;color:#cfc}}
          pre{white-space:pre-wrap;max-height:60vh;overflow:auto;margin:6px 0;border:1px solid #8884;padding:4px}
          button{font:inherit;cursor:pointer;margin-right:6px}
        </style><div class="w"><b>ТамперОС</b>
          <button class="d">диагностика</button><button class="p">анализ страницы</button><button class="f">поток</button><button class="r">● запись изменений</button><button class="h">снять подсветку</button>
          <button class="c">скопировать</button><button class="s">сохранить в /home машины</button><button class="x">закрыть</button>
          <span class="st"></span><pre class="t"></pre></div>`;
        document.body.appendChild(panel);
        const $ = (c) => sh.querySelector(c);
        $('.d').onclick = () => fill('diag'); $('.p').onclick = () => fill('page'); $('.f').onclick = () => fill('stream');
        $('.r').onclick = () => { if (rec) stopRec('остановлено кнопкой'); else startRec(); };
        $('.h').onclick = unmark;
        $('.x').onclick = () => { panel.remove(); panel = null; logSubs.delete(live); };
        $('.c').onclick = () => { copyOut($('.t').textContent); $('.st').textContent = 'скопировано'; };
        $('.s').onclick = async () => {
          const name = `tamperos-diag/${location.host}-${new Date().toISOString().replace(/[:.]/g, '-')}-${panel.kind}.txt`;
          $('.st').textContent = 'сохраняю…';
          const r = await request('save', $('.t').textContent, (x) => { $('.st').textContent = x; }, {path: name});
          $('.st').textContent = r.ok ? `сохранено: /home/${name}` : '💥 ' + r.error;
        };
      }
      fill(kind);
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
        const st = panel && panel.shadowRoot.querySelector('.st');
        if (st) st.textContent = `запись: ${Math.round((Date.now() - t0) / 1000)} с, узлов с изменениями ${stats.size}`;
        if (stats.size && Date.now() - last > QUIET_MS) stopRec(`тишина ${QUIET_MS / 1000} с`);
        else if (Date.now() - t0 > MAX_MS) stopRec('лимит ' + MAX_MS / 1000 + ' с');
      }, 500);
      rec = {mo, tick, stats, t0, ctl0};
      L('запись изменений DOM начата');
      if (panel) { panel.kind = 'rec'; panel.shadowRoot.querySelector('.t').textContent = 'Запись идёт. Сгенерируй ответ в чате (или нажми «Продолжить»), запись сама встанет после тишины.'; }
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
      copyOut(text);
      L(`запись: ${stats.size} узлов, ${ctl.length} кнопок`);
      if (!panel) showPanel('diag');
      panel.kind = 'rec';
      panel.shadowRoot.querySelector('.t').textContent = text;
      panel.shadowRoot.querySelector('.st').textContent = 'готово, скопировано: красное — поток, синее — блоки, оранжевое — кнопки';
    }

    const live = (line) => { if (panel && panel.kind === 'diag') panel.shadowRoot.querySelector('.t').textContent += '\n' + line; };
    function fill(kind) {
      panel.kind = kind;
      panel.shadowRoot.querySelector('.st').textContent = '';
      const t = panel.shadowRoot.querySelector('.t');
      if (kind === 'diag') { t.textContent = diagText(); logSubs.add(live); return; }
      logSubs.delete(live);
      if (kind === 'stream') { const x = streamText(); t.textContent = x; copyOut(x); panel.shadowRoot.querySelector('.st').textContent = 'скопировано в буфер'; return; }
      t.textContent = 'анализирую…';
      return pageText().then((x) => { t.textContent = x; copyOut(x); panel.shadowRoot.querySelector('.st').textContent = 'скопировано в буфер'; });
    }

    // ---------- плавающее окно ----------
    // Перетаскивается за заголовок, сворачивается в полоску, прячется (вернуть: меню «ТамперОС: окно»).
    // Положение и состояние запоминаются для каждого сайта. Внутри вживую: перехваченные потоки, документы ТВП
    // из потоков и со страницы с кнопкой ▶ (прогон не зависит от того, нашлась ли кнопка в DOM), журнал.
    // Само появляется, только когда пойман поток или найден документ, чтобы не мешать на обычных сайтах.
    const WKEY = 'tos.win.' + location.host;
    let win = null, wstate = Object.assign({x: null, y: 80, collapsed: false, hidden: false, tab: 'streams', opened: false}, GM_getValue(WKEY, {}));
    const saveW = () => GM_setValue(WKEY, wstate);
    const docBoxes = new Map();   // ключ документа → коробка прогона в окне
    function toggleWin() {
      wstate.hidden = !!(win && !wstate.hidden && win.isConnected); wstate.opened = true; saveW();
      if (!wstate.hidden) { ensureWin(true); renderWin(); } else if (win) win.style.display = 'none';
    }
    function ensureWin(force) {
      if (win && win.isConnected) { win.style.display = wstate.hidden ? 'none' : ''; return win; }
      if (!force && wstate.hidden) return null;
      win = document.createElement('div');
      win.className = 'tos-box';
      const x = wstate.x == null ? Math.max(0, innerWidth - 470) : wstate.x;
      win.style.cssText = `all:initial;position:fixed;z-index:2147483647;left:${x}px;top:${wstate.y}px;`;
      const sh = win.attachShadow({mode: 'open'});
      sh.innerHTML = `<style>
        .w{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;width:450px;max-width:95vw;background:#fff;color:#111;border:2px solid #6a6;border-radius:8px;box-shadow:0 4px 20px #0006;overflow:hidden}
        @media (prefers-color-scheme: dark){.w{background:#111;color:#cfc}}
        .hd{cursor:grab;background:#6a6;color:#fff;padding:3px 6px;display:flex;gap:6px;align-items:center;user-select:none;touch-action:none}
        .hd .t{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
        .hd button{font:inherit;cursor:pointer;background:#fff3;color:#fff;border:0;border-radius:3px;padding:0 6px}
        .tabs{display:flex;gap:4px;padding:4px 6px;border-bottom:1px solid #8884}
        .tabs button{font:inherit;cursor:pointer}
        .tabs button.on{font-weight:bold;text-decoration:underline}
        .bd{max-height:60vh;overflow:auto;padding:4px 6px}
        .it{border-bottom:1px dashed #8886;padding:4px 0}
        .it pre{white-space:pre-wrap;margin:2px 0;max-height:12em;overflow:auto;opacity:.85}
        .muted{opacity:.6}
      </style><div class="w"><div class="hd"><span class="t">ТамперОС</span><button class="min" title="свернуть">_</button><button class="cls" title="спрятать (вернуть: меню Tampermonkey → ТамперОС: окно)">×</button></div>
        <div class="main"><div class="tabs"><button data-t="streams">потоки</button><button data-t="docs">документы ТВП</button><button data-t="hx">hx</button><button data-t="log">журнал</button><button class="rep">отчёты…</button></div>
        <div class="bd"><div class="p streams"></div><div class="p docs"></div><div class="p hx"></div><pre class="p log"></pre></div></div></div>`;
      document.documentElement.appendChild(win);
      const $ = (c) => sh.querySelector(c), hd = $('.hd');
      let grab = null;
      hd.addEventListener('pointerdown', (e) => { if (e.target.tagName === 'BUTTON') return; const r = win.getBoundingClientRect(); grab = [e.clientX - r.left, e.clientY - r.top]; hd.setPointerCapture(e.pointerId); e.preventDefault(); });
      hd.addEventListener('pointermove', (e) => {
        if (!grab) return;
        wstate.x = Math.min(Math.max(0, e.clientX - grab[0]), innerWidth - 60);
        wstate.y = Math.min(Math.max(0, e.clientY - grab[1]), innerHeight - 24);
        win.style.left = wstate.x + 'px'; win.style.top = wstate.y + 'px';
      });
      const drop = () => { if (grab) { grab = null; saveW(); } };
      hd.addEventListener('pointerup', drop); hd.addEventListener('pointercancel', drop);
      $('.min').onclick = () => { wstate.collapsed = !wstate.collapsed; saveW(); renderWin(); };
      $('.cls').onclick = () => { wstate.hidden = true; saveW(); win.style.display = 'none'; };
      sh.querySelectorAll('.tabs button[data-t]').forEach((b) => { b.onclick = () => { wstate.tab = b.dataset.t; saveW(); renderWin(); }; });
      $('.rep').onclick = () => showPanel('page');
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
      const any = CAPS.length || clusters().length;
      if (!win && !(any && !wstate.hidden)) return;
      if (!ensureWin(false)) return;
      const sh = win.shadowRoot;
      sh.querySelector('.main').style.display = wstate.collapsed ? 'none' : '';
      sh.querySelectorAll('.tabs button[data-t]').forEach((b) => b.classList.toggle('on', b.dataset.t === wstate.tab));
      sh.querySelectorAll('.p').forEach((p) => { p.style.display = p.classList.contains(wstate.tab) ? '' : 'none'; });
      const cs = clusters(), sd = streamDocs();
      sh.querySelector('.t').textContent = `ТамперОС · перехват: ${capWhat || 'нет'} · потоков ${CAPS.length} · документов ${sd.length + cs.length} · пульс ${alive() ? hb.state : 'нет'}`;
      if (wstate.collapsed) return;
      if (wstate.tab === 'streams') {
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
          items.push({key: 'd' + i + ':' + serialize(root).length, label: 'страница, документ ' + (i + 1), get: () => pick(root, serialize(root)), doc: serialize(root)});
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
            q(b, '.go').onclick = () => run(b, x.get());
            docBoxes.set(x.key, b);
          }
        }
      } else if (wstate.tab === 'hx') {
        hxPanel(sh.querySelector('.hx'));
      } else if (wstate.tab === 'log') {
        const l = sh.querySelector('.log');
        if (!l.textContent) l.textContent = LOG.join('\n') + '\n';
      }
    }
    setInterval(() => { try { renderWin(); } catch (e) { L('окно: ' + e); } }, 1000);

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
    const SELX = {
      assistant: '.msg-assistant, [data-message-author-role="assistant"], [data-role="assistant"], [data-testid*="assistant"], .message.assistant, .assistant-message',
      user: '.msg-user, [data-message-author-role="user"], [data-role="user"], [data-testid*="user-message"], .message.user, .user-message',
      stop: 'button[aria-label*="Stop" i], button[data-testid*="stop" i], button[title*="Stop" i], button[aria-label*="Стоп" i], button[title*="Стоп" i]',
      input: 'textarea, [contenteditable="true"]',
    };
    const hnorm = (x) => x.replace(/\s+/g, ' ').trim();
    function hhash(x) { let h = 5381; for (let i = 0; i < x.length; i++) h = ((h << 5) + h + x.charCodeAt(i)) | 0; return x.length + ':' + h; }
    const lastOfSel = (sel) => { const n = Array.from(document.querySelectorAll(sel)).filter((e) => !isOurs(e)); return n.length ? n[n.length - 1] : null; };
    function inputBox() {
      const n = Array.from(document.querySelectorAll(SELX.input)).filter((e) => !isOurs(e) && !e.readOnly &&
        !/system/i.test(e.id + (e.getAttribute('placeholder') || '')) && !e.closest(SELX.assistant) && !e.closest('[data-state="inactive"], [hidden]'));
      return n.length ? n[n.length - 1] : null;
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
    function pressSend(el) {
      const root = el.closest('form') || el.parentElement && el.parentElement.parentElement || document;
      const btns = Array.from(root.querySelectorAll('button')).filter((b) => !b.disabled && !isOurs(b));
      const name = (b) => (b.getAttribute('aria-label') || '') + ' ' + (b.title || '');
      const btn = btns.find((b) => /send|submit|отправ/i.test(name(b))) || btns.filter((b) => b.type === 'submit' && !/attach|upload|file|image/i.test(name(b))).pop();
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
    const hxSay = (t) => { hxStatus = t; L('hx: ' + t); };
    const generating = () => Array.from(document.querySelectorAll(SELX.stop)).some((b) => !isOurs(b));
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
    let hxStable = 0, hxSeen = '';
    setInterval(() => {
      if (!hx.session) return;
      const u = lastOfSel(SELX.user);                // сообщения человека — в журнал сессии, как в hx (/user)
      if (u) {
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
      const now = el ? hhash(vis(el)) : '';
      if (!now || generating()) { hxStable = 0; return; }
      if (now === hxSeen) hxStable++; else { hxSeen = now; hxStable = 0; }
      if (hxStable === 3) hxStep(true);
    }, 700);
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
        $('.lp').onchange = () => { hxLoop = $('.lp').checked; hxSteps = 0; hxSay(hxLoop ? 'петля: жду ответ модели' : 'петля выключена'); };
        $('.new').onclick = () => hxNew(); $('.stp').onclick = () => hxStep(false); $('.res').onclick = () => hxResume(); $('.go').onclick = () => hxGoOn();
      }
      const $ = (c) => box.querySelector(c);
      if ($('.lp').checked !== hxLoop) $('.lp').checked = hxLoop;
      $('.go').hidden = !hxLimit;
      $('.st').textContent = `${hx.session ? 'сессия ' + hx.session + ' · ' : ''}${hxStatus}`;
      $('.obs').textContent = hxLastObs ? cut(hxLastObs, 1500) : '';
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
    let pending = null;
    new MutationObserver((muts) => {
      if (muts.every((m) => isOurs(m.target.nodeType === 1 ? m.target : m.target.parentElement || document.body))) return;
      // Ждём 700 мс тишины, но не дольше 2 с: на странице может что-то меняться без конца
      // (таймер, анимация, «печатает…»), и тогда без этого поиск не запустился бы никогда.
      clearTimeout(pending);
      if (Date.now() - lastScan > 2000) scan(); else pending = setTimeout(scan, 700);
    }).observe(document.body, {childList: true, subtree: true, characterData: true});
    scan();

    function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
    // для тестов
    if (window.__TAMPEROS_TEST__) window.__tamperos_hx = {state: () => ({hxLoop, hxBusy, hxStatus, hxLastObs, hx}), hxNew, hxStep, setLoop: (v) => { hxLoop = v; }};
    if (window.__TAMPEROS_TEST__) window.__tamperos = {serialize, clusters, rootOf, markers, diagText, pageText, streamText, showPanel, startRec, stopRec, CAPS, pick, renderWin, toggleWin, getWin: () => win, wstate: () => wstate};
  }
})();
