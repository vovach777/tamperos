// Машина vos.js (vosworker.js) в node: настоящий воркер в worker_threads, файлы vos.js с диска вместо jsDelivr.
//   VOS_DIR=<клон vovach777/vos.js на c83b14c> node test/vos_node.cjs
//   VOS_WORKER=<другой воркер, например machworker.js> VOS_DIR=<его папка base> — примерка чужого воркера
//   mach 0.4.6: VOS_DIR=<папка с mach/ и python3/> VOS_WORKER=$VOS_DIR/mach/machworker.js VOS_SUB=mach/ VOS_PY=python3/3.12.8-3/python3.vwpk [VOS_STORE=имя]
'use strict';
const path = require('path'), fs = require('fs');
const { Worker, isMainThread, parentPort, workerData } = require('worker_threads');
const BASE = 'https://vos.test/';
if (!isMainThread) {
  const vm = require('vm'), dir = workerData.dir;
  const local = (u) => path.join(dir, String(u).replace(BASE, '').replace(/^https?:\/\/[^@]*@[0-9a-f]+\//, ''));
  globalThis.self = globalThis;
  try { require('fake-indexeddb/auto'); } catch (e) { /* без хранилища: init{store} тогда не передавать */ }
  // пока есть файл VOS_STORE_FAIL, запись в хранилище падает, как при переполненной квоте сайта
  if (process.env.VOS_STORE_FAIL && globalThis.IDBObjectStore) {
    const put = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = function () {
      if (fs.existsSync(process.env.VOS_STORE_FAIL)) throw new DOMException('квота сайта исчерпана (тест)', 'QuotaExceededError');
      return put.apply(this, arguments);
    };
  }
  globalThis.postMessage = (m) => parentPort.postMessage(m);
  globalThis.importScripts = (...urls) => { for (const u of urls) vm.runInThisContext(fs.readFileSync(local(u), 'utf8'), { filename: local(u) }); };
  globalThis.fetch = async (u) => { if (workerData.failNet) throw new TypeError('Failed to fetch'); return new Response(fs.readFileSync(local(u))); };   // failNet: сеть или CSP не пускают
  const wf = workerData.worker || path.join(__dirname, '..', 'vosworker.js');
  vm.runInThisContext(fs.readFileSync(wf, 'utf8'), { filename: path.basename(wf) });
  parentPort.on('message', (data) => globalThis.onmessage({ data }));
} else {
  const dir = process.env.VOS_DIR || '/home/claude/vos.js';
  const w = new Worker(__filename, { workerData: { dir, worker: process.env.VOS_WORKER || '' } });
  let seq = 0; const wait = new Map(); let ready;
  const readyP = new Promise((r) => { ready = r; });
  // срок слота считает «страница», как в tamperos.user.js: slot → через t с intr{slot}; slotend — отбой
  const slotTimers = new Map(); let lateIntr = 0;
  w.on('message', (m) => {
    if (m.k === 'ready' || m.k === 'bootfail') return ready(m);
    if (m.k === 'slot') { slotTimers.set(m.seq, setTimeout(() => w.postMessage({ k: 'intr', slot: m.seq }), m.t * 1000)); return; }
    if (m.k === 'slotend') { clearTimeout(slotTimers.get(m.seq)); slotTimers.delete(m.seq); return; }
    if (m.k === 'out') return; // вывод по ходу у machworker.js, не ответ
    const f = wait.get(m.id); if (f) { wait.delete(m.id); f(m); }
  });
  const call = (m) => new Promise((r) => { const id = ++seq; wait.set(id, r); w.postMessage(Object.assign({ id }, m)); });
  (async () => {
    w.postMessage({ k: 'init', base: BASE + (process.env.VOS_SUB || ''), runner: fs.readFileSync(path.join(__dirname, '..', 'runner_tamperos.py'), 'utf8'),
      ...(process.env.VOS_PY ? { python3: BASE + process.env.VOS_PY } : {}), ...(process.env.VOS_STORE ? { store: process.env.VOS_STORE } : {}) });
    const r0 = await readyP; let ok = r0.k === 'ready';
    console.log((ok ? 'OK   ' : 'FAIL ') + 'машина vos.js поднялась: ' + JSON.stringify(r0));
    const t = (name, cond) => { console.log((cond ? 'OK   ' : 'FAIL ') + name); ok = ok && cond; };
    const a = await call({ k: 'cmd', line: 'echo hi; echo oops >&2; exit 3' });
    t(`echo: out ${JSON.stringify(a.out)}, err ${JSON.stringify(a.err)}, код ${a.code}, ${a.ms} мс`, a.out === 'hi\n' && a.err === 'oops\n' && a.code === 3);
    const b = await call({ k: 'cmd', line: '(echo b; echo a) | sort | tr a-z A-Z' });
    t('канал и sort: ' + JSON.stringify(b.out), b.out === 'A\nB\n' && b.code === 0);
    await call({ k: 'write', path: 'x.c', data: new TextEncoder().encode('#include <stdio.h>\nint main(){int s=0;for(int i=1;i<=10;i++)s+=i;printf("%d\\n",s);return 0;}\n').buffer });
    const c = await call({ k: 'cmd', line: 'tcc x.c -o x && ./x' });
    t(`tcc собрал и запустил: ${JSON.stringify(c.out)}, err ${JSON.stringify(c.err.slice(0, 200))}, ${c.ms} мс`, c.out === '55\n' && c.code === 0);
    const d = await call({ k: 'cmd', line: 'ls; cat /nope' });
    t('файлы живут между командами, ошибка в stderr: ' + JSON.stringify(d.out) + ' / ' + JSON.stringify(d.err), /x\.c/.test(d.out) && /\bx\b/.test(d.out) && /nope/.test(d.err) && d.code !== 0);
    const e = await call({ k: 'read', path: 'x.c' }), f = await call({ k: 'ls' });
    t('read/ls: ' + (e.text || '').length + ' байт, ' + JSON.stringify(f.files), /main/.test(e.text || '') && (f.files || []).includes('x'));
    const g = await call({ k: 'cmd', line: 'cat' });
    t('stdin пустой, cat не висит: код ' + g.code, g.code === 0 && g.out === '');
    const h = await call({ k: 'read', path: '../etc/passwd' });
    t('путь с .. не пускает: ' + h.error, h.k === 'fail');
    // ячейки Python: ядро живёт, переменные между ячейками, потоки отдельно, sh() видит те же файлы, 0x03 прерывает
    let t0 = Date.now();
    const p1 = await call({ k: 'cell', code: 'x = 41' });
    t(`python3 поднялся и выполнил ячейку: ${p1.done}, ${Date.now() - t0} мс`, p1.done === 'ok');
    const p2 = await call({ k: 'cell', code: 'x += 1\nx' });
    t('переменные живут: ' + p2.value + `, ${p2.ms} мс`, p2.done === 'ok' && p2.value === '42');
    const p3 = await call({ k: 'cell', code: 'import sys\nprint("в out"); print("в err", file=sys.stderr)' });
    t('stdout и stderr отдельно: ' + JSON.stringify([p3.out, p3.err]), p3.out === 'в out\n' && p3.err === 'в err\n');
    const p4 = await call({ k: 'cell', code: '1/0' });
    t('ошибка: ' + p4.done + ', ' + JSON.stringify(p4.err.split('\n').slice(-2)), p4.done === 'error' && /ZeroDivisionError/.test(p4.err));
    const p5 = await call({ k: 'cell', code: 'rc = sh("./x; ls x.c")\nrc' });
    t('sh() из ячейки видит файлы команд и tcc-программу: ' + JSON.stringify(p5.out) + ' rc=' + p5.value, p5.out === '55\nx.c\n' && p5.value === '0');
    const pend = call({ k: 'cell', code: 'while True: pass' });
    setTimeout(() => w.postMessage({ k: 'intr', id: 9999 }), 500);
    const p6 = await pend;
    t('0x03 прервал бесконечный цикл: ' + p6.done, p6.done === 'interrupted');
    const p7 = await call({ k: 'cell', code: 'x' });
    t('после прерывания ядро живо: x = ' + p7.value, p7.value === '42');
    // перезапись файла и новое ядро после выхода старого
    await call({ k: 'write', path: 'w.txt', data: new TextEncoder().encode('один').buffer });
    const w2 = await call({ k: 'write', path: 'w.txt', data: new TextEncoder().encode('два').buffer });
    const w3 = await call({ k: 'read', path: 'w.txt' });
    t('write поверх существующего файла: ' + (w2.k === 'done' ? w3.text : w2.error), w2.k === 'done' && w3.text === 'два');
    const q1 = await call({ k: 'cell', code: 'import os; os._exit(3)' });
    const q2 = await call({ k: 'cell', code: '2' });
    t(`ядро вышло (${q1.done}: ${(q1.err || '').trim()}), следующая ячейка поднимает новое: ${q2.k === 'done' ? q2.value : q2.error}`, q1.done === 'error' && q2.k === 'done' && q2.value === '2');
    // документы ТВП в python3 машины против обычного CPython (ожидания из сверки с другой стороной)
    const DOCS = path.join(__dirname, 'docs'), EXP = process.env.TVP_EXPECTED || '/mnt/project-files/tvp/vos-docs-check/expected';
    if (fs.existsSync(EXP)) {
      let good = 0; const names = fs.readdirSync(DOCS).filter((f) => f.endsWith('.md')).sort();
      for (const f of names) {
        const r = await call({ k: 'tvp', doc: fs.readFileSync(path.join(DOCS, f), 'utf8') });
        const want = fs.readFileSync(path.join(EXP, f.replace(/md$/, 'txt')), 'utf8').replace(/\n$/, '');
        const same = r.k === 'done' && r.summary === want;
        if (same) good++; else console.log(`FAIL ${f}\n--- ждали\n${want}\n--- вышло\n${r.summary || r.error}`);
      }
      t(`ТВП в vos.js: ${good}/${names.length} документов как у обычного Python (таймер слота — события slot/slotend)`, good === names.length);
    }
    const s1 = await call({ k: 'tvp', doc: '!init: TIMEOUT=0.5\n!table: hang\n| 1 | `!?(lambda: all(1 for _ in iter(int, 1)))()` |\n| 2 | `!?1 + 1 == 2` |\n' });
    t('зависший слот (бесконечный цикл): ' + (s1.summary || s1.error).split('\n').slice(0, 3).join(' | '), s1.k === 'done' && /timeout >0\.5s/.test(s1.summary) && /total: 0\/1/.test(s1.summary));
    const s2 = await call({ k: 'tvp', doc: '!def async seven()\n    return 7\n!def async nap()\n    return await seven()\n!def async yes()\n    return await nap() == 7\n!table: a\n| 1 | `!?await nap() == 7` |\n| 2 | `!?yes()` |\n' });
    t('async !def и await: ' + (s2.summary || s2.error).split('\n')[0], s2.k === 'done' && /2\/2/.test(s2.summary));
    const s2b = await call({ k: 'tvp', doc: '!def async nap()\n    import asyncio\n    await asyncio.sleep(0.05)\n!table: a\n| 1 | `!?await nap() is None` |\n' });
    t('настоящий await (asyncio.sleep, tos4: документ под asyncio.run): ' + (s2b.summary || s2b.error).split('\n')[0], s2b.k === 'done' && /total: 1\/1/.test(s2b.summary));
    const s2c = await call({ k: 'tvp', doc: '!def nap()\n    import asyncio\n    await asyncio.sleep(0.01)\n!table: a\n| 1 | `!?nap() is None` |\n' });
    t('await в !def без async: сбой документа с подсказкой, а не исключение: ' + (s2c.summary || s2c.error).split('\n')[0], s2c.k === 'done' && /SyntaxError: 'await' outside async function в !def nap\(\)/.test(s2c.summary) && /для await пиши !def async/.test(s2c.summary));
    const s3 = await call({ k: 'tvp', doc: '!init: fresh=False\n!table: j\n| 1 | `!?journal.setdefault("n", 0) >= 0` |\n' });
    const s4 = await call({ k: 'cell', code: '_tvp_persist' });
    t('после таймаута ядро живо, журнал между прогонами: ' + s4.value, s3.k === 'done' && s4.k === 'done' && /'n': 0/.test(s4.value || ''));
    const s5 = await call({ k: 'tvp', doc: '!def bad()\n    return (\n!table: x\n| 1 | `!?bad()` |\n' });
    t('сбой документа — результат: ' + (s5.summary || s5.error).split('\n')[0], s5.k === 'done' && /💥 документ не выполнен: SyntaxError/.test(s5.summary));
    const late = await call({ k: 'intr', slot: 99999 }), c9 = await call({ k: 'cell', code: '9' });
    t('опоздавшее прерывание не бьёт по следующей ячейке: ' + JSON.stringify([late.hit, c9.done, c9.value]), late.hit === false && c9.value === '9');
    console.log(ok ? 'VOS OK' : 'VOS FAIL');
    process.exit(ok ? 0 : 1);
  })();
}
