// ТамперОС: главный поток страницы машины.
// Держит воркер (worker.js), считает таймаут слота, кормит UI и отвечает хост-скрипту
// Tampermonkey на этой же странице через window.postMessage (JSON-строки).
//   хост → страница: {tos:'hello'} | {tos:'req', id, kind:'tvp', doc}
//   страница → хост: {tos:'state', state, info} | {tos:'res', id, ok, result|error}
'use strict';
(() => {
  const params = new URLSearchParams(location.search);
  // Прерывание через SharedArrayBuffer вместо убийства воркера: опция, по умолчанию выключена.
  const WANT_INTERRUPT = params.get('interrupt') === '1';
  const GRACE_MS = 1000; // сколько ждать прерывания, прежде чем всё же убить воркер

  const $ = (id) => document.getElementById(id);
  const log = (s) => {
    const el = $('log');
    el.textContent = `[${new Date().toLocaleTimeString()}] ${s}\n` + el.textContent.slice(0, 20000);
  };

  let w = null, ib = null, seq = 0, waiting = new Map(), slot = null, slotTimer = null;
  let state = 'loading', info = {};

  function setState(s, extra) {
    state = s; Object.assign(info, extra || {});
    $('state').textContent = s + (info.version ? ` · Pyodide ${info.version}` : '') +
      (info.interrupt ? ' · прерывание' : ' · таймаут = перезапуск воркера');
    tellHost({tos: 'state', state, info});
  }

  function tellHost(obj) { window.postMessage(JSON.stringify(obj), location.origin); }

  function startWorker() {
    w = new Worker('worker.js');
    ib = (WANT_INTERRUPT && self.crossOriginIsolated) ? new Int32Array(new SharedArrayBuffer(4)) : null;
    w.onmessage = onWorker;
    w.onerror = (e) => { log('ошибка воркера: ' + (e.message || e)); };
    setState('loading', {version: null, interrupt: !!ib});
    w.postMessage({k: 'init', ib: ib ? ib.buffer : undefined});
  }

  function onWorker(e) {
    const m = e.data;
    if (m.k === 'ready') { setState('ready', {version: m.version, interrupt: m.interrupt}); log('машина готова'); refreshFiles(); return; }
    if (m.k === 'bootfail') { setState('broken'); log('Pyodide не поднялся: ' + m.error); return; }
    if (m.k === 'slot') {
      slot = m;
      clearTimeout(slotTimer);
      slotTimer = setTimeout(onSlotTimeout, m.t * 1000);
      return;
    }
    if (m.k === 'slotend') { clearTimeout(slotTimer); slot = null; return; }
    const cb = waiting.get(m.id);
    if (cb) { waiting.delete(m.id); cb(m); }
    if (!waiting.size && state === 'busy') setState('ready');
  }

  function onSlotTimeout() {
    if (ib) {
      Atomics.store(ib, 0, 2); // SIGINT → KeyboardInterrupt в слоте
      slotTimer = setTimeout(restart, GRACE_MS);
    } else restart();
  }

  function restart() {
    const s = slot; slot = null;
    log(`таймаут слота ${s ? `[${s.table}] строка ${s.n}, >${s.t}s` : ''}: воркер остановлен, поднимаю новый`);
    w.terminate();
    for (const [id, cb] of waiting) cb({k: 'killed', id, slot: s});
    waiting.clear();
    startWorker();
  }

  function call(msg, transfer) {
    return new Promise((res) => {
      const id = ++seq; waiting.set(id, res);
      if (state === 'ready') setState('busy');
      w.postMessage({...msg, id}, transfer || []);
    });
  }

  // Ответ на ТВП-запрос в виде, который рисует мост.
  async function runTvp(doc) {
    const r = await call({k: 'tvp', doc});
    if (r.k === 'done') return {summary: r.summary, results: r.results, journal: r.journal};
    if (r.k === 'killed') {
      const s = r.slot || {};
      return {summary: `⏱ [${s.table}] строка ${s.n}: timeout >${s.t}s — в браузере таймаут останавливает воркер, ` +
        `остаток прогона потерян\n📊 total: прогон прерван`, results: [], journal: '', killed: true};
    }
    return {summary: '💥 машина: ' + r.error + '\n📊 total: 0/0', results: [], journal: ''};
  }

  // Харнесс hx: операция new/step/resume/user/go_on над сессией (см. hxbrowser/tos_hx.py).
  async function runHx(a) {
    const r = await call({k: 'hx', op: a.op, sid: a.sid, goal: a.goal, reply: a.reply, text: a.text, contract: a.contract, again: a.again});
    if (r.k === 'done') { refreshFiles(); return {summary: 'hx ' + a.op, hx: r.hx}; }
    if (r.k === 'killed') return {summary: 'hx: шаг остановлен по таймауту, машина перезапущена (переменные ядра потеряны)', hx: {kind: 'killed'}};
    throw new Error(r.error || 'hx не ответил');
  }

  // Запросы от хост-скрипта Tampermonkey.
  window.addEventListener('message', async (e) => {
    if (e.origin !== location.origin || typeof e.data !== 'string' || !e.data.startsWith('{"tos"')) return;
    let m; try { m = JSON.parse(e.data); } catch (_) { return; }
    if (m.tos === 'log') { log('скрипт: ' + m.text); return; }
    if (m.tos === 'hello') { tellHost({tos: 'state', state, info}); $('host').textContent = 'скрипт Tampermonkey на связи'; return; }
    if (m.tos !== 'req') return;
    log(`запрос ${m.id} с ${m.from || '?'}: ${m.kind}, ${String(m.doc || '').length} символов`);
    try {
      let result;
      if (m.kind === 'tvp') result = await runTvp(m.doc);
      else if (m.kind === 'save') result = await saveText(m.path, m.doc);
      else if (m.kind === 'hx') result = await runHx(m.hx || {});
      else throw new Error('неизвестный вид запроса ' + m.kind);
      log(`ответ ${m.id}: ${result.summary.split('\n').slice(-1)[0]}`);
      tellHost({tos: 'res', id: m.id, ok: true, result});
    } catch (err) {
      tellHost({tos: 'res', id: m.id, ok: false, error: String(err && err.message || err)});
    }
  });

  // Файл от моста (диагностика, анализ страницы) в /home.
  async function saveText(p, text) {
    const clean = String(p || 'tamperos-diag/note.txt').replace(/^\/+/, '');
    if (clean.split('/').includes('..')) throw new Error('плохой путь ' + p);
    const data = new TextEncoder().encode(String(text)).buffer;
    const r = await call({k: 'put', files: [{path: clean, data}]}, [data]);
    if (r.k !== 'done') throw new Error(r.error || 'не записалось');
    refreshFiles();
    return {summary: 'сохранено: /home/' + clean, results: [], journal: ''};
  }

  // ---- файлы /home ----
  async function refreshFiles() {
    const r = await call({k: 'ls'});
    const files = r.files || [];
    $('files').textContent = files.length
      ? files.map(([p, n]) => `${p}  (${n} б)`).join('\n') : '(пусто)';
  }

  async function putFiles(list) {
    const files = [];
    for (const f of list) files.push({path: f.webkitRelativePath || f.name, data: await f.arrayBuffer()});
    const r = await call({k: 'put', files}, files.map((f) => f.data));
    log(r.k === 'done' ? `загружено файлов: ${r.count}` : 'ошибка загрузки: ' + r.error);
    refreshFiles();
  }

  $('upDir').onchange = (e) => putFiles(e.target.files);
  $('upFiles').onchange = (e) => putFiles(e.target.files);
  $('upZip').onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    const data = await f.arrayBuffer();
    const r = await call({k: 'unzip', data}, [data]);
    log(r.k === 'done' ? `распаковано записей: ${r.count}` : 'ошибка zip: ' + r.error);
    refreshFiles();
  };
  $('downZip').onclick = async () => {
    const r = await call({k: 'zip'});
    if (r.k !== 'done') return log('ошибка zip: ' + r.error);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([r.data], {type: 'application/zip'}));
    a.download = `tamperos-home-${new Date().toISOString().slice(0, 10)}.zip`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  };
  $('runPy').onclick = async () => {
    const r = await call({k: 'py', code: $('code').value});
    $('out').textContent = r.k === 'done' ? (r.out + (r.value ? '→ ' + r.value : '')) :
      r.k === 'killed' ? '⏱ остановлено' : '💥 ' + r.error;
    refreshFiles();
  };

  // ---- старт ----
  $('coi').textContent = self.crossOriginIsolated ? 'да' : 'нет (SharedArrayBuffer недоступен; прерывание не работает)';
  if (navigator.storage && navigator.storage.persist) {
    navigator.storage.persist().then((ok) => { $('persist').textContent = ok ? 'да' : 'нет (браузер может стереть /home при нехватке места)'; });
  } else $('persist').textContent = 'API нет';
  startWorker();
})();
