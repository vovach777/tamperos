// tos4 (машина только vos.js) в настоящем Chrome на странице со строгой CSP (чужие хосты запрещены, 'wasm-unsafe-eval'
// есть; файлы машины отдаёт этот же сервер как /cdn/…): подъём машины, «подставка» с настоящей машиной, зависший
// слот, F5, две вкладки, перенос /home из tos3 (база IDBFS «/home» Pyodide).   node tos4.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
import fs from 'fs';
const PORT = 8795, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'ignore' });
await new Promise((r) => setTimeout(r, 500));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', userDataDir: '/tmp/prof-tos4-' + process.pid, args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (n, c, x) => { console.log((c ? 'OK   ' : 'FAIL ') + n + (x ? ': ' + x : '')); ok = ok && c; };
const open = async (path) => {
  const p = await br.newPage();
  p.on('pageerror', (e) => console.log('   [pageerror] ' + e.message));
  p.on('console', (m) => { const s = m.text(); if (/Refused|Content Security/.test(s)) console.log('   [csp] ' + s.slice(0, 160)); });
  await p.goto(O + path); await p.waitForFunction(() => window.__tamperos_k && window.__tamperos_tl, { timeout: 30000 });
  return p;
};
const size = fs.statSync(process.argv[2]).size;
console.log(`скрипт: ${(size / 1024).toFixed(0)} КБ`);
// --- A. подъём машины и первый документ по кнопке ▶
const A = await open('/csp/t4a');
const boot = await A.evaluate(async () => {
  const pre = document.createElement('pre'); pre.innerHTML = '<code>!def two()\n    return 1 + 1\n!table: t\n| 1 | `!?two() == 2` |\n| 2 | `!__import__("sys").version.split()[0]` |</code>'; document.body.prepend(pre);
  for (let i = 0; i < 40 && ![...document.querySelectorAll('.tos-box')].some((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum')); i++) await new Promise((q) => setTimeout(q, 100));
  const box = [...document.querySelectorAll('.tos-box')].find((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum')).shadowRoot;
  const t0 = performance.now(); box.querySelector('.go').click();
  for (let i = 0; i < 600 && !/total|💥/.test(box.querySelector('.sum').textContent); i++) await new Promise((q) => setTimeout(q, 100));
  const ms1 = Math.round(performance.now() - t0), sum1 = box.querySelector('.sum').textContent;
  const t1 = performance.now(); box.querySelector('.go').click(); await new Promise((q) => setTimeout(q, 50));
  for (let i = 0; i < 300 && !(/total/.test(box.querySelector('.sum').textContent) && !box.querySelector('.go').disabled); i++) await new Promise((q) => setTimeout(q, 50));
  return { ms1, ms2: Math.round(performance.now() - t1), sum1, det: box.querySelector('.det').textContent, diag: window.__tamperos.diagText().split('\n').filter((l) => /машина|Pyodide|hx/.test(l)).join(' | ') };
});
t('строгая CSP: машина поднялась по ▶ и прогнала документ (Python 3.12)', /total: 2\/2/.test(boot.sum1) && /3\.12\.\d+/.test(boot.det), `первый прогон с подъёмом ${boot.ms1} мс, повторный ${boot.ms2} мс`);
t('в диагностике одна машина, Pyodide нет', /машина vos\.js \(sh, tcc, Python\): готова/.test(boot.diag) && !/Pyodide/.test(boot.diag), boot.diag);
// --- B. «подставка» с настоящей машиной и настоящими нажатиями
await A.evaluate(() => {
  const replies = ['Считаю.\n```\n!table: s\n| 1 | `!sum(p for p in range(2, 1000) if all(p % d for d in range(2, int(p ** 0.5) + 1)))` |\n| 2 | `!?prep__s__1 == 76127` |\n```', 'Готово. DONE'];
  let turn = 0; window.__sent = [];
  const ta = document.querySelector('textarea'), btn = document.querySelector('form button');
  btn.setAttribute('aria-label', 'Отправить');   // как у настоящих чатов: кнопку узнаёт «подставка»
  btn.addEventListener('click', async (e) => {
    const text = ta.value; if (!text.trim()) return;
    window.__sent.push({ text, trusted: e.isTrusted }); ta.value = '';
    const u = document.createElement('div'); u.className = 'msg user'; u.textContent = text; document.body.appendChild(u);
    const r = await fetch('/sse?t=' + encodeURIComponent(replies[Math.min(turn++, replies.length - 1)]));
    const rd = r.body.getReader(); let all = ''; const dec = new TextDecoder();
    for (;;) { const { done, value } = await rd.read(); if (done) break; all += dec.decode(value); }
    const a = document.createElement('div'); a.className = 'msg assistant'; a.textContent = all.split('\n').filter((l) => l.startsWith('data: ') && l !== 'data: [DONE]').map((l) => JSON.parse(l.slice(6)).choices[0].delta.content).join(''); document.body.appendChild(a);
  });
  const L = window.__tamperos_tl; L.tl.mode = 'attach'; L.tlStart();
});
await A.type('textarea', 'Сумма простых до 1000');
await A.click('form button');
await A.waitForFunction(() => window.__tamperos_tl.tl.pending, { timeout: 60000 }).catch(async () => { console.log('DBG', await A.evaluate(() => JSON.stringify({ sent: window.__sent, st: window.__tamperos_tl.tl.status, log: window.__tamperos.diagText().split('\n').slice(-25) }, null, 1))); });
const b1 = await A.evaluate(() => ({ sent: window.__sent.slice(), pending: window.__tamperos_tl.tl.pending, v: document.querySelector('textarea').value }));
t('«подставка»: стартовый промпт ушёл с твоей целью твоим нажатием, машина прогнала ответ, результат ждёт', b1.sent.length === 1 && b1.sent[0].trusted && /^Ты подключена/.test(b1.sent[0].text) && /ЦЕЛЬ: Сумма простых до 1000/.test(b1.sent[0].text) && /📊 total: 2\/2/.test(b1.pending) && /76127/.test(b1.pending) && b1.v === '📎 результат машины',
  JSON.stringify({ n: b1.sent.length, v: b1.v, pending: b1.pending.split('\n').slice(-1)[0] }));
await A.click('form button');
await A.waitForFunction(() => window.__sent.length >= 2 && window.__tamperos_tl.tl.wait, { timeout: 30000 });
const b2 = await A.evaluate(() => ({ sent: window.__sent.slice(), st: window.__tamperos_tl.tl.status }));
t('твоё нажатие отправило результат машины, на DONE петля ждёт тебя', b2.sent[1].trusted && /^📊|\[s\]/.test(b2.sent[1].text) && /76127/.test(b2.sent[1].text) && !/📎/.test(b2.sent[1].text), b2.st);
await A.evaluate(() => window.__tamperos_tl.tlStop('конец проверки'));
// --- C. зависший слот
const C = await A.evaluate(async () => {
  const M = window.__tamperos_k.MACH;
  await M.write('keep.txt', 'до зависания');
  const a = await M.runDoc('!init: TIMEOUT=0.5\n!table: h\n| 1 | `!?sum(range(10**13)) > 0` |\n');
  const b = await M.runDoc('!table: e\n| 1 | `!?1 == 1` |\n');
  const f = await M.read('keep.txt');
  return { a: a.ok ? a.result.summary.split('\n')[0] : a.error, killed: a.ok && a.result.killed, b: b.ok ? b.result.summary.split('\n').pop() : b.error, f: f.text };
});
t('слот висит внутри C: машина остановлена и поднята заново, следующий документ и файлы на месте', C.killed && /total: 1\/1/.test(C.b) && C.f === 'до зависания', JSON.stringify(C));
// --- D. F5
await A.evaluate(() => window.__tamperos_k.MACH.write('f5/a.txt', 'переживу F5'));
await A.reload(); await A.waitForFunction(() => window.__tamperos_k, { timeout: 30000 });
const D = await A.evaluate(async () => (await window.__tamperos_k.MACH.read('f5/a.txt')).text);
t('после F5 файл /home на месте', D === 'переживу F5', JSON.stringify(D));
// --- E. две вкладки
const B = await open('/csp/t4b');
const E = await Promise.all([
  A.evaluate(() => window.__tamperos_k.MACH.runDoc('!table: x\n| 1 | `!?2 * 21 == 42` |\n| 2 | `!?3 == 3` |\n').then((r) => r.ok ? r.result.summary.split('\n')[0] : r.error)),
  B.evaluate(() => window.__tamperos_k.MACH.runDoc('!table: y\n| 1 | `!?5 == 5` |\n').then((r) => r.ok ? r.result.summary.split('\n')[0] : r.error)),
]);
await A.evaluate(() => window.__tamperos_k.MACH.cmd('echo из A > /home/two.txt'));
const E2 = await B.evaluate(async () => { await window.__tamperos_k.MACH.cmd('true'); return (await window.__tamperos_k.MACH.read('two.txt')).text; });
t('две вкладки одного сайта: у каждой своя машина и свой результат, файлы общие', /\[x\] passed 2\/2/.test(E[0]) && /\[y\] passed 1\/1/.test(E[1]) && /из A/.test(E2 || ''), JSON.stringify({ E, E2 }));
// --- F. перенос /home из tos3 (IDBFS Pyodide: база «/home», хранилище FILE_DATA)
const F = await B.evaluate(async () => {
  await new Promise((res, rej) => {
    const q = indexedDB.open('/home', 21);
    q.onupgradeneeded = () => q.result.createObjectStore('FILE_DATA');
    q.onerror = () => rej(q.error);
    q.onsuccess = () => {
      const db = q.result, tx = db.transaction('FILE_DATA', 'readwrite'), st = tx.objectStore('FILE_DATA'), now = new Date();
      st.put({ timestamp: now, mode: 0o40755 }, '/home');
      st.put({ timestamp: now, mode: 0o40755 }, '/home/old');
      st.put({ timestamp: now, mode: 0o100644, contents: new TextEncoder().encode('из tos3') }, '/home/old/note.txt');
      tx.oncomplete = () => { db.close(); res(); };
    };
  });
  const T = window.__tamperos; if (!T.getWin()) T.toggleWin(); T.wstate().tab = 'machine'; T.wstate().collapsed = false; T.renderWin();
  const sh = T.getWin().shadowRoot, box = sh.querySelector('.p.machine') || sh;
  box.querySelector('.ph').click();
  for (let i = 0; i < 100 && !/перенесено|💥|нет/.test(box.querySelector('.ms').textContent); i++) await new Promise((q) => setTimeout(q, 100));
  const r = await window.__tamperos_k.MACH.read('old/note.txt');
  return { ms: box.querySelector('.ms').textContent, text: r.text || r.error, tabs: [...sh.querySelectorAll('.tabs button')].map((b) => b.textContent).join(',') };
});
t('перенос /home из tos3 кнопкой во вкладке «машина»', /перенесено файлов: 1/.test(F.ms) && F.text === 'из tos3' && !/hx/.test(F.tabs), JSON.stringify(F));
// --- G. другая копия ТамперОС уже обернула fetch (tos3 под другим именем запустилась раньше) — tos4 не встаёт рядом
const G = await br.newPage();
await G.evaluateOnNewDocument(() => { const f = window.fetch; const w = function () { return f.apply(this, arguments); }; w.__tos = true; window.fetch = w; });
await G.goto(O + '/csp/t4g'); await new Promise((q) => setTimeout(q, 1500));
const g = await G.evaluate(() => ({ k: !!window.__tamperos_k, boxes: document.querySelectorAll('.tos-box').length }));
t('на странице уже есть другая ТамперОС (обёрнутый fetch): tos4 не запустилась', !g.k && g.boxes === 0, JSON.stringify(g));
console.log(ok ? 'TOS4 OK' : 'TOS4 FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
