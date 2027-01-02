import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PAGE = process.env.PAGE || '/index.html', SRC = process.env.SRC || '';
const PORT = 8765, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT)], { stdio: 'inherit' });
await new Promise((r) => setTimeout(r, 400));
const userDataDir = '/home/claude/try011/profile';
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', userDataDir, args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
const page = await br.newPage();
page.on('console', (m) => console.log('[page]', m.text()));
page.on('pageerror', (e) => console.log('[pageerror]', e.message));
let ok = true; const t = (name, c, extra) => { console.log((c ? 'OK   ' : 'FAIL ') + name + (extra ? ': ' + extra : '')); ok = ok && c; };
await page.goto(O + '/seed.html');
console.log('chrome', await br.version());
// 1. настоящая база Pyodide: IDBFS /home как в воркере tos3
const seed = await page.evaluate(async () => {
  const py = await loadPyodide({ indexURL: '/pyodide/' });
  await py.loadPackage('sqlite3');
  py.FS.mkdirTree('/home'); py.FS.mount(py.FS.filesystems.IDBFS, {}, '/home');
  await new Promise((r) => py.FS.syncfs(true, r));
  py.runPython(`
import os, sqlite3
os.makedirs('/home/sub', exist_ok=True)
open('/home/old.txt','w').write('старый файл Pyodide')
open('/home/sub/a.py','w').write('print(1)\\n')
open('/home/clash.txt','w').write('из Pyodide')
c = sqlite3.connect('/home/plain.db'); c.execute('create table t(x)'); c.execute('insert into t values (7)'); c.commit(); c.close()
w = sqlite3.connect('/home/walmode.db'); w.execute('pragma journal_mode=wal'); w.execute('create table t(x)'); w.execute('insert into t values (1)'); w.commit()
_keep = w   # остаётся открытой: рядом лежит walmode.db-wal
`);
  await new Promise((r) => py.FS.syncfs(false, r));
  return py.runPython("sorted(os.listdir('/home'))").toJs();
});
console.log('Pyodide /home:', JSON.stringify(seed));
const snap0 = await page.evaluate(() => T.idbSnap());
t('база Pyodide /home в IndexedDB', snap0 && Object.keys(snap0.out).length > 3, Object.keys(snap0.out).join(' '));
await page.goto(O + PAGE); await page.addScriptTag({ url: '/helpers.js' }); if (SRC) await page.evaluate((s) => { window.T_SRC = s; }, SRC);
// 2. воркер как в userscript: blob из текста, base — абсолютный адрес, пакеты .vwpk
const A = await page.evaluate(async () => {
  const t0 = performance.now(); const M = await T.mk({ store: 'tos-try' }); window.M = M; const r = await M.ready;
  return { ready: r, ms: Math.round(performance.now() - t0) };
});
t('машина поднялась из blob-воркера', A.ready.k === 'ready', JSON.stringify(A));
const B = await page.evaluate(async () => {
  const a = await M.call({ k: 'cmd', line: 'echo hi; python3 -c "import sqlite3,sys; print(sys.version.split()[0], sqlite3.sqlite_version)"' });
  const w0 = await M.call({ k: 'write', path: 'clash.txt', data: 'из vos.js' });
  const w = await M.call({ k: 'write', path: 'f.txt', data: 'файл до F5' });
  return { a, w, w0 };
});
t('cmd + python3 + sqlite3', B.a.code === 0 && /^hi\n3\.12/.test(B.a.out), JSON.stringify(B.a.out) + ' err ' + JSON.stringify(B.a.err.slice(0, 200)) + ' ' + B.a.ms + ' мс');
t('write сохранён в store до done', B.w.k === 'done' && B.w.saved === true && !B.w.storeError, JSON.stringify(B.w));
// 3. importHome
const C = await page.evaluate(async () => {
  const r = await M.call({ k: 'importHome' });
  const l = await M.call({ k: 'cmd', line: 'ls -la /home /home/sub; cat /home/old.txt; echo; cat /home/clash.txt; echo; python3 -c "import sqlite3;print(sqlite3.connect(\'/home/plain.db\').execute(\'select x from t\').fetchall())"' });
  return { r, l };
});
console.log('importHome:', JSON.stringify(C.r));
console.log(C.l.out, C.l.err);
const snap1 = await page.evaluate(() => T.idbSnap());
t('importHome не тронул исходную базу Pyodide', JSON.stringify(snap0) === JSON.stringify(snap1));
t('importHome: старые файлы на месте, clash не перезаписан, plain.db читается', /старый файл Pyodide/.test(C.l.out) && /из vos\.js/.test(C.l.out) && /\[\(7,\)\]/.test(C.l.out));
t('importHome: база в WAL не скопирована и названа', !/walmode\.db/.test(C.l.out.split('старый')[0]) && JSON.stringify(C.r).includes('walmode'), JSON.stringify(C.r.wal));
// 4. вывод по ходу и срок слота
const D = await page.evaluate(async () => {
  const t0 = performance.now();
  const r = await M.call({ k: 'cell', code: 'import time\nfor i in range(5):\n    print(i, flush=True); time.sleep(0.3)\n"конец"' });
  const outs = (M.outs.get(M.last) || []).map((o) => [Math.round(o.t - t0), o.fd, o.text, o.afterDone]);
  return { r: { done: r.done, value: r.value, out: r.out }, doneAt: Math.round(r._t - t0), outs };
});
t('вывод ячейки приходит по ходу (out до done)', D.outs.length >= 3 && D.outs[0][0] < D.doneAt - 600 && !D.outs[0][3], JSON.stringify(D));
const E = await page.evaluate(async () => {
  const t0 = performance.now();
  const r = await M.call({ k: 'tvp', doc: '!init: TIMEOUT=0.5\n!table: hang\n| 1 | `!?(lambda: all(1 for _ in iter(int, 1)))()` |\n| 2 | `!?1 + 1 == 2` |\n' });
  const ms = Math.round(performance.now() - t0);
  const r2 = await M.call({ k: 'tvp', doc: '!init: TIMEOUT=0.5, strict=False\n!table: s\n| 1 | `!?print("шаг") or True` |\n| 2 | `!?__import__("time").sleep(2) or True` |\n| 3 | `!?2 * 2 == 4` |\n' });
  const r3 = await M.call({ k: 'cell', code: '_tvp_persist is not None' });
  return { sum: r.summary, ms, slots: M.slots.length, sum2: r2.summary, r3: r3.value, killed: M.killed };
});
t('срок слота: висящий цикл прерван', /timeout >0\.5s/.test(E.sum) && !E.killed, E.ms + ' мс; ' + E.sum.split('\n').slice(0, 2).join(' | '));
t('sleep в слоте прерван, следующий слот прошёл, ядро живо', /timeout >0\.5s/.test(E.sum2) && /passed 2\/3/.test(E.sum2) && E.r3 === 'True', E.sum2.split('\n')[0]);

// 5б. документы ТВП в Chrome против обычного CPython
const DD = await page.evaluate(async () => {
  const names = ['p10_pipe_escaped','p11_def_blank','p12_cyrillic_table','p13_def_quotes','p1_init_prep','p2_float_timeout','p3_init_order','p4_pipe','p5_raises_any','p6_init_var','p7_timeout_float_fires','p8_init_prep_dunder','p9_init_override_journal','r8_mandatory'];
  let good = 0; const bad = [];
  for (const n of names) {
    const doc = await (await fetch('/docs/' + n + '.md')).text();
    const want = (await (await fetch('/expected/' + n + '.txt')).text()).replace(/\n$/, '');
    const r = await M.call({ k: 'tvp', doc });
    if (r.k === 'done' && r.summary === want) good++; else bad.push(n + ': ' + (r.summary || r.error || '').split('\n')[0]);
  }
  return { good, n: names.length, bad };
});
t('документы ТВП в Chrome как у обычного Python', DD.good === DD.n, DD.good + '/' + DD.n + (DD.bad.length ? ' ' + JSON.stringify(DD.bad) : ''));
// 5. убитый воркер посреди while True
const F = await page.evaluate(async () => {
  await M.call({ k: 'write', path: 'g.txt', data: 'перед while True' });
  await M.call({ k: 'cell', code: 'open("/home/h.txt","w").write("из ячейки")' });
  M.call({ k: 'cell', code: 'while True: pass' });
  await new Promise((r) => setTimeout(r, 1000));
  M.w.terminate();
  const M2 = await T.mk({ store: 'tos-try' }); const rd = await M2.ready; window.M = M2;
  const l = await M2.call({ k: 'cmd', line: 'cat /home/f.txt /home/g.txt /home/h.txt /home/old.txt' });
  return { rd, out: l.out, err: l.err };
});
t('после убитого воркера посреди while True файлы на месте', F.rd.storeLoaded === true && /до F5/.test(F.out) && /перед while/.test(F.out) && /из ячейки/.test(F.out), JSON.stringify(F));
// 6. перезагрузка страницы
await page.reload(); await page.addScriptTag({ url: '/helpers.js' }); if (SRC) await page.evaluate((s) => { window.T_SRC = s; }, SRC);
const G = await page.evaluate(async () => {
  const M3 = await T.mk({ store: 'tos-try' }); const rd = await M3.ready;
  const l = await M3.call({ k: 'cmd', line: 'cat /home/f.txt /home/g.txt /home/old.txt' });
  const n = await M3.call({ k: 'cmd', line: 'echo x' });
  return { rd, out: l.out, err: l.err, n };
});
t('после F5 файлы видны (настоящая IndexedDB)', G.rd.storeLoaded === true && /до F5/.test(G.out) && /перед while/.test(G.out) && /старый файл/.test(G.out), JSON.stringify(G.rd) + ' ' + JSON.stringify(G.out));
const dbs = await page.evaluate(async () => (await indexedDB.databases()).map((d) => d.name + ':' + d.version));
console.log('базы IndexedDB:', dbs.join(', '));
console.log(ok ? 'CHROME OK' : 'CHROME FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
