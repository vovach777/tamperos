// Машина vos.js (vosworker.js) в node: настоящий воркер в worker_threads, файлы vos.js с диска вместо jsDelivr.
//   VOS_DIR=<клон vovach777/vos.js на b67b2c5> node test/vos_node.cjs
'use strict';
const path = require('path'), fs = require('fs');
const { Worker, isMainThread, parentPort, workerData } = require('worker_threads');
const BASE = 'https://vos.test/';
if (!isMainThread) {
  const vm = require('vm'), dir = workerData.dir;
  const local = (u) => path.join(dir, String(u).replace(BASE, '').replace(/^https?:\/\/[^@]*@[0-9a-f]+\//, ''));
  globalThis.self = globalThis;
  globalThis.postMessage = (m) => parentPort.postMessage(m);
  globalThis.importScripts = (...urls) => { for (const u of urls) vm.runInThisContext(fs.readFileSync(local(u), 'utf8'), { filename: local(u) }); };
  globalThis.fetch = async (u) => new Response(fs.readFileSync(local(u)));
  vm.runInThisContext(fs.readFileSync(path.join(__dirname, '..', 'vosworker.js'), 'utf8'), { filename: 'vosworker.js' });
  parentPort.on('message', (data) => globalThis.onmessage({ data }));
} else {
  const dir = process.env.VOS_DIR || '/home/claude/vos.js';
  const w = new Worker(__filename, { workerData: { dir } });
  let seq = 0; const wait = new Map(); let ready;
  const readyP = new Promise((r) => { ready = r; });
  w.on('message', (m) => { if (m.k === 'ready' || m.k === 'bootfail') return ready(m); const f = wait.get(m.id); if (f) { wait.delete(m.id); f(m); } });
  const call = (m) => new Promise((r) => { const id = ++seq; wait.set(id, r); w.postMessage(Object.assign({ id }, m)); });
  (async () => {
    w.postMessage({ k: 'init', base: BASE });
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
    console.log(ok ? 'VOS OK' : 'VOS FAIL');
    process.exit(ok ? 0 : 1);
  })();
}
