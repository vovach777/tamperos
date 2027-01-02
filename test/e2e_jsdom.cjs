// Сквозной тест без браузера: «вкладки» jsdom с поддельным хранилищем Tampermonkey. На каждой — настоящий
// tamperos.user.js; его машина — настоящий worker.js в node worker_threads (см. node_worker_shim.cjs), который
// скрипт поднимает сам прямо на странице (0.4.0: никакой вкладки машины).
// Чего тест НЕ проверяет: реальный Tampermonkey (синхронизация хранилища между вкладками),
// coi-serviceworker, IndexedDB браузера, CSP настоящих сайтов.
const { JSDOM } = require('jsdom');
require('fake-indexeddb/auto');                       // IndexedDB «сайта»: общая для вкладок одного процесса, как у браузера
const { Worker: NodeWorker } = require('worker_threads');
const fs = require('fs'), path = require('path');
const here = __dirname, root = path.join(here, '..'), machineDir = root, docsDir = path.join(here, 'docs');
const USER = fs.readFileSync(process.env.TAMPEROS_USER || path.join(root, 'tamperos.user.js'), 'utf8');

// ---- поддельное хранилище Tampermonkey, общее для «вкладок» ----
const store = new Map(); const listeners = new Map(); let lid = 0; const openedTabs = [];
function gmFor(tabName, win) {
  const clone = (v) => v === undefined ? undefined : JSON.parse(JSON.stringify(v));
  const fire = (k, o, n) => { for (const [, l] of listeners) if (l.key === k) setTimeout(() => l.cb(k, clone(o), clone(n), l.tab !== tabName), 0); };
  return {
    GM_getValue: (k, d) => store.has(k) ? clone(store.get(k)) : d,
    GM_setValue: (k, v) => { const o = store.get(k); store.set(k, clone(v)); fire(k, o, v); },
    GM_deleteValue: (k) => { const o = store.get(k); store.delete(k); fire(k, o, undefined); },
    GM_addValueChangeListener: (k, cb) => { const id = ++lid; listeners.set(id, { key: k, cb, tab: tabName }); return id; },
    GM_removeValueChangeListener: (id) => listeners.delete(id),
    GM_getResourceText: (n) => fs.readFileSync(path.resolve(machineDir, { worker: 'worker.js', runner: 'runner_tamperos.py', vosworker: process.env.VOS_WORKER_FILE || '/home/claude/try046/root/mach/machworker.js' }[n]), 'utf8'),
    GM_getResourceURL: () => null,                   // hxbrowser.zip воркер возьмёт сам (fetch в node_worker_shim)
    GM_registerMenuCommand: (name, fn) => { (globalThis.__menu || (globalThis.__menu = {}))[name] = fn; },
    GM_setClipboard: (t) => { if (win && win.__clipSink) win.__clipSink(t); },
    GM_listValues: () => [...store.keys()],
  };
}
// Tampermonkey с @grant запускает скрипт в песочнице: его `window` — обёртка, а не окно страницы.
// Поэтому e.source у сообщения от страницы !== window скрипта. Эмулируем это Proxy-окном.
function runUserscript(w, src) {
  const gm = Object.keys(gmFor('x')).filter((k) => k.startsWith('GM_'));
  const sandboxWin = new Proxy(w, {
    get: (t, k) => { const v = t[k]; return typeof v === 'function' && !/^[A-Z]/.test(String(k)) ? v.bind(t) : v; },
    set: (t, k, v) => { t[k] = v; return true; },
  });
  const f = new w.Function('window', ...gm, src);
  f(sandboxWin, ...gm.map((k) => w[k]));
}
// коробки прогонов на странице (окно ТамперОС и панель отчётов — тоже .tos-box, но без .sum)
const runBoxes = (doc) => [...doc.querySelectorAll('.tos-box')].filter((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum'));
function tab(name, url, html) {
  const dom = new JSDOM(html, { url, runScripts: 'outside-only', pretendToBeVisual: true });
  const w = dom.window;
  Object.assign(w, gmFor(name, w));
  // jsdom не ставит event.source у window.postMessage (в браузере source === window): чиним только в тесте.
  w.postMessage = (data, origin) => setTimeout(() => w.dispatchEvent(new w.MessageEvent('message', { data, origin: w.location.origin, source: w })), 0);
  w.alert = (s) => console.log(`[${name}] alert: ${s}`); w.prompt = () => null;
  w.indexedDB = globalThis.indexedDB;
  const blobs = new Map(); let nb = 0;
  w.URL.createObjectURL = (b) => { const id = 'blob:tamperos-test-' + (++nb); blobs.set(id, b); return id; }; w.URL.revokeObjectURL = () => {};
  w.__workers = 0;
  // воркер по тексту blob: машина vos.js (vosworker.js, файлы vos.js с диска, test/vos_node.cjs) или Pyodide (worker.js)
  w.Worker = class {
    constructor(url) {
      w.__workers++;
      this.q = [];
      const b = blobs.get(url);
      (b && b.text ? b.text() : Promise.resolve('')).then((src) => {
        if (this.dead) return;
        if (/ТамперОС: пробы разрешений сайта/.test(src)) {
          w.__probes = (w.__probes || 0) + 1;
          this.w = new NodeWorker(path.join(here, 'probe_shim.cjs'), { workerData: { src, net: w.__probeNet || 'ok' } });
          this.w.on('message', (d) => this.onmessage && this.onmessage({ data: d }));
          this.w.on('error', (e) => this.onerror && this.onerror(e));
          for (const [m, t] of this.q) this.w.postMessage(m, t);
          this.q = null; return;
        }
        const vos = /Машина vos\.js для ТамперОС|machworker\.js — машина vos\.js/.test(src);
        this.w = vos ? new NodeWorker(path.join(here, 'vos_node.cjs'), { workerData: { failNet: !!w.__failBoot, dir: process.env.VOS_DIR || '/home/claude/try046/root', worker: process.env.VOS_WORKER_FILE || (/machworker\.js — машина/.test(src) ? '/home/claude/try046/root/mach/machworker.js' : '') } })
          : (() => { throw new Error('tos4: воркер не машины vos.js (Pyodide в tos4 нет)'); })();
        this.w.on('message', (d) => this.onmessage && this.onmessage({ data: d }));
        this.w.on('error', (e) => this.onerror && this.onerror(e));
        for (const [m, t] of this.q) this.w.postMessage(m, t);
        this.q = null;
      });
    }
    postMessage(m, t) { if (this.w) this.w.postMessage(m, t); else this.q.push([m, t]); }
    terminate() { this.dead = true; if (this.w) this.w.terminate(); }
  };
  return w;
}

// Чат с моделью «по сценарию» и харнесс hx в петле: New → стартовый текст в поле → отправка → ответ потоком →
// машина выполняет шаг по контракту v3 → наблюдение уходит в чат (send) → следующий ответ → DONE.
async function hxChat(ok) {
  // tos4: hx v3 работает на Pyodide и остался в tos3; здесь вкладки нет, запрос hx честно отвечает отказом
  const X = tab('hxchat', 'https://hxchat.example/chat', '<!doctype html><body><form><textarea id="in"></textarea></form></body>');
  X.__TAMPEROS_TEST__ = true;
  store.set('tos.win.hxchat.example', { tab: 'hx', opened: true });
  runUserscript(X, USER);
  X.__tamperos.toggleWin();
  const sh = X.__tamperos.getWin().shadowRoot;
  const r = await X.__tamperos_k.request('hx', '', () => {}, { hx: { op: 'new' } });
  const c1 = !sh.querySelector('.tabs button[data-t="hx"]') && X.__tamperos.wstate().tab === 'loop' && !r.ok && /tos3/.test(r.error) && X.__workers === 0;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `hx v3 в tos4 нет: вкладки нет, сохранённая вкладка hx открылась как «ТВП-петля», запрос: ${r.error}`);
  return ok && c1;
}

// ТВП-петля (0.4.0): «Начать» → стартовый промпт ТВП с целью уходит в чат → ответ потоком с документом →
// прогон на машине → «копировать всё» уходит модели → ответ DONE → петля стоит.
async function tvpLoop(ok) {
  const X = tab('tlchat', 'https://tlchat.example/chat', '<!doctype html><body><div class="msgs"></div><form><textarea id="in"></textarea><button type="submit" aria-label="Send">→</button></form></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const replies = [
    'Проверяю: машина считает. Гипотеза: 2**10 = 1024.\n```tvp\n!init: TIMEOUT=5\n!def two()\n    return 1 + 1\n!table: demo\n| что | слот |\n|---|---|\n| степень | `!two() ** 10` |\n| проверка | `!?prep__demo__1 == 1024` |\n```\n',
    'Сейчас подумаю над следующим шагом, документ пришлю позже.',
    'Всё проверено.\n\n**DONE.**\n- 2**10 = 1024, проверено слотом.',
  ];
  let turn = 0; const seenByModel = [];
  X.fetch = async () => {
    const text = replies[Math.min(turn, replies.length - 1)]; turn++;
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (let i = 0; i < text.length; i += 20) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: text.slice(i, i + 20) } }] }) + '\n\n')); await new Promise((r) => setTimeout(r, 3)); }
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const form = X.document.querySelector('form'), ta = X.document.getElementById('in');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = ta.value; ta.value = ''; seenByModel.push(t);
    const u = X.document.createElement('div'); u.className = 'msg msg-user'; u.textContent = t; X.document.querySelector('.msgs').appendChild(u);
    const res = await X.fetch('/api/chat', { method: 'POST' }); const rd = res.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); }
    const a = X.document.createElement('div'); a.className = 'msg msg-assistant'; a.textContent = all; X.document.querySelector('.msgs').appendChild(a);
  });
  const L = X.__tamperos_tl; L.tl.mode = 'loop';
  const inp = L.inputsText().join('\n');
  const c0 = /поле ввода \[общий\]: textarea\[id="in"\]/.test(inp) && /кнопка «отправить» \[эвристика\]: button\[type="submit"\]\[aria-label="Send"\]/.test(inp);
  console.log((c0 ? 'OK   ' : 'FAIL ') + 'поиск поля ввода и кнопки «отправить»:\n' + inp);
  X.__tamperos.toggleWin();
  const w = X.__tamperos.getWin();
  const c1 = X.__tamperos.wstate().tab === 'loop' && /^v0\.4\./.test(w.shadowRoot.querySelector('.v').textContent || 'v?') || w.shadowRoot.querySelector('.v').textContent === 'v?';
  const lp = w.shadowRoot.querySelector('.loop');
  lp.querySelector('.goal').value = 'Посчитай 2**10 и проверь';
  lp.querySelector('.st0').click();
  let st = '';
  const chipBtn = () => { const h = X.document.querySelector('.tos-chip'); return h && h.shadowRoot && h.shadowRoot.querySelector('button'); };
  for (let i = 0; i < 120 && !chipBtn(); i++) await new Promise((r) => setTimeout(r, 500));
  await new Promise((r) => setTimeout(r, 500));
  const c6 = !!chipBtn() && seenByModel.length === 2 && L.tl.wait && /напомнить формат ТВП/.test(chipBtn().textContent);
  console.log((c6 ? 'OK   ' : 'FAIL ') + `ответ без документа: в чат ничего не ушло (сообщений ${seenByModel.length}), у поля ввода заготовка «${chipBtn() ? chipBtn().textContent : '—'}»`);
  chipBtn().click();
  for (let i = 0; i < 120 && !/DONE/.test(st); i++) { await new Promise((r) => setTimeout(r, 500)); st = L.tl.status; }
  console.log('ТВП-петля: ' + st + ' · модель получила сообщений: ' + seenByModel.length);
  const c2 = seenByModel.length === 3 && /^Ты подключена к реальной машине/.test(seenByModel[0]) && /ЦЕЛЬ: Посчитай 2\*\*10 и проверь$/.test(seenByModel[0]);
  console.log((c2 ? 'OK   ' : 'FAIL ') + '«Начать»: стартовый промпт ТВП с целью отправлен в чат, вкладка «ТВП-петля» по умолчанию');
  const c3 = /📊 total: 2\/2/.test(seenByModel[1] || '') && /— слоты —/.test(seenByModel[1]) && /— что мост отправил —/.test(seenByModel[1]) && /источник: поток #/.test(seenByModel[1]);
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'шаг: документ из потока → машина → «копировать всё» отправлен модели:\n' + (seenByModel[1] || '').split('\n').slice(0, 4).map((x) => '    ' + x).join('\n'));
  const c4 = /DONE/.test(st) && L.tl.on && L.tl.wait && /^В твоём ответе нет документа ТВП/.test(seenByModel[2] || '');
  console.log((c4 ? 'OK   ' : 'FAIL ') + 'нажал заготовку → напоминание формата ушло модели; после DONE петля ждёт человека, заготовки нет: ' + !X.document.querySelector('.tos-chip'));
  // журнал сессии: пишется по ходу, переживает F5 (новая вкладка того же сайта читает его из IndexedDB)
  await new Promise((r) => setTimeout(r, 300));
  const F5 = tab('tlchat-f5', 'https://tlchat.example/chat', '<!doctype html><body><form><textarea></textarea></form></body>');
  F5.__TAMPEROS_TEST__ = true; runUserscript(F5, USER);
  const all = await F5.__tamperos_s.sAll();
  const se = all[0] || { events: [] }, kinds = se.events.map((e) => e.kind).join(',');
  const md = all[0] ? F5.__tamperos_s.sMd(se) : '';
  const c5 = all.length === 1 && se.goal === 'Посчитай 2**10 и проверь' && kinds === 'sent,reply,run,reply,note,sent,reply,note' &&
    /^Ты подключена/.test(se.events[0].text) && /## ⚙ прогон шага 1: total: 2\/2/.test(md) && /## ← ответ модели \(поток #1\)/.test(md) && /DONE/.test(se.status);
  console.log((c5 ? 'OK   ' : 'FAIL ') + `журнал сессии после F5: ${all.length} сессия, события ${kinds}, статус «${se.status}»`);
  console.log(md.split('\n').filter((l) => /^(#|> )/.test(l)).map((l) => '    ' + l).join('\n'));
  return ok && c0 && c1 && c2 && c3 && c4 && c5 && c6 && !X.document.querySelector('.tos-chip');
}
// Машина поднимается только по первому запросу: страница, где ничего не прогоняли, Pyodide не грузит.

// ТВП-петля (0.4.0): «Начать» → стартовый промпт ТВП с целью уходит в чат → ответ потоком с документом →
// прогон на машине → «копировать всё» уходит модели → ответ DONE → петля стоит.
// ТВП-петля (0.4.0): «Начать» → стартовый промпт ТВП с целью уходит в чат → ответ потоком с документом →
// прогон на машине → «копировать всё» уходит модели → ответ DONE → петля стоит.
async function tvpLimit(ok) {
  const X = tab('tllim', 'https://tllim.example/chat', '<!doctype html><body><div class="msgs"></div><form><textarea id="in"></textarea><button type="submit" aria-label="Send">→</button></form></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const replies = ['Проверяю.\n```tvp\n!table: a\n| 1 | `!?1 + 1 == 2` |\n```', 'DONE\n- готово', 'Проверяю 3*3.\n```tvp\n!table: c\n| 1 | `!?3 * 3 == 9` |\n```', 'DONE\n- 3*3 = 9'];
  let turn = 0; const seenByModel = [];
  X.fetch = async () => {
    const text = replies[Math.min(turn, replies.length - 1)]; turn++;
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (let i = 0; i < text.length; i += 20) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: text.slice(i, i + 20) } }] }) + '\n\n')); await new Promise((r) => setTimeout(r, 3)); }
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const form = X.document.querySelector('form'), ta = X.document.getElementById('in');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = ta.value; ta.value = ''; seenByModel.push(t);
    const u = X.document.createElement('div'); u.className = 'msg msg-user'; u.textContent = t; X.document.querySelector('.msgs').appendChild(u);
    const res = await X.fetch('/api/chat', { method: 'POST' }); const rd = res.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); }
    const a = X.document.createElement('div'); a.className = 'msg msg-assistant'; a.textContent = all; X.document.querySelector('.msgs').appendChild(a);
  });
  const L = X.__tamperos_tl; L.tl.mode = 'loop';
  X.__tamperos.toggleWin();
  const w = X.__tamperos.getWin();
  w.shadowRoot.querySelector('.tabs button[data-t="loop"]').click();
  const lp = w.shadowRoot.querySelector('.loop');
  lp.querySelector('.goal').value = 'лимит';
  lp.querySelector('.st0').click();
  L.tl.steps = 14;                                          // следующий шаг — 15-й: пауза по лимиту
  let st = '';
  for (let i = 0; i < 60 && !L.tl.limit; i++) { await new Promise((r) => setTimeout(r, 300)); }
  const c1 = L.tl.limit && seenByModel.length === 1 && /📊 total: 1\/1/.test(ta.value);
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'пауза по лимиту: результат лежит в поле ввода, модели не ушёл');
  X.document.querySelector('button[type=submit]').click();   // человек отправляет его сам, кнопкой сайта
  for (let i = 0; i < 60 && !/DONE/.test(st); i++) { await new Promise((r) => setTimeout(r, 300)); st = L.tl.status; }
  const c2 = /DONE/.test(st) && seenByModel.length === 2 && !L.tl.limit;
  console.log((c2 ? 'OK   ' : 'FAIL ') + 'ручная отправка на паузе = «дальше»: петля продолжила и дошла до DONE');
  // после DONE человек сам пишет в чат — та же сессия продолжается
  ta.value = 'Теперь проверь 3*3';
  X.document.querySelector('button[type=submit]').click();
  st = '';
  for (let i = 0; i < 80 && seenByModel.length < 3; i++) await new Promise((r) => setTimeout(r, 300));
  for (let i = 0; i < 80 && !(seenByModel.length >= 4 && /DONE/.test(L.tl.status)); i++) await new Promise((r) => setTimeout(r, 300));
  const ses = (await X.__tamperos_s.sAll()).find((x) => x.goal === 'лимит');
  const c4 = seenByModel.length === 4 && /📊 total: 1\/1/.test(seenByModel[3]) && /\[c\]/.test(seenByModel[3]) && ses && ses.events.some((e) => e.kind === 'human' && /3\*3/.test(e.text)) && L.tl.wait;
  console.log((c4 ? 'OK   ' : 'FAIL ') + 'после DONE человек написал в чат: та же сессия продолжилась, документ прогнан, снова DONE и ожидание');
  // «взять последний ответ» после F5: потоков нет, ответ модели на экране
  const R = tab('tllim-f5', 'https://tllim.example/chat', '<!doctype html><body><div class="msgs"><div class="msg msg-assistant"><pre><code>!table: b\n| 1 | `!?2 * 2 == 4` |</code></pre></div></div><form><textarea id="in2"></textarea><button type="submit" aria-label="Send">→</button></form></body>');
  R.__TAMPEROS_TEST__ = true; R.TextDecoder = TextDecoder;
  const sent2 = []; R.document.querySelector('form').addEventListener('submit', (e) => { e.preventDefault(); sent2.push(R.document.getElementById('in2').value); });
  runUserscript(R, USER);
  const RL = R.__tamperos_tl; RL.tl.mode = 'loop';
  await RL.tlTakeLast();
  for (let i = 0; i < 80 && !sent2.length; i++) await new Promise((r) => setTimeout(r, 300));
  const rs = (await R.__tamperos_s.sAll()).find((x) => x.goal === 'лимит');
  const c3 = /📊 total: 1\/1/.test(sent2[0] || '') && rs && rs.events.some((e) => /подхвачена/.test(e.text || ''));
  console.log((c3 ? 'OK   ' : 'FAIL ') + '«взять последний ответ» после F5: ответ с экрана прогнан, результат отправлен, записано в ту же сессию');
  return ok && c1 && c2 && c3 && c4;
}
// Машина поднимается только по первому запросу: страница, где ничего не прогоняли, Pyodide не грузит.

// ТВП-петля (0.4.0): «Начать» → стартовый промпт ТВП с целью уходит в чат → ответ потоком с документом →
// прогон на машине → «копировать всё» уходит модели → ответ DONE → петля стоит.
// 0.4.8: чат «по сценарию» для тестов петли. replies — строки или функции (сообщения, что модель уже видела) → текст;
// '' — пустой ответ. На странице кнопка «Повторить» сайта: шлёт запрос ещё раз без нового сообщения.
function scriptedChat(name, replies) {
  const X = tab(name, `https://${name}.example/chat`, '<!doctype html><body><div class="msgs"></div><form><textarea id="in"></textarea><button type="submit" aria-label="Send">→</button></form><button class="retry">Повторить</button></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  let turn = 0; const seen = [];
  X.fetch = async () => {
    const r = replies[Math.min(turn, replies.length - 1)]; turn++;
    const text = typeof r === 'function' ? r(seen) : r;
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (let i = 0; i < text.length; i += 20) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: text.slice(i, i + 20) } }] }) + '\n\n')); await new Promise((q) => setTimeout(q, 3)); }
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const ta = X.document.getElementById('in');
  const answer = async () => {
    const res = await X.fetch('/api/chat', { method: 'POST' }); const rd = res.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); }
    const a = X.document.createElement('div'); a.className = 'msg msg-assistant'; a.textContent = all; X.document.querySelector('.msgs').appendChild(a);
  };
  X.document.querySelector('form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = ta.value; ta.value = ''; seen.push(t);
    const u = X.document.createElement('div'); u.className = 'msg msg-user'; u.textContent = t; X.document.querySelector('.msgs').appendChild(u);
    await answer();
  });
  X.document.querySelector('.retry').addEventListener('click', () => { seen.push('(повтор сайта)'); answer(); });
  const wait = async (cond, n = 100) => { for (let i = 0; i < n && !cond(); i++) await new Promise((q) => setTimeout(q, 300)); return cond(); };
  const say = (t) => { ta.value = t; X.document.querySelector('button[type=submit]').click(); };
  X.__tamperos_tl.tl.mode = 'loop';
  return { X, L: X.__tamperos_tl, ta, seen, wait, say, turns: () => turn };
}

// 0.4.8: ручная отправка (харнесс только подставляет в поле): шагов не считает, паузы по лимиту нет,
// прогон сразу по концу ответа.
async function tvpManual(ok) {
  const C = scriptedChat('tlman', ['```tvp\n!table: m\n| 1 | `!?1 == 1` |\n```', '```tvp\n!table: m2\n| 1 | `!?2 == 2` |\n```', 'DONE']);
  const { L, ta, seen, wait } = C;
  L.tl.send = false; L.tl.goal = 'ручная';
  L.tlStart();
  const c0 = /^Ты подключена/.test(ta.value) && seen.length === 0;
  C.X.document.querySelector('button[type=submit]').click();            // отправляешь сам
  L.tl.steps = L.TLC.max - 1;
  await wait(() => /📊/.test(ta.value));
  const c1 = /📊 total: 1\/1/.test(ta.value) && !L.tl.limit && !L.tl.hold && L.tl.steps === 0 && seen.length === 1;
  C.X.document.querySelector('button[type=submit]').click();
  await wait(() => /\[m2\]/.test(ta.value));
  const c2 = /\[m2\]/.test(ta.value) && !L.tl.limit && L.tl.total === 2 && /ручная отправка/.test(C.X.__tamperos.diagText());
  console.log((c0 && c1 && c2 ? 'OK   ' : 'FAIL ') + `ручная отправка: промпт и результаты только в поле, автосчёт ${L.tl.steps}, паузы нет, шагов всего ${L.tl.total}`);
  return ok && c0 && c1 && c2;
}

// 0.4.8: петля как у hx — повтор документа не гоняется, твоё сообщение сбрасывает счёт, пустой ответ → пауза и
// «Повторить» сайта, лимит автошагов → пауза с отсчётом и дальше сама, лимит на цель → ждёт тебя, Esc — стоп.
async function tvpHxLogic(ok) {
  const A = '```tvp\n!table: a\n| 1 | `!?1 + 1 == 2` |\n```', B = '```tvp\n!table: b\n| 1 | `!?2 + 2 == 4` |\n```', Cd = '```tvp\n!table: c\n| 1 | `!?3 + 3 == 6` |\n```';
  const D = '```tvp\n!table: d\n| 1 | `!?4 + 4 == 8` |\n```';
  const C = scriptedChat('tlhx', [A, A, 'Хорошо, продолжаю думать.', '', B, Cd, 'DONE\n- всё', D, 'DONE']);
  const { L, seen, wait, X } = C;
  L.TLC.empty = [1]; L.TLC.pause = 1;
  L.tl.send = true; L.tl.goal = 'hx-логика';
  L.tlStart();
  await wait(() => seen.length >= 3);
  const c1 = /\[a\]/.test(seen[1] || '') && /\[ПОВТОР\] Этот шаг слово в слово/.test(seen[2] || '') && /📊 total: 1\/1/.test(seen[2] || '') && L.tl.total === 1;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `тот же документ второй раз: не прогнан, модели ушёл прежний результат + [ПОВТОР] (прогонов ${L.tl.total})`);
  await wait(() => L.tl.wait);
  const chip = () => X.document.querySelector('.tos-chip');
  const stepsBefore = L.tl.steps;
  const c2 = L.tl.wait && !!chip() && seen.length === 3 && stepsBefore === 2;
  console.log((c2 ? 'OK   ' : 'FAIL ') + `ответ без документа: петля ждёт, заготовка у поля, в чат ничего (автошагов ${stepsBefore})`);
  C.say('Попробуй посчитать 2+2');                         // слово человека: счёт с нуля, заготовка ушла
  await wait(() => L.tl.hold);
  const c3 = L.tl.steps === 0 && !chip() && !!L.tl.hold && /пусто/.test(L.tl.status);
  console.log((c3 ? 'OK   ' : 'FAIL ') + `твоё сообщение сбросило счёт (${L.tl.steps}); пустой ответ → пауза: ${L.tl.status}`);
  L.tl.steps = L.TLC.max - 1;                              // следующий шаг упрётся в лимит автошагов
  await wait(() => seen.includes('(повтор сайта)') && L.tl.limit);
  const c4 = seen.includes('(повтор сайта)') && L.tl.limit && !!L.tl.hold && /\[b\]/.test(C.ta.value) && /через 1 с/.test(L.tl.status);
  console.log((c4 ? 'OK   ' : 'FAIL ') + `пауза кончилась → нажат «Повторить» сайта; ответ B прогнан, на лимите ${L.TLC.max} результат в поле, пауза: ${L.tl.status}`);
  await wait(() => /\[b\]/.test(seen[seen.length - 1] || '') || seen.some((x) => /\[b\]/.test(x)));
  const c5 = seen.some((x) => /\[b\]/.test(x)) && !L.tl.limit && L.tl.steps <= 1;
  console.log((c5 ? 'OK   ' : 'FAIL ') + 'через 1 с петля сама отправила результат и пошла дальше');
  await wait(() => /DONE/.test(L.tl.status));
  // лимит на цель: ждёт тебя, без отсчёта
  L.TLC.goalMax = 1; L.tl.goalSteps = 0;
  C.say('и ещё раз 3+3');
  await wait(() => L.tl.limit);
  const c6 = L.tl.limit && !L.tl.hold && /шагов на эту цель/.test(L.tl.status);
  console.log((c6 ? 'OK   ' : 'FAIL ') + 'лимит на цель: результат в поле, ждёт тебя без отсчёта: ' + L.tl.status);
  X.document.dispatchEvent(new X.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  const c7 = !L.tl.on && /Esc/.test(L.tl.status);
  console.log((c7 ? 'OK   ' : 'FAIL ') + 'Esc остановил петлю');
  const ses = (await X.__tamperos_s.sAll()).find((x) => x.goal === 'hx-логика');
  const kinds = ses ? ses.events.map((e) => e.kind) : [];
  const c8 = kinds.filter((k) => k === 'human').length === 2 && kinds.filter((k) => k === 'run').length === 4;
  console.log((c8 ? 'OK   ' : 'FAIL ') + `журнал: слов человека ${kinds.filter((k) => k === 'human').length}, прогонов ${kinds.filter((k) => k === 'run').length}`);
  // интерфейс машины
  const M = X.__tamperos_k.MACH;
  const w = await M.write('tos3/a.txt', 'привет'), r = await M.read('tos3/a.txt'), c = await M.cell('x = 40\nx + 2'), c2b = await M.cell('x + 1'), sh = await M.cmd('ls');
  const c9 = w.ok && r.ok && r.text === 'привет' && c.ok && c.value === '42' && c2b.value === '41' && sh.ok && /tos3/.test(sh.out) && M.status().backend === 'vos.js';
  console.log((c9 ? 'OK   ' : 'FAIL ') + `интерфейс машины: write/read ${r.text}, ячейки живут (${c.value}, ${c2b.value}), cmd ls: ${JSON.stringify(sh.out || sh.error)}`);
  return ok && c1 && c2 && c3 && c4 && c5 && c6 && c7 && c8 && c9;
}

// tos3: машина vos.js за выключателем. Выключена — команды отвечают, что выключена, воркер не поднимается.
// Включена — sh из BusyBox и tcc в своём воркере на странице: stdout, stderr и код отдельно, файлы между командами.
async function vosMachine(ok) {
  const X = tab('vosm', 'https://vosm.example/chat', '<!doctype html><body><form><textarea></textarea></form></body>');
  X.__TAMPEROS_TEST__ = true;
  runUserscript(X, USER);
  await new Promise((q) => setTimeout(q, 300));
  const c1 = X.__workers === 0 && !/машина vos\.js…/.test(Object.keys(globalThis.__menu || {}).join('|'));
  console.log((c1 ? 'OK   ' : 'FAIL ') + `tos4: машина не грузится без запроса (воркеров ${X.__workers}), выключателя в меню нет`);
  const Y = tab('vosm2', 'https://vosm2.example/chat', '<!doctype html><body><form><textarea></textarea></form></body>');
  Y.__TAMPEROS_TEST__ = true;
  runUserscript(Y, USER);
  const M = Y.__tamperos_k.MACH;
  const a = await M.cmd('echo hi; echo err >&2; exit 2');
  const b = await M.cmd("cat > t.c <<'E'\n#include <stdio.h>\nint main(void) { printf(\"%d\\n\", 6 * 7); return 0; }\nE\ntcc t.c -o t && ./t");
  const c = await M.cmd('ls');
  const c2 = a.ok && a.out === 'hi\n' && a.err === 'err\n' && a.code === 2 && b.ok && b.out === '42\n' && b.code === 0 && /t\.c/.test(c.out) && M.status().backend === 'vos.js';
  console.log((c2 ? 'OK   ' : 'FAIL ') + `vos.js включена: echo ${JSON.stringify(a.out)}/${JSON.stringify(a.err)}/${a.code}, tcc → ${JSON.stringify(b.out)} (${b.ms} мс), ls ${JSON.stringify(c.out)}${b.ok ? '' : ' ' + b.error} ${b.err || ''}`);
  const d = Y.__tamperos.diagText();
  const c3 = /машина vos\.js \(sh, tcc, Python\): готова/.test(d);
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'диагностика: ' + (d.split('\n').find((l) => /^машина vos\.js/.test(l)) || '—'));
  // ячейки Python vos.js: переменные живут, sh() видит файлы cmd(), таймаут: 0x03, а если висит внутри C — стоп воркера
  const p1 = await M.vos.cell('y = 6 * 7'), p2 = await M.vos.cell('print(y); sh("./t")\ny + 1');
  const p3 = await M.vos.cell('while True: pass', { timeout: 1 }), p4 = await M.vos.cell('y');
  const c4 = p1.ok && p2.ok && p2.out === '42\n42\n' && p2.value === '43' && p3.done === 'interrupted' && p4.value === '42';
  console.log((c4 ? 'OK   ' : 'FAIL ') + `ячейки Python vos.js: ${JSON.stringify(p2.out)} → ${p2.value}; бесконечный цикл по таймауту: ${p3.done}; потом y = ${p4.value}`);
  const p5 = await M.vos.cell('sum(range(10**13))', { timeout: 1 });
  const p6 = await M.vos.cell('"y" in dir()');
  const c5 = !p5.ok && p5.killed && /не прервалась/.test(p5.error) && p6.ok && p6.value === 'False';
  console.log((c5 ? 'OK   ' : 'FAIL ') + `ячейка висит внутри C: ${p5.error}; новая машина, переменных нет: ${p6.value}`);
  // документ ТВП в python3 машины vos.js: срок слота считает страница (события slot/slotend)
  const d1 = await M.vos.runDoc('!init: TIMEOUT=0.5\n!table: a\n| 1 | `!?2 + 2 == 4` |\n!table: b\n| 1 | `!?(lambda: all(1 for _ in iter(int, 1)))()` |\n');
  const d2 = await M.vos.runDoc('!table: c\n| 1 | `!?3 * 3 == 9` |\n');
  const c6 = d1.ok && /\[a\] passed 1\/1/.test(d1.result.summary) && /timeout >0\.5s/.test(d1.result.summary) && d2.ok && /total: 1\/1/.test(d2.result.summary);
  console.log((c6 ? 'OK   ' : 'FAIL ') + `ТВП в vos.js: ${d1.ok ? d1.result.summary.split('\n').slice(0, 2).join(' | ') : d1.error}; после таймаута: ${d2.ok ? d2.result.summary.split('\n')[0] : d2.error}`);
  const d3 = await M.vos.runDoc('!init: TIMEOUT=0.5\n!table: h\n| 1 | `!?sum(range(10**13)) > 0` |\n');
  const d4 = await M.vos.runDoc('!table: e\n| 1 | `!?1 == 1` |\n');
  const c7 = d3.ok && d3.result.killed && /не прервался/.test(d3.result.summary) && d4.ok && /total: 1\/1/.test(d4.result.summary);
  // tos4: настоящий await в слотах (документ под asyncio.run), срок слота в таком документе работает как в обычном
  const d5 = await M.runDoc('!init: TIMEOUT=0.5, strict=false\n!def async w()\n    import asyncio\n    await asyncio.sleep(0.01)\n    return 1\n!table: a\n| 1 | `!?(await w()) == 1` |\n!table: b\n| 1 | `!?(lambda: all(1 for _ in iter(int, 1)))()` |\n!table: c\n| 1 | `!?3 == 3` |\n');
  const c8 = d5.ok && /\[a\] passed 1\/1/.test(d5.result.summary) && /timeout >0\.5s/.test(d5.result.summary) && /\[c\] passed 1\/1/.test(d5.result.summary);
  console.log((c8 ? 'OK   ' : 'FAIL ') + `настоящий await в слоте и срок слота в том же документе: ${d5.ok ? d5.result.summary.split('\n').join(' | ') : d5.error}`);
  console.log((c7 ? 'OK   ' : 'FAIL ') + `слот висит внутри C: ${d3.ok ? d3.result.summary.split('\n')[0] : d3.error}; новая машина: ${d4.ok ? d4.result.summary.split('\n')[0] : d4.error}`);
  return ok && c1 && c2 && c3 && c4 && c5 && c6 && c7 && c8;
}

// tos3 на воркере mach 0.4.6: хранилище сайта не принимает запись — окно говорит, что файлы не сохранены, и снимает
// предупреждение, когда запись снова проходит (сама поломка хранилища — подставная, VOS_STORE_FAIL в vos_node.cjs)
async function vosUnsaved(ok) {
  const flag = path.join(require('os').tmpdir(), 'tos-store-fail-' + process.pid);
  process.env.VOS_STORE_FAIL = flag;
  const Z = tab('vosu', 'https://vosu.example/chat', '<!doctype html><body><form><textarea></textarea></form></body>');
  Z.__TAMPEROS_TEST__ = true;
  runUserscript(Z, USER);
  const M = Z.__tamperos_k.MACH, T = Z.__tamperos;
  const a = await M.cmd('echo один > u.txt');
  fs.writeFileSync(flag, '1');
  const b = await M.cmd('echo два > u.txt');
  T.toggleWin(); T.wstate().tab = 'machine'; T.renderWin();
  const sh = T.getWin().shadowRoot, seen = { title: sh.querySelector('.t').textContent, tab: sh.querySelector('.tabs button[data-t="machine"]').textContent, warn: sh.querySelector('.vfs').textContent };
  fs.unlinkSync(flag);
  const c = await M.cmd('echo три > u.txt'); T.renderWin();
  const after = { title: sh.querySelector('.t').textContent, warn: sh.querySelector('.vfs').textContent };
  const c1 = a.saved === true && b.ok && b.saved === false && /квота/.test(b.storeError || '') && /не сохранены/.test(seen.title) && seen.tab === 'машина ⚠' &&
    /не сохранены в хранилище сайта/.test(seen.warn) && /после F5/.test(seen.warn) && c.saved === true && !/⚠/.test(after.title) && !after.warn;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `несохранённая запись видна в окне: «${seen.warn}»; после починки: ${JSON.stringify(after)}`);
  delete process.env.VOS_STORE_FAIL;
  return ok && c1;
}

// tos3, режим «подставка» (по образцу tos2): петля сама ничего не отправляет. «Начать» — стартовый промпт ждёт твоего
// первого сообщения и уходит вместе с ним (твой текст — цель). Ответ с документом машина гоняет сама, результат ждёт
// и уходит первым вместе с твоим следующим сообщением (Enter или кнопка сайта). Пустое поле — плашка «отправить сейчас».
async function tvpAttach(ok) {
  const A = 'Проверяю.\n```tvp\n!table: a\n| 1 | `!?1 + 1 == 2` |\n```';
  const C = scriptedChat('tlatt', [A, 'Ну вот, поговорили.', '```tvp\n!table: b\n| 1 | `!?2 * 2 == 4` |\n```', 'DONE']);
  const { L, X, ta, seen, wait } = C;
  // сайт отправляет по Enter сам (как oxalpha на компьютере); 0.5.9: скрипт не нажимает, только дописывает поле
  ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); X.document.querySelector('form').requestSubmit(); } });
  L.tl.mode = 'attach';
  L.tlStart();
  const chip = () => { const h = X.document.querySelector('.tos-chip'); return h && h.shadowRoot && h.shadowRoot.querySelector('button'); };
  const c0 = seen.length === 0 && !ta.value && L.tl.preamble && /стартовый промпт/.test(chip() ? chip().textContent : '');
  console.log((c0 ? 'OK   ' : 'FAIL ') + 'подставка: «Начать» ничего не отправил и не вставил, плашка «стартовый промпт уйдёт с твоим первым сообщением»');
  ta.value = 'Посчитай 1+1'; ta.dispatchEvent(new X.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await wait(() => seen.length >= 1);
  const c1 = /^Ты подключена/.test(seen[0] || '') && /ЦЕЛЬ: Посчитай 1\+1$/.test(seen[0] || '') && seen.length === 1;
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'первое сообщение ушло одним: стартовый промпт, цель — твой текст');
  await wait(() => !!L.tl.pending);
  await new Promise((r) => setTimeout(r, 800));
  const c2 = /📊 total: 1\/1/.test(L.tl.pending || '') && seen.length === 1 && ta.value === '📎 результат машины' && /результат машины/.test(chip() ? chip().textContent : '');
  console.log((c2 ? 'OK   ' : 'FAIL ') + `ответ с документом прогнан, результат ждёт (в чат ничего, в поле только метка «${ta.value}»): ${L.tl.status}`);
  ta.value = '📎 результат машины а теперь просто поговорим'; X.document.querySelector('button[type=submit]').click();
  await wait(() => seen.length >= 2);
  const c3 = /📊 total: 1\/1/.test(seen[1] || '') && /а теперь просто поговорим$/.test(seen[1] || '') && seen[1].indexOf('📊') < seen[1].indexOf('а теперь') && !L.tl.pending;
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'твоя отправка кнопкой сайта: результат машины первым, твой текст после, одним сообщением');
  await wait(() => L.tl.wait);
  await new Promise((r) => setTimeout(r, 500));
  const c4 = L.tl.wait && seen.length === 2 && !ta.value && /напомнить формат/.test(chip() ? chip().textContent : '');
  console.log((c4 ? 'OK   ' : 'FAIL ') + 'ответ без документа: ничего не ушло и не вставлено, только плашка «напомнить формат»');
  ta.value = 'ладно, посчитай 2*2'; ta.dispatchEvent(new X.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await wait(() => seen.length >= 3);       // без результата машины перехвата нет: сайт отправляет сам
  const c5 = seen[2] === 'ладно, посчитай 2*2';
  if (!c5) X.document.querySelector('button[type=submit]').click();
  await wait(() => !!L.tl.pending);
  await new Promise((r) => setTimeout(r, 800));
  chip() && chip().click();                  // «положить в поле» при пустом поле: скрипт не отправляет
  await new Promise((r) => setTimeout(r, 300));
  const c6a = seen.length === 3 && ta.value === '📎 результат машины';
  console.log((c6a ? 'OK   ' : 'FAIL ') + 'пустое поле: метка в поле (кнопка сайта включится), в чат ничего не ушло');
  X.document.querySelector('button[type=submit]').click();
  await wait(() => seen.length >= 4);
  const c6 = /\[b\]/.test(seen[3] || '') && /📊 total: 1\/1/.test(seen[3] || '') && !L.tl.pending;
  console.log((c6 && c6a ? 'OK   ' : 'FAIL ') + 'пустое поле, плашка, потом твоя кнопка: ушёл один результат машины');
  const ses = (await X.__tamperos_s.sAll()).find((x) => x.goal === 'Посчитай 1+1');
  const kinds = ses ? ses.events.map((e) => e.kind) : [];
  const c7 = kinds.filter((k) => k === 'run').length === 2 && kinds.filter((k) => k === 'human').length >= 2;
  console.log((c7 ? 'OK   ' : 'FAIL ') + `журнал: прогонов ${kinds.filter((k) => k === 'run').length}, слов человека ${kinds.filter((k) => k === 'human').length} (${kinds.join(',')})`);
  return ok && c0 && c1 && c2 && c3 && c4 && c6 && c6a && c7;
}

// 0.5.9: пустой чат oxalpha (анализ с айфона 2027-01-02): textarea в div.empty-input-box, рядом button.send-btn без подписи,
// неактивна, пока поле пустое; Enter в поле даёт перевод строки (как на iPhone), отправка только кнопкой.
async function oxEmpty(ok) {
  const X = tab('oxempty', 'https://oxempty.example/chat', '<!doctype html><body><div id="root"><div class="app"><div class="chat-area"><div class="empty-state"><div class="empty-inner"><div class="empty-input-box"><textarea placeholder="Ask anything"></textarea><button class="send-btn" disabled><svg></svg></button></div></div></div></div></div></div></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const seen = [];
  runUserscript(X, USER);
  const ta = X.document.querySelector('textarea'), sb = X.document.querySelector('.send-btn');
  ta.addEventListener('input', () => { sb.disabled = !ta.value.trim(); });
  sb.addEventListener('click', () => { if (sb.disabled) return; seen.push(ta.value); ta.value = ''; sb.disabled = true; });
  const L = X.__tamperos_tl, T = X.__tamperos;
  const page = await T.pageText();
  const c1 = L.inputBox() === ta && L.sendBtn(ta, true) === sb && /^ТамперОС \S+ анализ страницы/.test(page) && /поле ввода \[общий\]: textarea/.test(page) &&
    /кнопка «отправить» \[эвристика\]: button\[class="send-btn"\][\s\S]*?\(сейчас неактивна\)/.test(page) && !/область чата: textarea/.test(page);
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'пустой чат oxalpha: поле и кнопка send-btn найдены, в шапке отчёта версия, поле и кнопка, область чата не textarea:\n' +
    page.split('\n').filter((x) => /анализ страницы|поле ввода|кнопка «отправить»|область чата/.test(x)).map((x) => '    ' + x).join('\n'));
  L.tl.mode = 'attach'; L.tlStart();
  ta.value = 'Посчитай 3+4'; ta.dispatchEvent(new X.Event('input', { bubbles: true }));
  sb.click();
  for (let i = 0; i < 20 && !seen.length; i++) await new Promise((r) => setTimeout(r, 100));
  const c2 = seen.length === 1 && /^Ты подключена/.test(seen[0]) && /ЦЕЛЬ: Посчитай 3\+4$/.test(seen[0]);
  console.log((c2 ? 'OK   ' : 'FAIL ') + 'подставка на пустом чате: нажатие send-btn ушло одним сообщением со стартовым промптом и целью' + (c2 ? '' : ': ' + JSON.stringify(seen.map((x) => x.slice(0, 60)))));
  return ok && c1 && c2;
}

// 0.5.10: Gradio (Spaces на Hugging Face, второй стенд Владимира — MiniCPM5). Потоки gradio_api/queue/data записаны
// по формату клиента Gradio (наши, не с живого сайта): полный текст на каждом шаге, разности, чатбот, <think>, ошибки.
async function gradioStreams(ok) {
  const sse = (evs) => evs.map((e) => 'data: ' + JSON.stringify(e) + '\n\n');
  const G = (id, msg, data, extra) => Object.assign({ msg, event_id: id, output: { data, is_generating: msg === 'process_generating' }, success: true }, extra || {});
  const doc = '```tvp\n!table: g\n| 1 | `!?2 + 2 == 4` |\n```';
  const streams = {
    full: sse([{ msg: 'estimation', event_id: 'a', rank: 0 }, { msg: 'process_starts', event_id: 'a' }, G('a', 'process_generating', ['<think>считаю']), G('a', 'process_generating', ['<think>считаю</think>Вот: ' + doc.slice(0, 20)]),
      G('a', 'process_generating', ['<think>считаю</think>Вот: ' + doc]), G('a', 'process_completed', ['<think>считаю</think>Вот: ' + doc]), { msg: 'heartbeat' }, { msg: 'close_stream' }]),
    diff: sse([{ msg: 'process_starts', event_id: 'b' }, G('b', 'process_generating', ['<think>x']), G('b', 'process_generating', [[['append', [], '</think>При']]]),
      G('b', 'process_generating', [[['append', [], 'вет']]]), G('b', 'process_generating', [[]]), G('b', 'process_completed', [[['append', [], '!']]])]),
    diffFull: sse([G('c', 'process_generating', ['Ра']), G('c', 'process_generating', [[['append', [], 'з']]]), G('c', 'process_completed', ['Раз два'])]),
    chatbot: sse([G('d', 'process_generating', [[{ role: 'user', content: 'hi' }, { role: 'assistant', content: '' }]]),
      G('d', 'process_generating', [[['append', [1, 'content'], 'Hel']]]), G('d', 'process_generating', [[['append', [1, 'content'], 'lo']]]),
      G('d', 'process_completed', [[{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'Hello' }]])]),
    error: sse([G('e', 'process_generating', ['Error: Upstream API returned HTTP 400.']), G('e', 'process_completed', ['Error: Upstream API returned HTTP 400.'])]),
    fail: sse([{ msg: 'process_completed', event_id: 'f', success: false, output: { error: 'GPU quota exceeded' } }]),
    service: sse([{ msg: 'heartbeat' }, { msg: 'heartbeat' }]),
    unknown: sse([1, 2, 3, 4, 5, 6, 7].map((i) => ({ kind: 'part', seq: i, payload: 'x'.repeat(300) }))),
    openai: ['data: ' + JSON.stringify({ choices: [{ delta: { content: 'При' } }] }) + '\n\n', 'data: ' + JSON.stringify({ choices: [{ delta: { content: 'вет' } }] }) + '\n\ndata: [DONE]\n\n'],
  };
  const X = tab('grad', 'https://grad.example/', '<!doctype html><body><div id="chat-container"></div><div class="empty-input-box"><textarea id="user-input"></textarea><button id="send-btn" class="send-btn">➤</button></div></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  let next = 'full';
  X.fetch = async () => {
    const parts = streams[next]; const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) { for (const p of parts) { const b = enc.encode(p); ctl.enqueue(b.slice(0, 7)); await new Promise((q) => setTimeout(q, 2)); ctl.enqueue(b.slice(7)); } ctl.close(); } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const T = X.__tamperos;
  const run = async (name) => { next = name; const r = await X.fetch('/gradio_api/queue/data?session_hash=x'); const rd = r.body.getReader(); while (!(await rd.read()).done); await new Promise((q) => setTimeout(q, 50)); return T.CAPS[T.CAPS.length - 1]; };
  const res = {};
  for (const k of Object.keys(streams)) { const c = await run(k); res[k] = { text: c.text, siteError: c.siteError, service: c.service, format: c.format }; }
  const checks = [
    ['полный текст на каждом шаге: последний полный, рассуждения убраны', res.full.text === 'Вот: ' + doc && !res.full.siteError],
    ['разности append: «Привет!», пустая разность не стирает', res.diff.text === 'Привет!'],
    ['разности, потом полный вывод в конце: берётся полный', res.diffFull.text === 'Раз два'],
    ['чатбот [{role, content}] с разностями по пути [1, content]', res.chatbot.text === 'Hello'],
    ['«Error: …» вместо ответа — ошибка сайта, текста ответа нет', res.error.siteError === 'Error: Upstream API returned HTTP 400.' && res.error.text === ''],
    ['success: false — ошибка сайта', res.fail.siteError === 'GPU quota exceeded'],
    ['только heartbeat — служебный поток, не ответ', res.service.service === true && res.service.text === ''],
    ['старый формат OpenAI SSE не сломан', res.openai.text === 'Привет' && !res.openai.service],
  ];
  const dg = T.diagText();
  checks.push(['диагностика: у потока без текста первые и последние события data: (по 200 симв.), у ошибки сайта — её текст',
    /формат sse \(7 data:, json 0, текст 0\): текст не вынут; событий 7/.test(dg) && /первое 1: \{"kind":"part","seq":1/.test(dg) && /с конца 1: \{"kind":"part","seq":7/.test(dg) && !/x{201}/.test(dg) && /ошибка сайта: Error: Upstream API returned HTTP 400/.test(dg)]);
  let all = true;
  for (const [n, c] of checks) { console.log((c ? 'OK   ' : 'FAIL ') + 'Gradio: ' + n); all = all && c; }
  if (!all) console.log('    ' + JSON.stringify(res) + '\n' + dg.split('\n').filter((x) => /^  /.test(x)).join('\n'));
  // петля в «подставке»: ответ Gradio с документом прогоняется, ошибка сайта — в окно, документ не ждём
  const L = X.__tamperos_tl, ta = X.document.getElementById('user-input'), sb = X.document.getElementById('send-btn');
  sb.addEventListener('click', () => { const t = ta.value; ta.value = ''; X.__sent = (X.__sent || []).concat([t]); X.fetch('/gradio_api/queue/data').then(async (r) => { const rd = r.body.getReader(); while (!(await rd.read()).done); }); });
  L.tl.mode = 'attach'; L.tlStart();
  next = 'full'; ta.value = 'Проверь 2+2'; sb.click();
  for (let i = 0; i < 60 && !L.tl.pending; i++) await new Promise((q) => setTimeout(q, 250));
  const c9 = /📊 total: 1\/1/.test(L.tl.pending || '') && /^Ты подключена/.test((X.__sent || [])[0] || '');
  console.log((c9 ? 'OK   ' : 'FAIL ') + `Gradio, подставка: документ из ответа (после </think>) прогнан: ${L.tl.status}`);
  next = 'error'; ta.value = '📎 результат машины'; sb.click();
  for (let i = 0; i < 40 && !/ошибка сайта/.test(L.tl.status); i++) await new Promise((q) => setTimeout(q, 250));
  const c10 = /ошибка сайта вместо ответа модели: Error: Upstream API returned HTTP 400/.test(L.tl.status) && !L.tl.pending;
  console.log((c10 ? 'OK   ' : 'FAIL ') + `Gradio: ошибка сайта в окне, документ не ждём: ${L.tl.status}`);
  // отчёт: чат во встроенном окне — адрес без query; data-props в отчёт не идёт
  const H = tab('hfpage', 'https://hf.example/spaces/x', '<!doctype html><body><div class="SVELTE_HYDRATER" data-props="{&quot;csrfToken&quot;:&quot;SECRET123&quot;}" data-target="SpaceApp"><iframe src="https://x-demo.hf.example/?__theme=light&token=zzz" style="width:100vw;height:100vh"></iframe></div></body>');
  H.__TAMPEROS_TEST__ = true; H.innerWidth = 1000; H.innerHeight = 800;
  runUserscript(H, USER);
  const fr = H.document.querySelector('iframe'); fr.getBoundingClientRect = () => ({ width: 1000, height: 800, top: 0, left: 0, right: 1000, bottom: 800 });
  const rep = await H.__tamperos.pageText();
  const c11 = /чат во встроенном окне \(iframe\), открой его адрес отдельно: https:\/\/x-demo\.hf\.example\/$/m.test(rep) && !/SECRET123|csrfToken|__theme|token=zzz/.test(rep);
  console.log((c11 ? 'OK   ' : 'FAIL ') + 'отчёт: строка про iframe с адресом без query, data-props (csrfToken) в отчёт не попал' + (c11 ? '' : '\n' + rep.split('\n').slice(0, 14).join('\n')));
  // разметка ответа MiniCPM5 (по отчёту Владимира 2027-01-02): черновики документа в .thinking-container не документы
  const D = '!def f():\n    return 4\n!table: t\n| что | слот |\n|---|---|\n| 1 | `!f()` |';
  const M = tab('think', 'https://think.example/', '<!doctype html><body><main id="chat-messages"><div id="chat-container"><div class="bot-message message-bubble">' +
    '<div class="thinking-container"><div class="thinking-block"><p>черновик</p><table><thead><tr><th>что</th><th>слот</th></tr></thead><tbody><tr><td>OS</td><td><code>!get_os()</code></td></tr></tbody></table>' +
    '<number><pre><code>' + D.replace(/</g, '&lt;') + '</code></pre></number></div></div>' +
    '<div class="content-container"><p>Проверяю</p><pre><code>' + D.replace(/</g, '&lt;') + '</code></pre></div></div></div></main><textarea id="user-input"></textarea><button id="send-btn" class="send-btn">➤</button></body>');
  M.__TAMPEROS_TEST__ = true;
  runUserscript(M, USER);
  const ms = M.__tamperos.markers(), prep = await M.__tamperos.pageText();
  const c12 = ms.length === 1 && !!ms[0].el.closest('.content-container') && /документов: 1/.test(prep) && /сообщения модели \[общий\]: найдено 1/.test(M.__tamperos_tl.inputsText().join('\n'));
  console.log((c12 ? 'OK   ' : 'FAIL ') + `рассуждения модели: черновики в .thinking-container не документы (маркеров ${ms.length}), сообщение модели = .bot-message .content-container`);
  return ok && all && c9 && c10 && c11 && c12;
}

// 0.5.11: третий стенд Cohere Playground (отчёт Владимира 2027-01-02). Разметка и поток — наши, по его отчёту и docs.cohere.com.
async function cohere(ok) {
  const row = (who, inner) => `<div data-component="MessageRow" class="group flex"><div class="min-w-0 flex-1"><div data-component="MessageWrapper"><div class="flex flex-col gap-2">${inner}</div></div>` +
    `<div class="mt-2 flex"><button><i class="icon-outline icon-new-message"></i></button><div data-component="CopyToClipboardIconButton"><button><i class="icon-copy"></i></button></div>${who === 'bot' ? '<button><i class="icon-outline icon-redo"></i></button>' : ''}<button><i class="icon-trash"></i></button></div></div></div>`;
  const md = (t) => `<div data-component="Message"><div data-component="Markdown">${t}</div></div>`;
  const draft = '<pre><code>!table: d\n| 1 | `!?1 == 1` |</code></pre>';
  const example = '<table><thead><tr><th>что</th><th>слот</th></tr></thead><tbody><tr><td>вычисление</td><td><code>!two()</code></td></tr></tbody></table>';
  // строки человека бывают двух видов: как строки модели без признаков (первые в его чате) и MessageBody справа
  const userB = (t) => `<div data-component="MessageRow" class="bg-white"><div class="flex w-full gap-4 flex-row-reverse"><div data-component="MessageWrapper"><div data-component="MessageBody"><div>${t}</div></div></div></div></div>`;
  const oldBot = '<div data-component="MessageRow" class="bg-gray-50"><div class="flex-row"><div data-component="MessageWrapper">' + md('<p>старый ответ без рассуждений</p><pre><code>!def x()\n    return 1\n!table: o\n| 1 | `!x()` |</code></pre>') + '</div></div></div>';
  const html = '<!doctype html><body><main><div class="react-scroll-to-bottom">' + row('user', md('<p>Исследуй окружение</p>')) + row('user', md('<p>ПРИМЕР (рабочий):</p>' + example)) + oldBot + userB('Твой документ на JavaScript') +
    row('bot', `<div data-component="Reasoning"><div data-component="ReadOnlyReasoning">черновик ${draft}</div></div>` + md('<p>Привет</p>')) + '</div>' +
    '<textarea id="hidden-measure" style="display:none"></textarea><textarea placeholder="Message..." id="real"></textarea><button aria-label="Send">➤</button></main>' +
    '<div class="grecaptcha-badge" data-style="bottomright"><div><textarea id="g-recaptcha-response-100000" name="g-recaptcha-response" class="g-recaptcha-response">TOKENSECRET</textarea></div></div></body>';
  const X = tab('cohere', 'https://dashboard.cohere.example/playground/chat', html);
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const ev = (o) => 'event: ' + o.type + '\ndata: ' + JSON.stringify(o) + '\n\n';
  const stream = (fin) => [ev({ type: 'message-start', id: 'x', delta: { message: { role: 'assistant', content: [] } } }), ev({ type: 'content-start', index: 0, delta: { message: { content: { type: 'text', text: '' } } } }),
    ev({ type: 'content-delta', index: 0, delta: { message: { content: { thinking: 'думаю про себя' } } } }),
    ev({ type: 'content-delta', index: 0, delta: { message: { content: { text: 'При' } } } }), ev({ type: 'content-delta', index: 0, delta: { message: { content: { text: 'вет!' } } } }),
    ev({ type: 'content-end', index: 0 }), ev({ type: 'message-end', delta: { finish_reason: fin, usage: { billed_units: { output_tokens: 2 } } } })];
  let fin = 'COMPLETE';
  X.fetch = async () => { const enc = new TextEncoder(); const parts = stream(fin);
    const body = new ReadableStream({ async start(ctl) { for (const p of parts) { ctl.enqueue(enc.encode(p)); await new Promise((q) => setTimeout(q, 2)); } ctl.close(); } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }); };
  runUserscript(X, USER);
  const L = X.__tamperos_tl, T = X.__tamperos, real = X.document.getElementById('real'), cap = X.document.getElementById('g-recaptcha-response-100000');
  const it = L.inputsText().join('\n'), rep = await T.pageText();
  const c1 = L.inputBox() === real && /кандидаты в поле ввода: 3/.test(it) && /✗ textarea\[id="g-recaptcha-response-100000"\].*— служебное поле капчи/.test(it) && /✗ textarea\[id="hidden-measure"\] — невидимо/.test(it) &&
    /✓ textarea[^\n]*\[id="real"\][^\n]* — выбрано/.test(it) && !/TOKENSECRET/.test(rep + T.diagText());
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'Cohere: поле капчи последним на странице не взято, в отчёте все кандидаты с причиной, значение капчи в отчёт не попало:\n' + it.split('\n').filter((x) => /кандидат|    [✓✗]/.test(x)).map((x) => '    ' + x.trim()).join('\n'));
  const sk = (rep.match(/пропущено блоков со слотами: [^\n]*/) || [''])[0];
  const c2 = /сообщения модели \[общий\]: найдено 1/.test(it) && /сообщения человека \[общий\]: найдено 1/.test(it) && T.markers().length === 0 &&
    /пропущено блоков со слотами: 3 \(/.test(sk) && /строка без признаков модели 2/.test(sk) && /черновик в рассуждениях 1/.test(sk);
  console.log((c2 ? 'OK   ' : 'FAIL ') + `Cohere: модель — строка с Reasoning или «заново», человек — MessageBody; строки без признаков и черновики не документы (маркеров ${T.markers().length}); ${sk}`);
  // настоящий документ модели в [data-component="Message"] pre code находится
  const bot = X.document.querySelectorAll('[data-component="MessageRow"]')[4].querySelector('[data-component="Message"] [data-component="Markdown"]');
  bot.insertAdjacentHTML('beforeend', '<div data-component="Pre"><pre class="overflow-x-auto"><div><code>!def two()\n    return 2\n!table: t\n| 1 | `!?two() == 2` |</code></div></pre></div>');
  const ms2 = T.markers();
  const c2b = ms2.length === 1 && !!ms2[0].el.closest('[data-component="Message"]');
  console.log((c2b ? 'OK   ' : 'FAIL ') + `Cohere: документ модели в Message pre code найден (маркеров ${ms2.length})`);
  const read = async () => { const r = await X.fetch('https://api.cohere.example/v2/chat', { method: 'POST' }); const rd = r.body.getReader(); while (!(await rd.read()).done); await new Promise((q) => setTimeout(q, 50)); return T.CAPS[T.CAPS.length - 1]; };
  const a = await read(); fin = 'MAX_TOKENS'; const b = await read();
  const c3 = a.text === 'Привет!' && a.finish === 'COMPLETE' && b.finish === 'MAX_TOKENS';
  console.log((c3 ? 'OK   ' : 'FAIL ') + `Cohere v2 поток: текст «${a.text}» (рассуждения не в ответе), конец ${a.finish}, обрыв по длине ${b.finish}`);
  // только поле капчи на странице: скрипт никуда не пишет
  const Y = tab('capt', 'https://capt.example/', '<!doctype html><body><div class="grecaptcha-badge"><textarea class="g-recaptcha-response">TOK</textarea></div></body>');
  Y.__TAMPEROS_TEST__ = true; runUserscript(Y, USER);
  const YL = Y.__tamperos_tl; YL.tl.mode = 'attach'; YL.tlArm('📊 total: 1/1', 'шаг');
  const c4 = YL.inputBox() === null && Y.document.querySelector('textarea').value === 'TOK' && /НЕ НАЙДЕНО .*никуда не пишет/.test(YL.inputsText()[0]);
  console.log((c4 ? 'OK   ' : 'FAIL ') + 'на странице только поле капчи: поля ввода нет, метка и результат никуда не записаны');
  return ok && c1 && c2 && c2b && c3 && c4;
}

async function tvpFinal(ok) {
  const X = tab('tlfin', 'https://tlfin.example/chat', '<!doctype html><body><div class="msgs"></div><form><textarea id="in"></textarea><button type="submit" aria-label="Send">→</button></form></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const replies = ['## Итог\n- машина: Pyodide 0.27.2 в воркере на странице\n- /home в IndexedDB сайта'];
  let turn = 0; const seenByModel = [];
  X.fetch = async () => {
    const text = replies[Math.min(turn, replies.length - 1)]; turn++;
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (let i = 0; i < text.length; i += 20) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: text.slice(i, i + 20) } }] }) + '\n\n')); await new Promise((r) => setTimeout(r, 3)); }
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const form = X.document.querySelector('form'), ta = X.document.getElementById('in');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = ta.value; ta.value = ''; seenByModel.push(t);
    const u = X.document.createElement('div'); u.className = 'msg msg-user'; u.textContent = t; X.document.querySelector('.msgs').appendChild(u);
    const res = await X.fetch('/api/chat', { method: 'POST' }); const rd = res.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); }
    const a = X.document.createElement('div'); a.className = 'msg msg-assistant'; a.textContent = all; X.document.querySelector('.msgs').appendChild(a);
  });
  const L = X.__tamperos_tl; L.tl.mode = 'loop';
  X.__tamperos.toggleWin();
  const w = X.__tamperos.getWin();
  w.shadowRoot.querySelector('.tabs button[data-t="loop"]').click();
  const lp = w.shadowRoot.querySelector('.loop');
  lp.querySelector('.goal').value = 'Узнай, как устроена машина';
  lp.querySelector('.st0').click();
  let st = '';
  for (let i = 0; i < 60 && !/похоже на итог/.test(st); i++) { await new Promise((r) => setTimeout(r, 500)); st = L.tl.status; }
  await new Promise((r) => setTimeout(r, 400));
  const chip = X.document.querySelector('.tos-chip');
  const c1 = /похоже на итог/.test(st) && seenByModel.length === 1 && !!chip && L.tl.wait && !ta.value;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `итог без DONE: в чат и в поле ничего (сообщений ${seenByModel.length}), заготовка у поля, петля ждёт: ${st}`);
  // это мог быть мой разговор с моделью вне харнеса: пишу сам — заготовка исчезает, это слово человека
  ta.value = 'спасибо, понятно'; X.document.querySelector('button[type=submit]').click();
  await new Promise((r) => setTimeout(r, 1500));
  const ses = (await X.__tamperos_s.sAll()).find((x) => x.goal === 'Узнай, как устроена машина');
  const c2 = seenByModel.length === 2 && seenByModel[1] === 'спасибо, понятно' && ses && ses.events.some((e) => e.kind === 'human' && /спасибо/.test(e.text));
  console.log((c2 ? 'OK   ' : 'FAIL ') + `сам написал в чат: заготовка исчезла, в журнале слово человека (сообщений ${seenByModel.length}, заготовка ${!!X.document.querySelector('.tos-chip')}, события ${ses ? ses.events.map((e) => e.kind).join(',') : '-'})`);
  return ok && c1 && c2;
}
// 0.4.1: свои селекторы для сайта. Сайт с нестандартной разметкой: поле — div contenteditable="plaintext-only",
// кнопка — div role=button, ответы — .bubble.bot. Общие правила поле не находят; выбор кликом и сохранение — находят.
async function siteSelectors(ok) {
  const S = tab('odd', 'https://odd.example/', '<!doctype html><body><div class="bubble bot">ответ 1</div><div class="bubble me">вопрос</div><div class="bubble bot">ответ 2</div><div class="composer-x" contenteditable="plaintext-only">…</div><div role="button" class="go-btn" aria-label="Go">→</div></body>');
  S.__TAMPEROS_TEST__ = true;
  runUserscript(S, USER);
  const L = S.__tamperos_tl; L.tl.mode = 'loop';
  const c1 = L.inputBox() === null && /НЕ НАЙДЕНО/.test(L.inputsText()[0]);
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'общие правила не нашли нестандартное поле ввода: ' + L.inputsText()[0]);
  S.__tamperos.toggleWin();
  const w = S.__tamperos.getWin(); w.shadowRoot.querySelector('.tabs button[data-t="site"]').click();
  await new Promise((r) => setTimeout(r, 600));
  const sp = w.shadowRoot.querySelector('.site');
  const clickPick = async (k, el) => { sp.querySelector(`[data-pick="${k}"]`).click(); el.dispatchEvent(new S.MouseEvent('click', { bubbles: true, cancelable: true })); await new Promise((r) => setTimeout(r, 50)); return sp.querySelector(`input[data-k="${k}"]`).value; };
  let siteClicked = 0; S.document.querySelector('.go-btn').addEventListener('click', () => siteClicked++);
  const vIn = await clickPick('input', S.document.querySelector('.composer-x'));
  const vSend = await clickPick('send', S.document.querySelector('.go-btn'));
  const vBot = await clickPick('assistant', S.document.querySelectorAll('.bot')[1]);
  console.log(`  выбрано кликом: поле ${vIn} · кнопка ${vSend} · ответы ${vBot} · клик дошёл до сайта ${siteClicked} раз`);
  sp.querySelector('.sv').click();
  const saved = store.get('tos.sel.odd.example') || {};
  const c2 = siteClicked === 0 && saved.input && saved.send && saved.assistant === vBot;
  console.log((c2 ? 'OK   ' : 'FAIL ') + 'выбор кликом: клик не доходит до сайта, селекторы сохранены для odd.example');
  const ib = L.inputBox(), sb = ib && L.sendBtn(ib);
  const diag = L.inputsText().join('\n');
  const c3 = ib === S.document.querySelector('.composer-x') && sb === S.document.querySelector('.go-btn') && /сообщения модели \[свой для сайта\]: найдено 2/.test(diag);
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'со своими селекторами найдены поле, кнопка и 2 ответа модели:\n' + diag.split('\n').map((x) => '    ' + x).join('\n'));
  return ok && c1 && c2 && c3;
}
// 0.4.4: окно — размер запоминается, вкладки переносятся, окно за краем экрана возвращается в видимую область, «□» разворачивает.
async function winGeom(ok) {
  store.set('tos.win.geo.example', { x: 5000, y: 3000, w: 700, h: 400, collapsed: false, hidden: false, tab: 'loop', opened: true });
  const G = tab('geo', 'https://geo.example/', '<!doctype html><body></body>');
  G.__TAMPEROS_TEST__ = true; G.innerWidth = 1280; G.innerHeight = 800;
  runUserscript(G, USER);
  G.__tamperos.toggleWin(); G.__tamperos.toggleWin();
  const w = G.__tamperos.getWin(), wb = w.shadowRoot.querySelector('.w');
  const css = w.shadowRoot.querySelector('style').textContent;
  const x = parseInt(w.style.left, 10), y = parseInt(w.style.top, 10);
  const c1 = x <= 1280 - 120 && y <= 800 - 30 && wb.style.width === '700px' && wb.style.height === '400px' && /resize:both/.test(css) && /\.tabs\{[^}]*flex-wrap:wrap/.test(css);
  console.log((c1 ? 'OK   ' : 'FAIL ') + `окно: из-за края экрана вернулось в (${x}, ${y}), размер ${wb.style.width}×${wb.style.height} из памяти сайта, тянется за угол, вкладки переносятся`);
  w.shadowRoot.querySelector('.mx').click();
  const c2 = wb.style.width === '98vw' && G.__tamperos.wstate().max === true;
  w.shadowRoot.querySelector('.mx').click();
  const c3 = wb.style.width === '700px' && !G.__tamperos.wstate().max;
  console.log((c2 && c3 ? 'OK   ' : 'FAIL ') + '«□» разворачивает окно и возвращает обычный размер');
  return ok && c1 && c2 && c3;
}
// 0.5.6: отчёты — вкладка «отчёты» в окне ТамперОС, а не второе окно (на айфоне оно уходило под первое).
async function repTab(ok) {
  store.set('tos.win.rep.example', { x: 10, y: 10, collapsed: true, hidden: true, tab: 'loop', opened: true });
  const R = tab('rep', 'https://rep.example/', '<!doctype html><body><p>текст</p></body>');
  R.__TAMPEROS_TEST__ = true; R.innerWidth = 390; R.innerHeight = 800;
  globalThis.__menu = {};
  runUserscript(R, USER);
  const boxes0 = R.document.querySelectorAll('.tos-box').length;
  const key = Object.keys(globalThis.__menu).find((k) => /анализ страницы/.test(k));
  await globalThis.__menu[key]();
  const w = R.__tamperos.getWin(), sh = w.shadowRoot, st = R.__tamperos.wstate();
  const pane = sh.querySelector('.p.rep');
  const c1 = st.tab === 'rep' && !st.hidden && !st.collapsed && w.style.display !== 'none' && pane.style.display !== 'none' &&
    /ТамперОС \S+ анализ страницы/.test(pane.querySelector('.rt').textContent) &&
    sh.querySelector('.tabs button[data-t="rep"]').classList.contains('on') &&
    R.document.querySelectorAll('.tos-box').length === boxes0 + 1;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `меню «анализ страницы»: спрятанное свёрнутое окно раскрылось на вкладке «отчёты», анализ внутри, отдельных окон нет (блоков ТамперОС ${R.document.querySelectorAll('.tos-box').length})`);
  pane.querySelector('.rd').click();
  const c2 = /ТамперОС диагностика/.test(pane.querySelector('.rt').textContent);
  sh.querySelector('.tabs button[data-t="site"]').click();
  const c3 = pane.style.display === 'none' && sh.querySelector('.p.site').style.display !== 'none';
  sh.querySelector('.tabs button[data-t="rep"]').click();
  const c4 = pane.style.display !== 'none' && /ТамперОС диагностика/.test(pane.querySelector('.rt').textContent);
  const dk = Object.keys(globalThis.__menu).find((k) => /диагностика/.test(k));
  await globalThis.__menu[dk]();
  const c5 = /в буфер/.test(pane.querySelector('.rst').textContent) && R.document.querySelectorAll('.tos-box').length === boxes0 + 1;
  console.log((c2 && c3 && c4 && c5 ? 'OK   ' : 'FAIL ') + 'кнопка «диагностика» во вкладке, переход на другую вкладку и обратно сохраняет текст, меню «диагностика» пишет туда же');
  // 0.5.8: буфер. writeText отказывает (нет нажатия), execCommand('copy') даёт false, GM_setClipboard не подтверждает:
  // окно не говорит «скопировано», текст выделен для долгого нажатия. Потом writeText работает — тогда «скопировано».
  let wt = 0;
  Object.defineProperty(R.navigator, 'clipboard', { configurable: true, value: { writeText: () => { wt++; return Promise.reject(new Error('NotAllowedError')); } } });
  let ex = 0; R.document.execCommand = (c) => { ex++; return false; };
  const rst = () => pane.querySelector('.rst').textContent;
  pane.querySelector('.rc').click();
  await new Promise((r) => setTimeout(r, 50));
  const mid = rst();
  await new Promise((r) => setTimeout(r, 1700));
  const ta = pane.querySelector('textarea.cpt'), sel = ta ? ta.value.slice(ta.selectionStart, ta.selectionEnd) : '';
  const c6 = wt === 1 && ex === 1 && !/(^|[^е])скопировано/.test(mid) && /не скопировалось/.test(rst()) && !/^скопировано/.test(rst()) && sel.length > 20 && /ТамперОС диагностика/.test(sel);
  console.log((c6 ? 'OK   ' : 'FAIL ') + `буфер отказал (writeText ${wt}, execCommand ${ex}): «${mid}» → «${rst()}», выделено ${sel.length} симв.`);
  pane.querySelector('.rp').click();
  await new Promise((r) => setTimeout(r, 1900));
  const c7 = /ТамперОС \S+ анализ страницы/.test(pane.querySelector('.rt').textContent) && !/скопировано в буфер$/.test(rst()) && /нажми «скопировать»/.test(rst());
  console.log((c7 ? 'OK   ' : 'FAIL ') + `анализ страницы без нажатия не обещает буфер: «${rst()}»`);
  Object.defineProperty(R.navigator, 'clipboard', { configurable: true, value: { writeText: (t) => { wt++; R.__clip = t; return Promise.resolve(); } } });
  pane.querySelector('.rc').click();
  await new Promise((r) => setTimeout(r, 50));
  const c8 = rst() === 'скопировано в буфер' && /ТамперОС \S+ анализ страницы/.test(R.__clip || '');
  console.log((c8 ? 'OK   ' : 'FAIL ') + `writeText сработал по кнопке: «${rst()}»`);
  return ok && c1 && c2 && c3 && c4 && c5 && c6 && c7 && c8;
}
// 0.4.7: ответ оборван по лимиту длины (как на oxalpha 2026-12-29): поток с finish_reason=length, в ответе
// div.ox-continue-bar > button.ox-continue-btn. Петля жмёт «Продолжить», склеивает части (обрыв внутри блока кода,
// продолжение снова открывает ```tvp) и только потом гоняет документ.
async function tvpCont(ok) {
  const X = tab('oxlike', 'https://oxalpha.com/chat', '<!doctype html><body><div class="messages-col"></div><div class="input-box"><textarea></textarea></div></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const parts = [
    { text: 'Проверяю длинный документ.\n```tvp\n!table: big\n| что | слот |\n|---|---|\n| 1 | `!?1 == 1` |\n| 2 | `!?2 ==', finish: 'length' },
    { text: '```tvp\n 2` |\n| 3 | `!?3 == 3` |\n```\nГотово.', finish: 'stop' },
    { text: 'DONE\n- 3 проверки', finish: 'stop' },
  ];
  let turn = 0; const seen = []; const col = X.document.querySelector('.messages-col');
  async function ask(userText) {
    if (userText != null) { seen.push(userText); const u = X.document.createElement('div'); u.className = 'msg msg-user'; u.textContent = userText; col.appendChild(u); }
    const res = await X.fetch('/api/chat', { method: 'POST' }); const rd = res.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); }
    const p = parts[turn - 1];
    const a = X.document.createElement('div'); a.className = 'msg msg-assistant'; a.setAttribute('data-ox-cont', p.finish === 'length' ? '1' : '');
    a.innerHTML = '<div class="msg-content"><div class="prose"></div></div>'; a.querySelector('.prose').textContent = p.text;
    if (p.finish === 'length') {
      a.querySelector('.msg-content').insertAdjacentHTML('beforeend', '<blockquote>⚠️ The response reached the length limit. Reply <b>continue</b> to get the rest.</blockquote><div class="ox-continue-bar"><button type="button" class="ox-continue-btn">Продолжить</button></div>');
      a.querySelector('.ox-continue-btn').addEventListener('click', () => { seen.push('[кнопка «Продолжить»]'); ask(null); });
    }
    col.appendChild(a);
  }
  X.fetch = async () => {
    const p = parts[Math.min(turn, parts.length - 1)]; turn++;
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (let i = 0; i < p.text.length; i += 20) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: p.text.slice(i, i + 20) }, finish_reason: null }] }) + '\n\n')); await new Promise((r) => setTimeout(r, 3)); }
      ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: {}, finish_reason: p.finish }] }) + '\n\n'));
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const ta = X.document.querySelector('textarea');
  ta.addEventListener('keydown', (e) => { if (e.key === 'Enter') { const v = ta.value; ta.value = ''; ask(v); } });
  const L = X.__tamperos_tl; L.tl.mode = 'loop';
  L.tl.goal = 'длинный документ';
  L.tlStart();
  let st = '';
  for (let i = 0; i < 100 && !/DONE/.test(st); i++) { await new Promise((r) => setTimeout(r, 300)); st = L.tl.status; }
  const rep = seen.find((x) => /📊 total/.test(x)) || '';
  const se = (await X.__tamperos_s.sAll()).find((x) => x.goal === 'длинный документ') || { events: [] };
  const notes = se.events.filter((e) => e.kind === 'note').map((e) => e.text);
  const c1 = seen[1] === '[кнопка «Продолжить»]' && /📊 total: 3\/3/.test(rep) && /DONE/.test(st) &&
    notes.some((n) => /обрыв по длине \(конец потока: length\) → продолжение 1: нажал «Продолжить»/.test(n)) && notes.some((n) => /склеил ответ из 2 частей/.test(n));
  console.log((c1 ? 'OK   ' : 'FAIL ') + `обрыв по длине: нажал «Продолжить», склеил 2 части, документ 3/3; модели ушло: ${seen.map((x) => x.slice(0, 30).replace(/\n/g, ' ')).join(' | ')}`);
  return ok && c1;
}
async function lazyKernel(ok) {
  const P = tab('quiet', 'https://quiet.example/', '<!doctype html><body><p>обычный сайт</p><pre><code>!table: t\n| 1 | `!?1 == 1` |</code></pre><div class="ans"><p>!table: pipes</p><table><tr><th>#</th><th>слот</th></tr><tr><td>1</td><td><code>!?"a|b".split("|") == ["a", "b"]</code></td></tr></table></div></body>');
  P.__TAMPEROS_TEST__ = true;
  runUserscript(P, USER);
  await new Promise((r) => setTimeout(r, 2500));
  const c1 = P.__workers === 0 && runBoxes(P.document).length === 2;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `страница с документом, но без прогона: воркеров ${P.__workers} (машина не грузится зря), кнопка ▶ стоит`);
  runBoxes(P.document)[0].shadowRoot.querySelector('.go').click();
  let st = '';
  for (let i = 0; i < 80 && !/total/.test(st); i++) { await new Promise((r) => setTimeout(r, 500)); st = runBoxes(P.document)[0].shadowRoot.querySelector('.sum').textContent; }
  const c2 = /total: 1\/1/.test(st) && P.__workers === 1;
  const pt = P.__tamperos.serialize(P.document.querySelector('.ans'));
  const pr = await P.__tamperos_k.request('tvp', pt, () => {});
  const c3 = /\\\|b"\.split\("\\\|"\)/.test(pt) && pr.ok && /total: 1\/1/.test(pr.result.summary);
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'отрендеренная таблица с | в слоте: мост вернул \\|, раннер посчитал: ' + (pr.ok ? pr.result.summary.split('\n').pop() : pr.error));
  console.log((c2 ? 'OK   ' : 'FAIL ') + `▶ поднял машину на этой же странице (воркеров ${P.__workers}): ${st.split('\n').find((l) => /total/.test(l))}`);
  return ok && c1 && c2 && c3;
}

// tos4: кнопку отправки сайта «подставка» не узнала (без подписи), а запрос модели после «Начать» пошёл — петля не ждёт
// вечно: ход считается, ответ с документом прогоняется, стартовый промпт уйдёт со следующим сообщением.
async function attachUnknownBtn(ok) {
  const X = tab('nolabel', 'https://nolabel.example/chat', '<!doctype html><body><div class="feed"></div><div><textarea id="in"></textarea><span class="go">·</span></div></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  X.fetch = async () => { const enc = new TextEncoder(), text = '```\n!table: n\n| 1 | `!?6 * 7 == 42` |\n```';
    const body = new ReadableStream({ async start(ctl) { for (let i = 0; i < text.length; i += 10) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: text.slice(i, i + 10) } }] }) + '\n\n')); await new Promise((q) => setTimeout(q, 2)); } ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close(); } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }); };
  runUserscript(X, USER);
  const L = X.__tamperos_tl, ta = X.document.getElementById('in');
  X.document.querySelector('.go').addEventListener('click', async () => { ta.value = ''; const r = await X.fetch('https://api.nolabel.example/v1/chat', { method: 'POST' }); const rd = r.body.getReader(); while (!(await rd.read()).done); });
  L.tl.mode = 'attach'; L.tlStart();
  ta.value = 'цель'; X.document.querySelector('.go').click();
  for (let i = 0; i < 60 && !L.tl.pending; i++) await new Promise((q) => setTimeout(q, 300));
  const d = X.__tamperos.diagText();
  const c1 = /📊 total: 1\/1/.test(L.tl.pending || '') && /ушло без стартового промпта \(кнопку отправки не узнал/.test(d) && L.tl.preamble === true;
  console.log((c1 ? 'OK   ' : 'FAIL ') + `кнопку отправки не узнал, но запрос модели пошёл: ход засчитан, документ прогнан, стартовый промпт ждёт следующего сообщения (${L.tl.status})`);
  L.tlStop('конец теста');
  return ok && c1;
}

// tos4: на странице уже работает другая ТамперОС (tos3 под другим именем запустилась раньше) — tos4 не встаёт рядом
async function otherCopy(ok) {
  const X = tab('other', 'https://other.example/', '<!doctype html><body><pre><code>!table: t\n| 1 | `!?1 == 1` |</code></pre></body>');
  X.__TAMPEROS_TEST__ = true;
  X.__tamperos_on = 'tos4 0.6.0';   // метка копии, что запустилась раньше (обёрнутый fetch tos3 в jsdom не проверить: окно теста связывает функции)
  globalThis.__menu = {};
  runUserscript(X, USER);
  await new Promise((q) => setTimeout(q, 600));
  const c1 = !X.__tamperos && X.document.querySelectorAll('.tos-box').length === 0 && Object.keys(globalThis.__menu).some((k) => /tos4 не запущена: на странице уже есть tos4 0\.6\.0/.test(k));
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'на странице уже есть другая ТамперОС: tos4 не запустилась, в меню строка об этом');
  return ok && c1;
}

// 0.5.11: «что разрешает сайт» в диагностике — живые пробы по нажатию «диагностика» (его вопрос 2027-01-02).
async function sitePerms(ok) {
  const run = async (name, net) => {
    const P = tab(name, `https://${name}.example/`, `<!doctype html><head><meta http-equiv="Content-Security-Policy" content="script-src 'self' blob:; connect-src 'self'"></head><body><p>x</p></body>`);
    P.__TAMPEROS_TEST__ = true; P.__probeNet = net;
    runUserscript(P, USER);
    await new Promise((q) => setTimeout(q, 600));
    const before = P.__probes || 0;
    P.__tamperos.showPanel(null);
    const pane = P.__tamperos.getWin().shadowRoot.querySelector('.p.rep');
    pane.querySelector('.rd').click();
    const first = pane.querySelector('.rt').textContent;
    for (let i = 0; i < 40 && !/пробы готовы/.test(pane.querySelector('.rst').textContent); i++) await new Promise((q) => setTimeout(q, 250));
    return { before, first, full: pane.querySelector('.rt').textContent, st: pane.querySelector('.rst').textContent, probes: P.__probes || 0 };
  };
  const a = await run('permok', 'ok');
  const sec = (t) => t.split('\n').filter((l, i, all) => { const s0 = all.findIndex((x) => /^— что разрешает сайт/.test(x)); return s0 >= 0 && i >= s0 && i < s0 + 13; }).join('\n');
  const c1 = a.before === 0 && /— что разрешает сайт \(живые пробы .*идут…\) —/.test(a.first) && /проверяю…/.test(a.first);
  console.log((c1 ? 'OK   ' : 'FAIL ') + `без нажатия проб нет (${a.before}); по «диагностика» отчёт сразу, пробы дописываются («проверяю…»)`);
  const A = sec(a.full);
  const c2 = /пробы готовы/.test(a.st) && a.probes === 1 && /воркер из blob: да/.test(A) && /WebAssembly в воркере: да/.test(A) && /eval в воркере: да/.test(A) && /new Function в воркере: да/.test(A) &&
    /fetch с cdn\.jsdelivr\.net .*: да: HTTP 200/.test(A) && !/importScripts/.test(A) && /eval в воркере: да \(машине vos\.js не нужен\)/.test(A) && /IndexedDB в воркере .*: да: открыть, записать, прочитать, удалить/.test(A) &&
    /crossOriginIsolated: нет; SharedArrayBuffer: /.test(A) && /CSP в meta страницы: script-src 'self' blob:; connect-src 'self'/.test(A);
  console.log((c2 ? 'OK   ' : 'FAIL ') + 'сеть пускает: все пробы «да», meta CSP показан:\n' + A.split('\n').map((l) => '    ' + l).join('\n'));
  const b = await run('permcsp', 'csp');
  const B = sec(b.full);
  const c3 = /fetch с cdn\.jsdelivr\.net .*: нет: TypeError: Failed to fetch.*без этого машина не поднимется/.test(B) && /WebAssembly в воркере: да/.test(B);
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'сеть или CSP не пускают: fetch и importScripts «нет» с причиной, остальное «да»');
  return ok && c1 && c2 && c3;
}

// 0.5.11: петля на Cohere (живая диагностика 2027-01-02). Поток v2 как у сайта: блок рассуждений (index 0), текст в
// блоке index 1, message-end, [DONE]. GET со списком моделей — не ответ модели. Сообщения человека на странице не
// находятся (первые строки человека на Cohere как строки модели) — твоя отправка кнопкой сама новый ход. Журнал без
// одинаковых строк подряд.
async function cohereLoop(ok) {
  const X = tab('cohloop', 'https://dashboard.cohere.example/playground/chat', '<!doctype html><body><div class="feed"></div><div class="box"><textarea placeholder="Message..." id="in"></textarea><button class="send">Send ⏎</button></div></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  const replies = ['Проверяю.\n```\n!table: a\n| 1 | `!?1 + 1 == 2` |\n```', 'Привет! Чем помочь?', '```\n!table: b\n| 1 | `!?2 * 2 == 4` |\n```'];
  let turn = 0; const seen = [];
  const d = (o) => 'data: ' + JSON.stringify(o) + '\n\n';
  X.fetch = async (u, o) => {
    const enc = new TextEncoder();
    if (!o || (o.method || 'GET') === 'GET') return new Response('{"models":[{"name":"command-a-reasoning"}]}', { status: 200, headers: { 'content-type': 'application/json' } });
    const text = replies[Math.min(turn, replies.length - 1)]; turn++;
    const ev = [d({ id: 'x' + turn, type: 'message-start', delta: { message: { role: 'assistant', content: [], tool_plan: '', tool_calls: [], citations: [] } } }),
      d({ type: 'content-start', index: 0, delta: { message: { content: { type: 'thinking', thinking: '' } } } }),
      d({ type: 'content-delta', index: 0, delta: { message: { content: { thinking: 'The' } } } }), d({ type: 'content-delta', index: 0, delta: { message: { content: { thinking: ' user wants' } } } }),
      d({ type: 'content-end', index: 0 }), d({ type: 'content-start', index: 1, delta: { message: { content: { type: 'text', text: '' } } } })];
    for (let i = 0; i < text.length; i += 7) ev.push(d({ type: 'content-delta', index: 1, delta: { message: { content: { text: text.slice(i, i + 7) } } } }));
    ev.push(d({ type: 'content-end', index: 1 }), d({ type: 'message-end', delta: { finish_reason: 'COMPLETE', usage: { billed_units: { input_tokens: 4, output_tokens: 9 } } } }), 'data: [DONE]\n\n');
    const body = new ReadableStream({ async start(ctl) { for (const e of ev) { ctl.enqueue(enc.encode(e)); await new Promise((q) => setTimeout(q, 2)); } ctl.close(); } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(X, USER);
  const L = X.__tamperos_tl, T = X.__tamperos, ta = X.document.getElementById('in'), btn = X.document.querySelector('.send');
  const feed = (t) => { const b = X.document.createElement('div'); b.className = 'bubble'; b.textContent = t; X.document.querySelector('.feed').appendChild(b); };
  const send = async () => { const t = ta.value; if (!t.trim()) return; ta.value = ''; seen.push(t); feed(t);
    const r = await X.fetch('https://api.cohere.example/v2/chat', { method: 'POST' }); const rd = r.body.getReader(); let all = '';
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += new TextDecoder().decode(value); } };
  btn.addEventListener('click', () => { send(); });
  const wait = async (cond, n = 60) => { for (let i = 0; i < n && !cond(); i++) await new Promise((q) => setTimeout(q, 300)); return cond(); };
  const tap = () => { btn.dispatchEvent(new X.PointerEvent('pointerdown', { bubbles: true })); btn.dispatchEvent(new X.PointerEvent('pointerup', { bubbles: true })); btn.click(); };
  await X.fetch('https://api.cohere.example/v1/models?endpoint=chat');
  L.tl.mode = 'attach'; L.tlStart();
  await new Promise((q) => setTimeout(q, 400));
  await X.fetch('https://api.cohere.example/v1/models?endpoint=chat');
  await new Promise((q) => setTimeout(q, 4000));
  const c1 = /жду твоё первое сообщение/.test(L.tl.status) && !/нет документа/.test(T.diagText());
  console.log((c1 ? 'OK   ' : 'FAIL ') + `Cohere: GET со списком моделей (до и после «Начать») не ответ модели, петля ждёт первое сообщение: ${L.tl.status}`);
  ta.value = 'Посчитай 1+1'; tap();
  await wait(() => !!L.tl.pending);
  const cap = T.CAPS.filter((c) => /v2\/chat/.test(c.url)).pop() || {};
  const c2 = /^Ты подключена/.test(seen[0] || '') && /📊 total: 1\/1/.test(L.tl.pending || '') && /^Проверяю\./.test(cap.text || '') && !/user wants/.test(cap.text || '') && cap.finish === 'COMPLETE';
  console.log((c2 ? 'OK   ' : 'FAIL ') + `Cohere: поток как у сайта (рассуждения, текст в index 1, [DONE]) прочитан без рассуждений, документ прогнан: ${JSON.stringify((cap.text || '').slice(0, 30))}, конец ${cap.finish}`);
  ta.value = '📎 результат машины'; await new Promise((q) => setTimeout(q, 100));
  tap();
  await wait(() => L.tl.wait);
  const c3 = seen.length === 2 && /📊 total: 1\/1/.test(seen[1] || '') && L.tl.wait;
  console.log((c3 ? 'OK   ' : 'FAIL ') + 'результат ушёл твоим нажатием, ответ без документа — петля ждёт тебя');
  await new Promise((q) => setTimeout(q, 3500));
  ta.value = 'а теперь посчитай 2*2'; tap();
  await wait(() => !!L.tl.pending);
  const c4 = seen.length === 3 && seen[2] === 'а теперь посчитай 2*2' && /\[b\]/.test(L.tl.pending || '') && /📊 total: 1\/1/.test(L.tl.pending || '');
  console.log((c4 ? 'OK   ' : 'FAIL ') + `твоё сообщение кнопкой, хотя сообщений человека на странице не видно: петля продолжила, второй документ прогнан (${L.tl.status})`);
  for (let i = 0; i < 5; i++) T.L('проба повтора'); T.L('другая строка');
  const log = T.diagText().split('\n').filter((l) => /^\d\d:\d\d:\d\d\.\d{3} /.test(l)).map((l) => l.slice(13));
  let dup = 0; for (let i = 1; i < log.length; i++) if (log[i] === log[i - 1]) dup++;
  const c5 = dup === 0 && log.includes('проба повтора (×5)') && log[log.length - 1] === 'другая строка';
  console.log((c5 ? 'OK   ' : 'FAIL ') + `журнал: одинаковых строк подряд ${dup}, повторы свёрнуты в «×N» (${log.filter((l) => /×\d+\)$/.test(l)).length} строк)`);
  L.tlStop && L.tlStop('конец теста');
  return ok && c1 && c2 && c3 && c4 && c5;
}

// 0.5.11: машина не поднялась (Cohere: «Pyodide не поднялся: NetworkError»). В коробке понятная ошибка (что и с
// какого хоста, CSP или сеть) и «копировать всё» есть и тут: ошибка, источник, документ. Буфер сначала отказывает.
// 0.6.1: HuggingChat (chat-ui, huggingface.co/chat). Поток и разметка — наши, по коду chat-ui d5bc26d
// (conversationRequest.ts, consumeMessageUpdates.ts, mergeFinalAnswer.ts, ChatMessage.svelte) и отчёту Владимира с айфона.
async function huggingChat(ok) {
  let huggingLoopOk = false;
  const N = '\0', J = (evs) => evs.map((e) => JSON.stringify(e) + '\n');
  const tok = (s, n) => { const o = []; for (let i = 0; i < s.length; i += n) o.push({ type: 'stream', token: s.slice(i, i + n).padEnd(16, N) }); return o; };
  // документ модели: README в тройных кавычках с пустыми строками и ``` внутри, поэтому внешний блок — ````
  const readme = '# Проект\n\nСборка:\n\n```bash\nmake\n```\n\nКонец.';
  const doc = '````tvp\n!def readme()\n    return """' + readme + '"""\n!table: r\n| что | слот |\n|---|---|\n| тройные кавычки | `!?readme().count(chr(96) * 3) == 2` |\n| пустые строки | `!?readme().count("\\n\\n") == 3` |\n````';
  const ans = 'Вот документ:\n\n' + doc + '\n\nконец';
  const base = [{ type: 'status', status: 'started' }, { type: 'title', title: 'Тест' }, { type: 'reasoning', subtype: 'status', status: 'Thinking' },
    { type: 'reasoning', subtype: 'stream', token: 'черновик: !def x():\n| 1 | `!?1 == 2` |' }];
  const streams = {
    plain: J([...base, ...tok(ans, 3), { type: 'finalAnswer', text: ans, interrupted: false }]).concat([' '.repeat(4096), JSON.stringify({ type: 'status', status: 'finished' }) + '\n']),
    cut: J([...base, ...tok(ans.slice(0, 40), 5)]),
    tools: J([{ type: 'status', status: 'started' }, ...tok('Смотрю в сеть.', 4), { type: 'tool', subtype: 'call', uuid: 'u', call: { name: 'web', parameters: {} } },
      { type: 'tool', subtype: 'result', uuid: 'u', result: { status: 'success', outputs: [] } }, { type: 'finalAnswer', text: 'Итог.', interrupted: false }]).concat([' '.repeat(4096)]),
    toolsSame: J([...tok('Всё готово.', 4), { type: 'tool', subtype: 'call', uuid: 'u', call: { name: 'x', parameters: {} } }, { type: 'finalAnswer', text: 'Всё готово.', interrupted: false }]),
    stopped: J([...tok('Начало ответа, и дальше', 4), { type: 'finalAnswer', text: 'Начало ответа', interrupted: true }]),
    think: J([...tok('<think>про себя</think>Ответ: 4', 4), { type: 'finalAnswer', text: '<think>про себя</think>Ответ: 4', interrupted: false }]),
    error: J([{ type: 'status', status: 'started' }, { type: 'status', status: 'error', message: 'Model is overloaded', statusCode: 503 }]),
    service: J([{ type: 'status', status: 'started' }, { type: 'status', status: 'keepAlive' }]),
    ollama: J([{ model: 'm', message: { role: 'assistant', content: 'При' } }, { model: 'm', message: { role: 'assistant', content: 'вет' }, done: true, done_reason: 'stop' }]),
    otherType: J([{ type: 'delta', text: 'Раз' }, { type: 'delta', text: ' два' }]),
  };
  const X = tab('hchat', 'https://hchat.example/chat/', '<!doctype html><body><main></main><textarea placeholder="Ask anything" role="combobox"></textarea><button type="submit" aria-label="Send message">➤</button></body>');
  X.__TAMPEROS_TEST__ = true; X.TextDecoder = TextDecoder;
  let next = 'plain', cutAt = 7;
  X.fetch = async () => {
    const enc = new TextEncoder(), b = enc.encode(streams[next].join(''));
    const body = new ReadableStream({ async start(ctl) { for (let i = 0; i < b.length; i += cutAt) { ctl.enqueue(b.slice(i, i + cutAt)); if (i % (cutAt * 40) === 0) await new Promise((q) => setTimeout(q, 0)); } ctl.close(); } });
    return new Response(body, { status: 200, headers: { 'content-type': 'application/jsonl' } });
  };
  runUserscript(X, USER);
  const T = X.__tamperos;
  const run = async (name, url) => { next = name; const r = await X.fetch(url || 'https://hchat.example/chat/conversation/abc', { method: 'POST' }); const rd = r.body.getReader(); while (!(await rd.read()).done); await new Promise((q) => setTimeout(q, 30)); return T.CAPS[T.CAPS.length - 1]; };
  const res = {};
  for (const k of Object.keys(streams)) { const c = await run(k, k === 'ollama' || k === 'otherType' ? 'https://api.example/api/chat' : null); res[k] = { text: c.text, siteError: c.siteError, service: c.service, format: c.format }; }
  const checks = [
    ['ответ один раз, без рассуждений и без \\0 (finalAnswer)', res.plain.text === ans && /^huggingchat/.test(res.plain.format)],
    ['поток оборван без finalAnswer: сумма кусков потока', res.cut.text === ans.slice(0, 40)],
    ['с инструментами: текст до них и итог, через пустую строку', res.tools.text === 'Смотрю в сеть.\n\nИтог.'],
    ['с инструментами итог повторяет поток: один раз', res.toolsSame.text === 'Всё готово.'],
    ['остановлен кнопкой: текст до точки остановки', res.stopped.text === 'Начало ответа'],
    ['<think> внутри ответа убран', res.think.text === 'Ответ: 4'],
    ['status error — ошибка сайта, текста нет', res.error.siteError === 'Model is overloaded (503)' && res.error.text === ''],
    ['только status — служебный поток', res.service.service === true && res.service.text === ''],
    ['ollama ndjson как раньше', res.ollama.text === 'Привет' && /^ndjson/.test(res.ollama.format)],
    ['чужой JSON с type — не HuggingChat, читается как раньше', res.otherType.text === 'Раз два' && /^ndjson/.test(res.otherType.format)],
  ];
  // резы потока в любом месте: по одному байту, по 2, 3, 5, 16, 1000
  const sizes = [1, 2, 3, 5, 16, 1000], bad = [];
  for (const s of sizes) { cutAt = s; const c = await run('plain'); if (c.text !== ans) bad.push(s); }
  cutAt = 7;
  checks.push([`резы по ${sizes.join(', ')} байт (UTF-8 посреди буквы, JSON посреди строки): ответ тот же`, !bad.length]);
  // каждое место одного реза, на сборке напрямую: середина ответа даёт начало ответа, целый поток — весь ответ
  const full = streams.plain.join(''), enc = new TextEncoder(), B = enc.encode(full);
  let cutBad = 0, prefBad = 0, n = 0;
  const lenNoPad = enc.encode(streams.plain.slice(0, -2).join('')).length;
  for (let k = 1; k < lenNoPad; k++) {
    const d = new TextDecoder(), a = d.decode(B.slice(0, k), { stream: true }), b = d.decode(B.slice(k), { stream: true }) + d.decode();
    const c1 = { kind: 'fetch', url: 'https://h/chat/conversation/x', method: 'POST', chunks: [{ text: a }], ct: 'application/jsonl' };
    const r1 = T.assemble(c1), r2 = T.assemble({ ...c1, chunks: [{ text: a }, { text: b }] });
    if (r2.text !== ans) cutBad++;
    if (!ans.startsWith(r1.text)) prefBad++;
    n++;
  }
  checks.push([`один рез в каждом из ${n} мест: целое — ответ (ошибок ${cutBad}), половина — начало ответа (ошибок ${prefBad})`, !cutBad && !prefBad]);
  let all = true;
  for (const [nm, c] of checks) { console.log((c ? 'OK   ' : 'FAIL ') + 'HuggingChat: ' + nm); all = all && c; }
  if (!all) console.log('    ' + JSON.stringify(res, null, 0).slice(0, 3000) + ' bad=' + bad);
  // ```: блоки кода по CommonMark
  const F = T.fences;
  const fz = [
    ['``` внутри строки не закрывает', F('```\na = "```"\nb\n```'), ['a = "```"\nb']],
    ['```python внутри блока не закрывает, голая ``` — закрывает', F('```\nx\n```python\ny\n```\nпосле'), ['x\n```python\ny']],
    ['```` закрывается только ````', F('````\n```\nz\n```\n````'), ['```\nz\n```']],
    ['два блока и незакрытый до конца', F('```a\n1\n```\nтекст\n~~~\n2\n~~~\n```\n3\n'), ['1', '2', '3']],
    ['отступ открытия снимается с тела', F('1. пункт\n   ```\n   !table: t\n   | 1 |\n   ```'), ['!table: t\n| 1 |']],
    ['\\r\\n строки', F('```\r\nq\r\n```\r\n'), ['q\r']],
  ];
  let fa = true;
  for (const [nm, got, want] of fz) { const c = JSON.stringify(got) === JSON.stringify(want); fa = fa && c; console.log((c ? 'OK   ' : 'FAIL ') + 'fences: ' + nm + (c ? '' : ' → ' + JSON.stringify(got))); }
  // разметка HuggingChat по отчёту с айфона: сообщения, Thinking не текст ответа и не документ, «стоп»
  const H = tab('hcdom', 'https://hchat.example/chat/conversation/abc', '<!doctype html><body><div>' +
    '<div data-message-type="user" class="group"><p>Пример: <code>| 1 | `!?1 == 1` |</code></p><table><tbody><tr><td>x</td><td><code>!ex()</code></td></tr></tbody></table></div>' +
    '<div data-message-id="m1" data-message-role="assistant" role="presentation"><div><div><div data-exclude-from-copy class="mb-2"><button>Thinking</button><div>черновик<table><tbody><tr><td>y</td><td><code>!draft()</code></td></tr></tbody></table></div></div>' +
    '<div class="prose"><p>Готово</p><table><tbody><tr><td>z</td><td><code>!?2 + 2 == 4</code></td></tr></tbody></table></div></div></div></div>' +
    '</div><textarea placeholder="Ask anything" role="combobox"></textarea><button aria-label="Stop generating">■</button><button type="submit" aria-label="Send message">➤</button></body>');
  H.__TAMPEROS_TEST__ = true; runUserscript(H, USER);
  const HT = H.__tamperos, HL = H.__tamperos_tl, it = HL.inputsText().join('\n'), ms = HT.markers();
  const asst = H.document.querySelector('[data-message-role="assistant"]'), ser = HT.serialize(asst);
  const d1 = /сообщения модели \[общий\]: найдено 1/.test(it) && /сообщения человека \[общий\]: найдено 1/.test(it) && /кнопка «стоп» генерации \[общий\]: найдено 1/.test(it);
  const d2 = ms.length === 1 && !!ms[0].el.closest('.prose') && !/Thinking|черновик|draft/.test(ser) && /Готово/.test(ser);
  console.log((d1 ? 'OK   ' : 'FAIL ') + 'HuggingChat: сообщения модели и человека, кнопка «Stop generating» найдены' + (d1 ? '' : '\n' + it));
  console.log((d2 ? 'OK   ' : 'FAIL ') + `HuggingChat: Thinking не текст ответа и не документ, пример человека не документ (маркеров ${ms.length}): ${JSON.stringify(ser)}`);
  // подставка: ответ HuggingChat с документом (README с ``` и пустыми строками в кавычках) прогнан машиной
  const L = X.__tamperos_tl, ta = X.document.querySelector('textarea'), sb = X.document.querySelector('button[type=submit]');
  sb.addEventListener('click', () => { const t = ta.value; ta.value = ''; X.__sent = (X.__sent || []).concat([t]); run('plain'); });
  L.tl.mode = 'attach'; L.tlStart();
  ta.value = 'Проверь README'; sb.click();
  for (let i = 0; i < 80 && !L.tl.pending; i++) await new Promise((q) => setTimeout(q, 250));
  const c9 = /📊 total: 2\/2/.test(L.tl.pending || '');
  console.log((c9 ? 'OK   ' : 'FAIL ') + `HuggingChat, подставка: документ из потока прогнан (2/2): ${L.tl.status} ${JSON.stringify((L.tl.pending || '').slice(0, 300))}`);
  // 0.6.2: порядок запросов HuggingChat при отправке (по page.svelte и messageUpdates.ts chat-ui): аналитика
  // plausible.io/api/event («ok»), создание чата POST /conversation (JSON без текста), потом поток /conversation/<id>
  // (здесь он приходит через 2,5 с, когда служебные уже кончились), после ответа — GET /api/v2/conversations.
  {
    const Y = tab('hcloop', 'https://hchat.example/chat/', '<!doctype html><body><main></main><textarea placeholder="Ask anything" role="combobox"></textarea><button type="submit" aria-label="Send message">➤</button></body>');
    Y.__TAMPEROS_TEST__ = true; Y.TextDecoder = TextDecoder;
    const awaitDoc = '```\n!def nap()\n    import asyncio\n    await asyncio.sleep(0.01)\n    return 1\n!table: a\n| 1 | `!?nap() == 1` |\n```';
    const bodies = { plain: streams.plain, awaitdef: J([...tok('Проверяю:\n' + awaitDoc, 7), { type: 'finalAnswer', text: 'Проверяю:\n' + awaitDoc, interrupted: false }]) };
    let cur = 'plain'; const log = [];
    Y.fetch = async (url, o) => {
      const m = ((o && o.method) || 'GET').toUpperCase(); log.push(m + ' ' + url);
      if (/plausible/.test(url)) return new Response('ok', { status: 202, headers: { 'content-type': 'text/plain' } });
      if (/\/chat\/conversation$/.test(url)) return new Response('{"conversationId":"c1"}', { status: 200, headers: { 'content-type': 'application/json' } });
      if (/\/api\/v2\/conversations/.test(url)) return new Response('{"conversations":[{"id":"c1","title":"Тест"}],"hasMore":false}', { status: 200, headers: { 'content-type': 'application/json' } });
      await new Promise((q) => setTimeout(q, 2500));
      const b = new TextEncoder().encode(bodies[cur].join(''));
      const body = new ReadableStream({ async start(ctl) { for (let i = 0; i < b.length; i += 97) { ctl.enqueue(b.slice(i, i + 97)); await new Promise((q) => setTimeout(q, 1)); } ctl.close(); } });
      return new Response(body, { status: 200, headers: { 'content-type': 'application/jsonl' } });
    };
    runUserscript(Y, USER);
    const YL = Y.__tamperos_tl, yta = Y.document.querySelector('textarea'), ysb = Y.document.querySelector('button[type=submit]');
    const drain = async (p) => { const r = await p; const rd = r.body.getReader(); while (!(await rd.read()).done); };
    ysb.addEventListener('click', () => {
      const t = yta.value; yta.value = ''; Y.__sent = (Y.__sent || []).concat([t]);
      drain(Y.fetch('https://plausible.io/api/event', { method: 'POST' }));
      drain(Y.fetch('https://hchat.example/chat/conversation', { method: 'POST' })).then(() => drain(Y.fetch('https://hchat.example/chat/conversation/c1', { method: 'POST' })))
        .then(() => drain(Y.fetch('https://hchat.example/chat/api/v2/conversations')));
    });
    YL.tl.mode = 'attach'; YL.tlStart();
    yta.value = 'Проверь README'; ysb.click();
    for (let i = 0; i < 80 && !YL.tl.pending; i++) await new Promise((q) => setTimeout(q, 250));
    const e1 = /📊 total: 2\/2/.test(YL.tl.pending || '');
    console.log((e1 ? 'OK   ' : 'FAIL ') + `HuggingChat: аналитика и создание чата кончились раньше потока — ответ всё равно из потока (2/2): ${YL.tl.status}`);
    await new Promise((q) => setTimeout(q, 400));
    const YT = Y.__tamperos, chat = YT.CAPS.filter((c) => /conversation\/c1$/.test(c.url)).pop();
    const kinds = YT.CAPS.map((c) => `${c.method} ${c.url.replace(/^https:\/\/[^/]+/, '')} → ${c.format}`);
    await YL.tlTakeLast();
    const e2 = !!chat && YL.tl.lastCap === chat.id;
    console.log((e2 ? 'OK   ' : 'FAIL ') + `HuggingChat: «взять последний ответ» берёт поток модели, а не список чатов после него (поток #${chat && chat.id}, взят #${YL.tl.lastCap}); пойманы: ${kinds.join('; ')}`);
    for (let i = 0; i < 40 && YL.tl.busy; i++) await new Promise((q) => setTimeout(q, 250));
    cur = 'awaitdef'; yta.value = '📎 результат машины'; ysb.click();
    const before = YL.tl.pending;
    for (let i = 0; i < 80 && (!YL.tl.pending || YL.tl.pending === before || !/await/.test(YL.tl.pending)); i++) await new Promise((q) => setTimeout(q, 250));
    const e3 = /💥 документ не выполнен: SyntaxError: 'await' outside async function/.test(YL.tl.pending || '') && /для await пиши !def async/.test(YL.tl.pending || '') && YL.tl.on;
    console.log((e3 ? 'OK   ' : 'FAIL ') + `await в !def без async: ошибка уходит модели с подсказкой, петля не встала: ${YL.tl.status} ${JSON.stringify((YL.tl.pending || '').slice(0, 200))}`);
    huggingLoopOk = e1 && e2 && e3;
  }
  return ok && all && fa && d1 && d2 && c9 && huggingLoopOk;
}

async function bootFail(ok) {
  const P = tab('bootfail', 'https://bootfail.example/', '<!doctype html><body><pre><code>!table: t\n| 1 | `!?1 == 1` |</code></pre></body>');
  P.__TAMPEROS_TEST__ = true; P.__failBoot = true;
  runUserscript(P, USER);
  await new Promise((r) => setTimeout(r, 1500));
  const box = runBoxes(P.document)[0].shadowRoot, q = (s) => box.querySelector(s);
  const c0 = q('.ca').hidden && q('.cs').hidden;
  q('.go').click();
  let st = '';
  for (let i = 0; i < 60 && !/💥/.test(st); i++) { await new Promise((r) => setTimeout(r, 250)); st = q('.sum').textContent; }
  const c1 = /💥 .*vos\.js не поднялась: не загрузился base\.vwpk с хоста cdn\.jsdelivr\.net \(https:\/\/cdn\.jsdelivr\.net\/gh\/vovach777\/vos\.js@e57ea2a\/mach\/\): запрос не прошёл \(отказ через \d+ мс/.test(st) &&
    /причина может быть в CSP сайта или в сети, политику сайта скрипт не обходит/.test(st) && !/не найден/.test(st);
  console.log((c1 ? 'OK   ' : 'FAIL ') + 'машина не поднялась: в коробке что не загрузилось, с какого хоста и что причина в CSP или сети:\n    ' + st);
  const c2 = c0 && !q('.ca').hidden && q('.cs').hidden;
  let wt = 0;
  Object.defineProperty(P.navigator, 'clipboard', { configurable: true, value: { writeText: () => { wt++; return Promise.reject(new Error('NotAllowedError')); } } });
  P.document.execCommand = () => false;
  q('.ca').click();
  await new Promise((r) => setTimeout(r, 1700));
  const ta = box.querySelector('textarea'), sel = ta ? ta.value.slice(ta.selectionStart, ta.selectionEnd) : '';
  const c3 = wt === 1 && /💥 прогон не удался: .*vos\.js не поднялась/.test(sel) && /\nисточник: DOM/.test(sel) && /— что мост отправил —\n\[источник: DOM[^\]]*\]\n!table: t\n\| 1 \| `!\?1 == 1` \|/.test(sel);
  Object.defineProperty(P.navigator, 'clipboard', { configurable: true, value: { writeText: (t) => { wt++; P.__clip = t; return Promise.resolve(); } } });
  q('.ca').click();
  await new Promise((r) => setTimeout(r, 50));
  const c4 = /^💥 прогон не удался: .*vos\.js не поднялась/.test(P.__clip || '') && /!table: t/.test(P.__clip || '');
  console.log((c2 && c3 && c4 ? 'OK   ' : 'FAIL ') + `после сбоя «копировать всё» видна (до прогона скрыта, «сводка» скрыта), буфер отказал — текст выделен (${sel.length} симв.), буфер работает — скопировано ошибка + документ`);
  return ok && c1 && c2 && c3 && c4;
}

// Сайт, который теряет куски потока при показе (как oxalpha): ответ приходит SSE-потоком через fetch,
// фронт рисует его в <pre>, но выбрасывает каждый 7-й кусок. Мост должен взять документ из перехвата.
async function lossySite(ok) {
  const r8 = fs.readFileSync(path.join(docsDir, 'r8_mandatory.md'), 'utf8');
  const md = 'Вот документ:\n\n```text\n' + r8 + '\n```\n';
  const pieces = []; for (let i = 0; i < md.length; i += 37) pieces.push(md.slice(i, i + 37));
  store.set('tos.auto', { 'chat.example': true, 'lossy.example': true });
  // на странице уже есть старый ответ «из истории» (p6 блоком кода) — для него потока нет, он должен идти из DOM
  const p6 = fs.readFileSync(path.join(docsDir, 'p6_init_var.md'), 'utf8');
  const Z = tab('lossy', 'https://lossy.example/chat', `<!doctype html><body><div class="messages"><div class="msg old"><pre><code>${p6.replace(/&/g, '&amp;').replace(/</g, '&lt;')}</code></pre></div></div></body>`);
  Z.__TAMPEROS_TEST__ = true;
  Z.TextDecoder = TextDecoder;
  Z.fetch = async (url) => {
    const enc = new TextEncoder();
    const body = new ReadableStream({ async start(ctl) {
      for (const p of pieces) { ctl.enqueue(enc.encode('data: ' + JSON.stringify({ choices: [{ delta: { content: p } }] }) + '\n\n')); await new Promise((r) => setTimeout(r, 5)); }
      ctl.enqueue(enc.encode('data: [DONE]\n\n')); ctl.close();
    } });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  runUserscript(Z, USER);                            // мост ставит перехват fetch
  await new Promise((r) => setTimeout(r, 2500));     // старый ответ уже замечен мостом до потока
  // «фронт сайта»: читает поток сам и рисует его с потерями
  const res = await Z.fetch('/api/chat', { method: 'POST' });
  const rd = res.body.getReader(), dec = new TextDecoder(); let buf = '', shown = '', k = 0;
  for (;;) { const { done, value } = await rd.read(); if (done) break; buf += dec.decode(value, { stream: true }); }
  for (const l of buf.split('\n')) { if (!l.startsWith('data: ') || l === 'data: [DONE]') continue; const p = JSON.parse(l.slice(6)).choices[0].delta.content; if (++k % 7) shown += p; }
  const fence = shown.match(/```text\n([\s\S]*?)(```|$)/);
  const msg = Z.document.createElement('div'); msg.className = 'msg';
  const pre = Z.document.createElement('pre'), code = Z.document.createElement('code'); code.textContent = fence ? fence[1] : shown;
  pre.appendChild(code); msg.appendChild(pre); Z.document.querySelector('.messages').appendChild(msg);
  const t = Z.__tamperos;
  let sums = [];
  for (let i = 0; i < 60 && !(sums.length === 2 && sums.every((x) => /total/.test(x))); i++) {
    await new Promise((r) => setTimeout(r, 500));
    sums = runBoxes(Z.document).map((b) => b.shadowRoot.querySelector('.sum').textContent);
  }
  console.log('--- сайт с потерями ---\n' + sums.join('\n---\n'));
  const sum = sums.find((x) => /r8-alpha/.test(x)) || '', old = sums.find((x) => !/r8-alpha/.test(x)) || '';
  const c7 = /total: 1\/1/.test(old) && /источник: DOM/.test(old);
  console.log((c7 ? 'OK   ' : 'FAIL ') + 'старый ответ из истории не перепутан с потоком нового: взят DOM');
  const oldRoot = Z.document.querySelector('.msg.old pre');
  const again = t.pick(oldRoot, oldRoot.textContent);
  const c8 = /^DOM \(для этого ответа поток не пойман/.test(again.source);
  console.log((c8 ? 'OK   ' : 'FAIL ') + 'после потока старый ответ всё равно DOM: ' + again.source);
  ok = ok && c7 && c8;
  // кнопка «копировать сводку» у прогона: в буфер идут только 📊 и провалы
  let clip = ''; Z.__clipSink = (t) => { clip = t; };
  const boxes = runBoxes(Z.document);
  const r8box = boxes.find((b) => /r8-alpha/.test(b.shadowRoot.querySelector('.sum').textContent));
  r8box.shadowRoot.querySelector('.cs').click();
  const c9 = /^📊 \[r8-alpha\] passed 5\/5/.test(clip) && !/источник/.test(clip);
  console.log((c9 ? 'OK   ' : 'FAIL ') + 'копировать сводку: ' + JSON.stringify(clip.split('\n')[0]) + ', без источника');
  r8box.shadowRoot.querySelector('.ca').click();
  const c10 = /что мост отправил/.test(clip) && /источник: перехват/.test(clip);
  console.log((c10 ? 'OK   ' : 'FAIL ') + 'копировать всё: сводка, слоты и отправленный документ');
  ok = ok && c9 && c10;
  const c5 = /total: 14\/14/.test(sum) && /источник: перехват #1/.test(sum) && /⚠ на экране только \d+% текста потока/.test(sum);
  console.log((c5 ? 'OK   ' : 'FAIL ') + 'сайт теряет куски на экране, мост взял документ из перехваченного потока: 14/14');
  const st = t.streamText();
  console.log(st.split('\n').filter((l) => /^===|формат|разница|\[-/.test(l)).slice(0, 8).join('\n'));
  const c6 = /формат: sse/.test(st) && /разница поток → экран, \d+ мест/.test(st) && /⟦0 \+\d+мс⟧/.test(st);
  console.log((c6 ? 'OK   ' : 'FAIL ') + 'диагностика потока: сырой поток с границами кусков, sse, разница с экраном');
  // плавающее окно: сайт вообще не показал документ (только поток), прогон из окна
  const Y = tab('blind', 'https://blind.example/chat', '<!doctype html><body><div class="messages"></div></body>');
  Y.__TAMPEROS_TEST__ = true; Y.TextDecoder = TextDecoder; Y.fetch = Z.fetch;
  runUserscript(Y, USER);
  const r2 = await Y.fetch('/api/chat', { method: 'POST' }); const rd2 = r2.body.getReader(); for (;;) { const { done } = await rd2.read(); if (done) break; }
  const ty = Y.__tamperos;
  await new Promise((r) => setTimeout(r, 1500));
  const w = ty.getWin();
  const c11 = !!w && /потоков 1/.test(w.shadowRoot.querySelector('.t').textContent) && /перехват: fetch/.test(w.shadowRoot.querySelector('.t').textContent);
  console.log((c11 ? 'OK   ' : 'FAIL ') + 'окно появилось само, когда пойман поток: ' + (w ? w.shadowRoot.querySelector('.t').textContent : 'нет окна'));
  w.shadowRoot.querySelector('.tabs button[data-t="docs"]').click();
  await new Promise((r) => setTimeout(r, 1200));
  const db = w.shadowRoot.querySelector('.docs .tos-box');
  db.shadowRoot.querySelector('.go').click();
  let ws = '';
  for (let i = 0; i < 60 && !/total/.test(ws); i++) { await new Promise((r) => setTimeout(r, 500)); ws = db.shadowRoot.querySelector('.sum').textContent; }
  const c12 = /total: 14\/14/.test(ws) && /источник: перехват #1/.test(ws) && Y.document.querySelectorAll('pre').length === 0;
  console.log((c12 ? 'OK   ' : 'FAIL ') + 'на странице документа нет вовсе, прогон из окна по потоку: ' + (ws.split('\n').find((l) => /total/.test(l)) || ws));
  w.shadowRoot.querySelector('.min').click();
  const c13 = w.shadowRoot.querySelector('.main').style.display === 'none' && ty.wstate().collapsed === true && store.get('tos.win.blind.example').collapsed === true;
  console.log((c13 ? 'OK   ' : 'FAIL ') + 'окно сворачивается, состояние запомнено для сайта');
  return ok && c5 && c6 && c11 && c12 && c13;
}

(async () => {
  // ---- вкладка-чат ----
  const docP6 = fs.readFileSync(path.join(docsDir, 'p6_init_var.md'), 'utf8');
  const chat = `<!doctype html><body><main class="thread">
    <div class="msg user"><div class="txt">Прогони, пожалуйста, раунд 8.</div></div>
    <div class="msg bot"><div class="md">
      <p>Вот документ.</p>
      <pre><div class="hdr">python <button>Copy</button></div><code>!def raises(fn)
    try:
        fn()
    except Exception:
        return True
    return False</code></pre>
      <p>!init: TIMEOUT = 3, strict = false
!table: r8-alpha</p>
      <table><thead><tr><th>#</th><th>слот</th></tr></thead><tbody>
        <tr><td>1</td><td><code>!?TIMEOUT == 3</code></td></tr>
        <tr><td>2</td><td><code>!?strict == False</code></td></tr>
        <tr><td>3</td><td><code>!2 ** 12</code></td></tr>
        <tr><td>4</td><td><code>!"x" * 4</code></td></tr>
        <tr><td>5</td><td><code>!journal["a.v"] = prep__r8_alpha__1</code></td></tr></tbody></table>
      <p>!table: r8-beta</p>
      <div class="tw"><table><thead><tr><th>#</th><th>слот</th></tr></thead><tbody>
        <tr><td>1</td><td><code>!?journal["a.v"] == 4096</code></td></tr>
        <tr><td>2</td><td><code>!?raises(lambda: prep__r8_alpha__1)</code></td></tr>
        <tr><td>3</td><td><code>!"beta".upper()</code></td></tr>
        <tr><td>4</td><td><code>!?all(n.startswith("prep__r8_beta") for n in globals() if n.startswith("prep__"))</code></td></tr>
        <tr><td>5</td><td><code>!journal["b.done"] = True</code></td></tr></tbody></table></div>
      <p>!table: r8-gamma</p>
      <table><thead><tr><th>#</th><th>слот</th></tr></thead><tbody>
        <tr><td>1</td><td><code>!?sorted(journal.keys()) == ["a.v", "b.done"]</code></td></tr>
        <tr><td>2</td><td><code>!?raises(lambda: prep__r8_alpha__1)</code></td></tr>
        <tr><td>3</td><td><code>!journal["a.v"] = 1</code></td></tr>
        <tr><td>4</td><td><code>!?journal["a.v"] == 1</code></td></tr></tbody></table>
    </div></div>
    <div class="msg bot"><div class="md"><p>А это блоком кода:</p><div class="cb"><div class="cbh">tvp <button class="cp">Copy</button></div><pre><code class="language-tvp">${docP6.replace(/&/g, '&amp;').replace(/</g, '&lt;')}</code></pre></div></div></div>
  </main></body>`;
  store.set('tos.auto', { 'chat.example': true });
  const C = tab('chat', 'https://chat.example/c/1', chat);
  C.__TAMPEROS_TEST__ = true;
  // кнопка Copy сайта у блока кода кладёт текст кода в буфер, как на настоящих чатах
  Object.defineProperty(C.navigator, 'clipboard', { configurable: true, value: { writeText: async () => {} } });
  C.document.querySelector('.cp').addEventListener('click', () => C.navigator.clipboard.writeText(C.document.querySelector('.cb code').textContent));
  runUserscript(C, USER);                            // мост (в песочнице)
  const t = C.__tamperos;
  const cs = t.clusters();
  console.log('кластеров:', cs.length, cs.map((c) => c.length));
  const rootText = t.serialize(t.rootOf(cs[0], cs));
  console.log("--- 2-й корень ---\n" + t.serialize(t.rootOf(cs[1], cs)) + "\n---", t.rootOf(cs[1], cs).tagName);
  console.log('--- текст, который мост собрал из отрендеренного ответа ---\n' + rootText + '\n---');
  let ok = true;
  for (let i = 0; i < 160; i++) {
    await new Promise((r) => setTimeout(r, 500));
    const sums = runBoxes(C.document).map((b) => b.shadowRoot.querySelector('.sum').textContent);
    if (sums.length === 2 && sums.every((s) => /total/.test(s))) {
      sums.forEach((s, j) => console.log(`--- коробка ${j + 1} ---\n${s}`));
      ok = /total: 14\/14/.test(sums[0]) && /total: 1\/1/.test(sums[1]);
      const det = runBoxes(C.document)[0].shadowRoot.querySelector('.det').textContent;
      console.log(det.split('\n').slice(0, 3).join('\n') + '\n…');
      // --- диагностика, анализ страницы, сохранение в /home, запись изменений ---
      const diag = t.diagText();
      const c1 = /машина vos\.js \(sh, tcc, Python\): готова/.test(diag) && !/Pyodide/.test(diag) && /поле ввода \[общий\]: /.test(diag) && /ТВП-петля: выкл/.test(diag) && !/tos\.(lock|hb|req|res)/.test(diag);
      console.log((c1 ? 'OK   ' : 'FAIL ') + 'диагностика: машина этой страницы готова, поле ввода, петля; следов канала между вкладками нет'); ok = ok && c1;
      const page = await t.pageText();
      const c2 = /документ 2:/.test(page) && /отправка == Copy: да/.test(page) && /область чата:/.test(page);
      console.log((c2 ? 'OK   ' : 'FAIL ') + 'анализ страницы: 2 документа, отправка совпала с кнопкой Copy сайта, дерево чата'); ok = ok && c2;
      t.showPanel('page');
      const rp = t.getWin().shadowRoot.querySelector('.p.rep'), rq = (c) => rp.querySelector(c);   // 0.5.6: вкладка окна
      rq('.rs').click();
      for (let k = 0; k < 40 && !/сохранено/.test(rq('.rst').textContent); k++) await new Promise((r) => setTimeout(r, 250));
      const savedMsg = rq('.rst').textContent;
      await new Promise((r) => setTimeout(r, 1500));
      const files = JSON.stringify((await C.__tamperos_k.MACH.ls()).files);
      const c3 = /сохранено: \/home\/tamperos-diag\//.test(savedMsg) && /tamperos-diag\//.test(files);
      console.log((c3 ? 'OK   ' : 'FAIL ') + 'сохранение в /home машины: ' + savedMsg); ok = ok && c3;
      // ответ «дописывается кусками»: два блока под одним сообщением + кнопка «Продолжить»
      t.startRec();
      const msg = C.document.createElement('div'); msg.className = 'msg bot';
      C.document.querySelector('main').appendChild(msg);
      const b1 = C.document.createElement('div'); b1.className = 'part'; msg.appendChild(b1);
      for (let k = 0; k < 5; k++) { b1.appendChild(C.document.createTextNode('кусок ' + k + ' ')); await new Promise((r) => setTimeout(r, 100)); }
      const btn = C.document.createElement('button'); btn.textContent = 'Продолжить'; msg.appendChild(btn);
      const b2 = C.document.createElement('div'); b2.className = 'part'; msg.appendChild(b2);
      for (let k = 0; k < 5; k++) { b2.appendChild(C.document.createTextNode('ещё ' + k + ' ')); await new Promise((r) => setTimeout(r, 100)); }
      for (let k = 0; k < 40 && !/остановка/.test(rq('.rt').textContent); k++) await new Promise((r) => setTimeout(r, 500));
      const rep = rq('.rt').textContent;
      console.log(rep.split('\n').slice(0, 12).join('\n'));
      const c4 = /div\.msg\.bot/.test(rep) && /блоков под общим предком, куда шли изменения: 2/.test(rep) && /«Продолжить»/.test(rep);
      console.log((c4 ? 'OK   ' : 'FAIL ') + 'запись изменений: поток, 2 блока, кнопка «Продолжить»'); ok = ok && c4;
      ok = (await lossySite(ok));
      ok = (await hxChat(ok));
      ok = (await tvpLoop(ok));
      ok = (await tvpFinal(ok));
      ok = (await tvpLimit(ok));
      ok = (await tvpManual(ok));
      ok = (await tvpHxLogic(ok));
      ok = (await vosMachine(ok));
      ok = (await vosUnsaved(ok));
      ok = (await tvpAttach(ok));
      ok = (await tvpCont(ok));
      ok = (await lazyKernel(ok));
      ok = (await siteSelectors(ok));
      ok = (await winGeom(ok));
      ok = (await repTab(ok));
      ok = (await oxEmpty(ok));
      ok = (await gradioStreams(ok));
      ok = (await cohere(ok));
      ok = (await bootFail(ok));
      ok = (await cohereLoop(ok));
      ok = (await sitePerms(ok));
      ok = (await attachUnknownBtn(ok));
      ok = (await otherCopy(ok));
      ok = (await huggingChat(ok));
      console.log(ok ? 'E2E OK' : 'E2E FAIL');
      process.exit(ok ? 0 : 1);
    }
  }
  console.log('E2E FAIL: нет результата; журнал:\n' + C.__tamperos.diagText());
  process.exit(1);
})();
