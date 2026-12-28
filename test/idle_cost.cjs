// Сколько работы скрипт делает в ПРОСТОЕ: вкладка чата с историей (есть документ ТВП, окно открыто, сессия hx выбрана)
// и (для версий до 0.4.0, где машина жила в отдельной вкладке) вкладка машины, N секунд без единого действия. Считаем срабатывания таймеров, записи в хранилище Tampermonkey,
// доставки изменений по вкладкам, querySelectorAll (полные обходы DOM) и проходы поиска ТВП.
// Запуск: NODE_PATH=<node_modules с jsdom> node test/idle_cost.cjs tamperos.user.js [секунд]
const { JSDOM } = require('jsdom'); const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8'), SEC = +(process.argv[3] || 60);
const store = new Map(), listeners = []; const cnt = { timers: 0, gmSet: 0, gmDeliver: 0, qsa: 0 };
function gm(tab) {
  return {
    GM_getValue: (k, d) => store.has(k) ? JSON.parse(JSON.stringify(store.get(k))) : d,
    GM_setValue: (k, v) => { cnt.gmSet++; const o = store.get(k); store.set(k, v); for (const l of listeners) if (l.k === k) { cnt.gmDeliver++; setTimeout(() => l.cb(k, o, v, l.tab !== tab), 0); } },
    GM_deleteValue: (k) => store.delete(k), GM_addValueChangeListener: (k, cb) => { listeners.push({ k, cb, tab }); return listeners.length; },
    GM_removeValueChangeListener: () => {}, GM_openInTab: () => {}, GM_registerMenuCommand: () => {}, GM_setClipboard: () => {},
    GM_listValues: () => [...store.keys()], GM_info: { script: { version: 'x' } }, GM_getResourceText: () => '', GM_getResourceURL: () => null,
  };
}
function tab(name, url, html) {
  const w = new JSDOM(html, { url, runScripts: 'outside-only', pretendToBeVisual: true }).window;
  for (const f of ['setTimeout', 'setInterval']) { const o = w[f].bind(w); w[f] = (cb, ms, ...a) => o(function () { cnt.timers++; return cb.apply(this, arguments); }, ms, ...a); }
  for (const P of [w.Document.prototype, w.Element.prototype, w.DocumentFragment.prototype]) { const o = P.querySelectorAll; P.querySelectorAll = function () { cnt.qsa++; return o.apply(this, arguments); }; }
  w.postMessage = (data) => setTimeout(() => w.dispatchEvent(new w.MessageEvent('message', { data, origin: w.location.origin, source: w })), 0);
  return w;
}
const doc = '!table: t\n| 1 | `!1` |';
let hist = '';
for (let i = 0; i < 40; i++) hist += `<div class="msg msg-user"><div class="msg-bubble">вопрос ${i} ${'слово '.repeat(40)}</div></div><div class="msg msg-assistant"><div class="prose"><p>${'ответ '.repeat(80)}</p>${i === 39 ? `<pre><code>${doc}</code></pre>` : ''}</div></div>`;
const old = /function host\(\)/.test(src);
const M = old && tab('m', 'https://vovach777.github.io/tamperos/', '<!doctype html><head><meta name="tamperos-machine" content="v0"></head><body></body>');
if (old) { const g1 = gm('m'); new M.Function(...Object.keys(g1), src)(...Object.values(g1)); }
if (old) M.addEventListener('message', (e) => { if (/"tos":"hello"/.test(e.data)) M.postMessage(JSON.stringify({ tos: 'state', state: 'ready', info: {} })); });
store.set('tos.hx.chat.example', { session: 't1', send: false });
store.set('tos.win.chat.example', { x: 10, y: 10, collapsed: false, hidden: false, tab: 'streams', opened: true });
const C = tab('c', 'https://chat.example/', `<!doctype html><body><div class="messages-wrap">${hist}</div><textarea></textarea></body>`);
setTimeout(() => {
  const g2 = gm('c'); new C.Function(...Object.keys(g2), src)(...Object.values(g2));
  setTimeout(() => {                                     // старт закончился: дальше считаем только простой
    for (const k in cnt) cnt[k] = 0;
    setTimeout(() => {
      console.log(`${process.argv[2].split('/').pop()}: за ${SEC} с простоя — таймеров ${cnt.timers}, записей в хранилище ${cnt.gmSet}, доставок по вкладкам ${cnt.gmDeliver}, querySelectorAll ${cnt.qsa}`);
      process.exit(0);
    }, SEC * 1000);
  }, 5000);
}, 1500);
