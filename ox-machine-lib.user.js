// ==UserScript==
// @name         OxMachine Core
// @namespace    oxmachine
// @version      1.3.2
// @description  Isolated Pyodide/TVP computation machine as a library. No site hooks, no fetch wrapping, no UI. Exposes unsafeWindow.OxMachine.
// @updateURL    https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/ox-machine-lib.user.js
// @downloadURL  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/ox-machine-lib.user.js
// @match        *://*/*
// @noframes
// @run-at       document-start
// @resource     worker  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/worker.js
// @resource     runner  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/runner_tamperos.py
// @resource     hxzip   https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos2/hxbrowser.zip
// @grant        GM_getResourceText
// @grant        GM_getResourceURL
// @grant        unsafeWindow
// ==/UserScript==
// Library layer: owns Worker + Pyodide + IDBFS /home. Site adapters talk only to the OxMachine API.
(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const L = (m) => console.log('[oxmachine]', m);
  const listeners = new Set();
  const renderListeners = new Set();
  let domHandler = null;
  const status = () => ({version: '1.3.2', state: K.state, powered: !!K.powered, hibernated: !!K.hibernated, boots: K.boots, mode: kMode(), err: K.err, info: Object.assign({}, K.info)});
  const wantRender = () => { for (const f of listeners) try { f(status()); } catch (_) {} };

    const K = {w: null, state: 'не запущена', info: {}, seq: 0, waiting: new Map(), slot: null, slotTimer: null, ready: null, err: '', boots: 0, ib: null, powered: false, hibernated: false, woke: false};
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
    function kStart() {
      if (K.ready) return K.ready;
      K.boots++;
      K.ready = (async () => {
        K.powered = true;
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
            if (m.k === 'bootfail') { clearTimeout(t); reject(new Error('Pyodide не поднялся: ' + m.error)); }
          };
          try { K.ib = isolated() && typeof SharedArrayBuffer === 'function' ? new Int32Array(new SharedArrayBuffer(4)) : null; } catch (_) { K.ib = null; }
          L(`машина: режим ${kMode()} (crossOriginIsolated=${isolated()})`);
          w.postMessage({k: 'init', runner, hxzip, ib: K.ib ? K.ib.buffer : undefined}, hxzip ? [hxzip] : []);
        });
      })().catch((e) => { K.ready = null; K.err = e.message; K.powered = false; K.woke = false; K.hibernated = false; if (K.w) { K.w.terminate(); K.w = null; } kSay('ошибка: ' + e.message); throw e; });
      return K.ready;
    }
    function onWorker(e) {
      const m = e.data;
      if (m.k === 'render') {
        for (const f of renderListeners) try { f({content: m.content, title: m.title || '', mime: m.mime || 'text/plain'}); } catch (_) {}
        return;
      }
      if (m.k === 'domreq') {
        const reply = (r) => { try { K.w && K.w.postMessage({k: 'domres', id: m.id, result: r || {ok: false, error: 'DOM: пустой ответ'}}); } catch (_) {} };
        if (!domHandler) { reply({ok: false, error: 'DOM: адаптер не подписан (onDom)'}); return; }
        try {
          const r = domHandler({op: m.op, payload: m.payload || {}});
          if (r && typeof r.then === 'function') r.then(reply, (e) => reply({ok: false, error: String(e && e.message || e)}));
          else reply(r);
        } catch (e) { reply({ok: false, error: String(e && e.message || e)}); }
        return;
      }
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
        // При первом обращении к проснувшейся машине восстанавливаем гибернацию один раз
        if (kind !== 'wake' && kind !== 'hibernate' && kind !== 'wipe' && !K.woke) await request('wake');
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
        if (kind === 'read' || kind === 'ls' || kind === 'zip' || kind === 'unzip' ||
            kind === 'ensure' || kind === 'http' || kind === 'defs' || kind === 'write' ||
            kind === 'wake' || kind === 'hibernate' || kind === 'wipe') {
          const r = await kCall((extra && extra.msg) || {k: kind}, (extra && extra.transfer) || []);
          if (r.k === 'done') {
            if (kind === 'wake') { K.powered = true; K.woke = true; K.hibernated = false; }
            if (kind === 'hibernate') { K.hibernated = true; K.powered = false; K.woke = false; }
            if (kind === 'wipe') { K.hibernated = false; K.woke = false; }
            return {ok: true, result: r};
          }
          if (r.k === 'killed') { if (kind === 'wake') { K.powered = false; K.woke = false; } return {ok: false, error: 'машина остановлена по таймауту'}; }
          if (kind === 'wake') { K.powered = false; K.woke = false; }
          const err = String(r.error || ('машина: ' + kind + ' не ответила'));
          if (/неизвестная команда (wake|hibernate|wipe)/.test(err))
            return {ok: false, error: 'ресурс worker.js устарел (нет команды ' + kind + '): переустанови ox-machine-lib по raw-ссылке из README'};
          return {ok: false, error: err};
        }
        throw new Error('неизвестный вид запроса ' + kind);
      } catch (e) { return {ok: false, error: e.message || String(e)}; }
    }

  function stop() {
    if (K.w) K.w.terminate();
    K.w = null; K.ready = null; K.slot = null;
    K.powered = false; K.hibernated = false; K.woke = false;
    clearTimeout(K.slotTimer);
    for (const [id, cb] of K.waiting) cb({k: 'killed', id, slot: null});
    K.waiting.clear();
    kSay('выключена');
  }
  const val = (r) => { if (!r.ok) throw new Error(r.error); return r.result; };
  W.OxMachine = Object.freeze({
    runTvp: (doc) => request('tvp', doc),
    save: (path, text) => request('save', text, null, {path}),
    read: (path) => request('read', null, null, {msg: {k: 'read', path}}).then((r) => val(r).text),
    ls: () => request('ls', null, null, {msg: {k: 'ls'}}).then((r) => val(r).files),
    zip: () => request('zip', null, null, {msg: {k: 'zip'}}).then((r) => val(r).data),
    unzip: (data) => request('unzip', null, null, {msg: {k: 'unzip', data}, transfer: [data]}),
    // Пакеты: ensure('numpy','pandas'), ensure('date'), ensure('plot'), ensure('full')
    ensure: (pkgs) => request('ensure', null, null, {msg: {k: 'ensure', packages: pkgs}}),
    // HTTP из воркера через pyodide.http.pyfetch (только CORS-разрешённые / внешние URL)
    http: (method, url, body, headers) => request('http', null, null,
      {msg: {k: 'http', method: method || 'GET', url, body, headers}}).then((r) => val(r).http),
    // Библиотека !def в /home/tos_defs.py: defs('list'|'set'|'add'|'clear', text)
    defs: (op, text) => request('defs', null, null, {msg: {k: 'defs', op: op || 'list', text}}),
    // Гибернация: проснуться (загрузить снимок + пакеты), снять снимок, очистить /home
    wake: () => request('wake', null, null, {msg: {k: 'wake'}}),
    hibernate: () => request('hibernate', null, null, {msg: {k: 'hibernate'}}),
    wipe: () => request('wipe', null, null, {msg: {k: 'wipe'}}),
    // Персистентное состояние в /home/tos_state.json (IDBFS, переживает перезагрузку)
    saveState: (obj) => request('save', JSON.stringify(obj, null, 2), null, {path: 'tos_state.json'}),
    loadState: () => request('read', null, null, {msg: {k: 'read', path: 'tos_state.json'}}).then((r) => {
      if (!r.ok) return null;
      try { return JSON.parse(r.result.text); } catch (_) { return null; }
    }),
    // Мост рендера: воркер шлёт {k:'render'}, главный поток подписывается через onRender
    render: (content, title, mime) => {
      const p = {content: String(content), title: title || '', mime: mime || 'text/plain'};
      for (const f of renderListeners) try { f(p); } catch (_) {}
      return p;
    },
    onRender: (cb) => { renderListeners.add(cb); return () => renderListeners.delete(cb); },
    // DOM-мост: адаптер подписывается на запросы воркера find/fill/templates/clear
    onDom: (cb) => { domHandler = typeof cb === 'function' ? cb : null; return () => { if (domHandler === cb) domHandler = null; }; },
    hx: (opts) => request('hx', null, null, {hx: opts || {}}),
    status,
    onStatus: (cb) => { listeners.add(cb); return () => listeners.delete(cb); },
    stop
  });
  const mark = () => { try { document.documentElement.setAttribute('data-oxmachine', '1'); } catch (_) {} };
  if (document.documentElement) mark(); else document.addEventListener('DOMContentLoaded', mark, {once: true});
  L('library ready (lazy Pyodide; first runTvp() boots the worker)');
})();
