// Страница, где DOM меняется каждые 300 мс без конца (таймер, анимация). До 0.1.5 поиск ждал 700 мс тишины
// и не запускался никогда, кнопка не появлялась. Запуск: NODE_PATH=<node_modules> node test/busy_page.cjs tamperos.user.js
const { JSDOM } = require('jsdom'); const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const d = new JSDOM('<!doctype html><body><div id="clock"></div><div class="m"></div></body>', { url: 'https://busy.example/', runScripts: 'outside-only' });
const w = d.window; const st = new Map();
const gm = { GM_getValue: (k, v) => st.has(k) ? st.get(k) : v, GM_setValue: (k, v) => st.set(k, v), GM_deleteValue: (k) => st.delete(k),
  GM_addValueChangeListener: () => 1, GM_removeValueChangeListener: () => {}, GM_openInTab: () => {}, GM_registerMenuCommand: () => {}, GM_setClipboard: () => {}, GM_listValues: () => [], GM_info: {script: {version: 'test'}} };
setInterval(() => { w.document.getElementById('clock').textContent = String(Date.now()); }, 300);
new w.Function(...Object.keys(gm), src)(...Object.values(gm));
setTimeout(() => { const pre = w.document.createElement('pre'); pre.textContent = '!table: t\n| 1 | `!1` |'; w.document.querySelector('.m').appendChild(pre); }, 500);
setTimeout(() => { const n = [...w.document.querySelectorAll('.tos-box')].filter((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum')).length; console.log((n === 1 ? 'OK   ' : 'FAIL ') + 'кнопка на странице, которая меняется без конца: коробок ' + n); process.exit(n === 1 ? 0 : 1); }, 5000);
