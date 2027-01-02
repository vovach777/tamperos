// tamperos.user.js (tos3 on mach 0.4.6) in real Chrome: CSP without unsafe-eval, files through F5 and a killed worker,
// two tabs of one site with a real conflict and with a merge, the 13 ТВП documents.   node us.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8790, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'inherit' });
await new Promise((r) => setTimeout(r, 400));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', userDataDir: '/home/claude/try049/profile', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (name, c, extra) => { console.log((c ? 'OK   ' : 'FAIL ') + name + (extra ? ': ' + extra : '')); ok = ok && c; };
const open = async (url) => {
  const p = await br.newPage();
  p.on('console', (m) => { const s = m.text(); if (/vos\.js|Refused|Content Security/.test(s)) console.log('   [' + url.slice(-6) + '] ' + s.slice(0, 220)); });
  p.on('pageerror', (e) => console.log('   [pageerror] ' + e.message));
  await p.goto(O + url); await p.waitForFunction(() => window.__tamperos_k, { timeout: 30000 }); return p;
};
const win = (p) => p.evaluate(() => {             // what the window shows: title line, machine tab label, the warning block
  const T = window.__tamperos; if (!T.getWin()) T.toggleWin(); T.wstate().tab = 'machine'; T.renderWin();
  const sh = T.getWin().shadowRoot;
  return { title: sh.querySelector('.t').textContent, tab: sh.querySelector('.tabs button[data-t="machine"]').textContent,
    warn: (sh.querySelector('.vfs') || {}).textContent || '', top: (sh.querySelector('.ms0') || {}).textContent || '' };
});
const A = await open('/csp/chat-a');
const a1 = await A.evaluate(async () => { const M = window.__tamperos_k.MACH;
  const r = await M.cmd('echo из вкладки A > /home/a.txt; python3 -c "import sqlite3; print(sqlite3.sqlite_version)"'); return { r, st: M.status() }; });
t('машина поднялась на странице с CSP без unsafe-eval, команда и python3', a1.r.ok && /3\.\d+\.\d+/.test(a1.r.out) && a1.r.saved === true, JSON.stringify({ out: a1.r.out, err: a1.r.err, saved: a1.r.saved, store: a1.st.vosFiles.store }));
// 13 documents
const D = await A.evaluate(async () => {
  const M = window.__tamperos_k.MACH, names = ['p10_pipe_escaped','p11_def_blank','p12_cyrillic_table','p13_def_quotes','p1_init_prep','p2_float_timeout','p3_init_order','p4_pipe','p5_raises_any','p6_init_var','p7_timeout_float_fires','p8_init_prep_dunder','p9_init_override_journal','r8_mandatory'];
  let good = 0; const bad = [];
  for (const n of names) {
    const doc = await (await fetch('/docs/' + n + '.md')).text(), want = (await (await fetch('/expected/' + n + '.txt')).text()).replace(/\n$/, '');
    const r = await M.vos.runDoc(doc);
    if (r.ok && r.result.summary === want) good++; else bad.push(n + ': ' + (r.ok ? r.result.summary.split('\n')[0] : r.error));
  }
  return { good, n: names.length, bad };
});
t('документы ТВП в Chrome через MACH.vos.runDoc', D.good === D.n, D.good + '/' + D.n + (D.bad.length ? ' ' + JSON.stringify(D.bad) : ''));
// killed worker (cell stuck inside C) and F5
const K = await A.evaluate(async () => { const M = window.__tamperos_k.MACH;
  await M.cmd('echo перед убитым воркером > /home/k.txt');
  const s = await M.vos.cell('sum(range(10**13))', { timeout: 1 });
  const l = await M.cmd('cat /home/a.txt /home/k.txt'); return { s, l }; });
t('убитый воркер (ячейка висит внутри C): файлы на месте в новой машине', K.s.killed && K.l.ok && /из вкладки A/.test(K.l.out) && /перед убитым/.test(K.l.out), JSON.stringify({ err: K.s.error, out: K.l.out }));
await A.reload(); await A.waitForFunction(() => window.__tamperos_k);
const F = await A.evaluate(async () => { const r = await window.__tamperos_k.MACH.cmd('cat /home/a.txt /home/k.txt; ls /home'); return r; });
t('после F5 файлы на месте (настоящая IndexedDB сайта)', F.ok && /из вкладки A/.test(F.out) && /перед убитым/.test(F.out), JSON.stringify(F.out));
// two tabs: a real conflict
const B = await open('/csp/chat-b');
await B.evaluate(() => window.__tamperos_k.MACH.cmd('true'));
const bRun = B.evaluate(() => window.__tamperos_k.MACH.vos.cell("open('/home/c.txt','w').write('из вкладки B\\n')\nimport time\ntime.sleep(4)\n'B готова'"));
await new Promise((r) => setTimeout(r, 1500));
const aW = await A.evaluate(() => window.__tamperos_k.MACH.cmd('echo из вкладки A > /home/c.txt'));
const bR = await bRun;
t('конфликт: вкладка B узнала, что c.txt правила и вкладка A', bR.ok && (bR.conflictFiles || []).includes('c.txt') && (bR.conflictFiles || []).includes('c.txt.conflict'),
  JSON.stringify({ aSaved: aW.saved, conflictFiles: bR.conflictFiles, copies: bR.conflictCopies, merged: bR.merged }));
const bC = await B.evaluate(() => window.__tamperos_k.MACH.cmd('cat /home/c.txt; echo ---; cat /home/c.txt.conflict'));
t('у B осталась своя версия, версия A рядом в c.txt.conflict', /^из вкладки B\n---\nиз вкладки A\n$/.test(bC.out), JSON.stringify(bC.out));
const wB = await win(B);
t('окно вкладки B говорит о конфликте', /⚠/.test(wB.title) && wB.tab === 'машина ⚠' && /c\.txt\.conflict/.test(wB.warn), JSON.stringify(wB));
const aC = await A.evaluate(() => window.__tamperos_k.MACH.cmd('cat /home/c.txt; ls /home'));
console.log('     вкладка A после этого: ' + JSON.stringify(aC.out) + ' conflicts ' + JSON.stringify(aC.conflictFiles || []) + ' merged ' + aC.merged);
// mach 0.4.9: A, whose c.txt was replaced by B's version, is told too (name only in conflictFiles); the window must not say A kept its own
const wA0 = await win(A);
t('вкладка A узнала о конфликте: в c.txt версия B, своя в c.txt.conflict', /^из вкладки B\n/.test(aC.out) && (aC.conflictFiles || []).includes('c.txt.conflict') &&
  /⚠/.test(wA0.title) && /«c\.txt» теперь версия другой вкладки, версия этой вкладки — «c\.txt\.conflict»/.test(wA0.warn) && !/Здесь осталась версия этой вкладки/.test(wA0.warn), JSON.stringify(wA0));
// two tabs: a merge without a conflict
const bRun2 = B.evaluate(() => window.__tamperos_k.MACH.vos.cell("open('/home/d.txt','w').write('d из B\\n')\nimport time\ntime.sleep(3)"));
await new Promise((r) => setTimeout(r, 1200));
await A.evaluate(() => window.__tamperos_k.MACH.cmd('echo e из A > /home/e.txt'));
const bR2 = await bRun2;
const bL = await B.evaluate(() => window.__tamperos_k.MACH.cmd('cat /home/d.txt /home/e.txt'));
const aL = await A.evaluate(() => window.__tamperos_k.MACH.cmd('cat /home/d.txt /home/e.txt'));
t('слияние без конфликта: оба файла в обеих вкладках, конфликтов нет', bR2.ok && !(bR2.conflictFiles || []).length && bL.out === 'd из B\ne из A\n' && aL.out === 'd из B\ne из A\n',
  JSON.stringify({ merged: bR2.merged, b: bL.out, a: aL.out, aMerged: aL.merged }));
const wA = await win(A);
console.log('     окно вкладки A: ' + JSON.stringify(wA));
// unsaved write: make the store fail (the quota of the site is not ours to set, so break the database instead)
const U = await B.evaluate(async () => {
  const M = window.__tamperos_k.MACH;
  const dbs = (await indexedDB.databases()).map((d) => d.name + ':' + d.version);
  // the site's data is wiped under the running machine (what "clear site data" does): its next save must fail loudly
  const del = await new Promise((r) => { const q = indexedDB.deleteDatabase('vosjs'); q.onsuccess = () => r('deleted'); q.onblocked = () => r('blocked'); q.onerror = () => r('error'); setTimeout(() => r('timeout'), 5000); });
  const w = await M.cmd('echo после удаления базы > /home/u.txt');
  return { dbs, del, w: { ok: w.ok, saved: w.saved, storeError: w.storeError } };
});
console.log('     базы IndexedDB сайта: ' + U.dbs.join(', ') + '; удаление базы vosjs: ' + U.del + '; запись после него: ' + JSON.stringify(U.w));
const wU = await win(B);
console.log('     окно вкладки B: ' + JSON.stringify({ title: wU.title, tab: wU.tab, warn: wU.warn }));
console.log(ok ? 'US OK' : 'US FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
