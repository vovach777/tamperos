// Memory of the MACH worker in Bun (Safari's engine): N loads, each a new worker while the old one is stopped.
//   BUN_JSC_maxNumWasmFastMemories=3 bun mem.cjs <worker.js> <base dir> [loads]
'use strict';
const fs = require('fs'), path = require('path');
const { Worker, isMainThread, parentPort, workerData } = require('worker_threads');
const BASE = 'https://vos.test/';
if (!isMainThread) {
  const vm = require('vm'), dir = workerData.dir;
  const local = (u) => path.join(dir, String(u).replace(BASE, ''));
  globalThis.self = globalThis;
  globalThis.postMessage = (m) => parentPort.postMessage(m);
  globalThis.importScripts = (...urls) => { for (const u of urls) vm.runInThisContext(fs.readFileSync(local(u), 'utf8'), { filename: local(u) }); };
  globalThis.fetch = async (u) => new Response(fs.readFileSync(local(u)));
  vm.runInThisContext(fs.readFileSync(workerData.worker, 'utf8'), { filename: path.basename(workerData.worker) });
  parentPort.on('message', (data) => globalThis.onmessage({ data }));
} else {
  const [worker, dir, loadsS] = process.argv.slice(2); const loads = +(loadsS || 4);
  const runner = fs.readFileSync('/home/claude/tamperos/runner_tamperos.py', 'utf8');
  const DOCS = '/home/claude/tamperos/test/docs', docs = fs.readdirSync(DOCS).filter((f) => f.endsWith('.md')).sort().map((f) => fs.readFileSync(path.join(DOCS, f), 'utf8'));
  const now = () => Math.round(/RssAnon:\s+(\d+)/.exec(fs.readFileSync('/proc/self/status', 'utf8'))[1] / 1024);
  let peak = 0; setInterval(() => { peak = Math.max(peak, now()); }, 3).unref();
  (async () => {
    const peaks = [];
    for (let n = 1; n <= loads; n++) {
      peak = 0;
      const w = new Worker(__filename, { workerData: { dir: path.resolve(dir), worker: path.resolve(worker) } });
      let seq = 0; const wait = new Map(); let up; const ready = new Promise((r) => { up = r; }); const timers = new Map();
      w.on('message', (m) => {
        if (m.k === 'ready' || m.k === 'bootfail') return up(m);
        if (m.k === 'out') return;
        if (m.k === 'slot') { timers.set(m.seq, setTimeout(() => w.postMessage({ k: 'intr', slot: m.seq }), m.t * 1000)); return; }
        if (m.k === 'slotend') { clearTimeout(timers.get(m.seq)); return; }
        const f = wait.get(m.id); if (f) { wait.delete(m.id); f(m); }
      });
      const call = (m) => new Promise((r) => { const id = ++seq; wait.set(id, r); w.postMessage(Object.assign({ id }, m)); });
      const t0 = Date.now();
      w.postMessage({ k: 'init', base: BASE, runner });
      const r0 = await ready; if (r0.k !== 'ready') { console.log('bootfail', r0.error); process.exit(1); }
      const a = await call({ k: 'cmd', line: 'echo hi && tcc -v 2>&1 | head -1; python3 -c "print(sum(range(10**6)))"' });
      const c = await call({ k: 'cell', code: 'import sqlite3, json\nx = [i*i for i in range(200000)]\nlen(x)' });
      let good = 0; for (const d of docs) { const r = await call({ k: 'tvp', doc: d }); if (r.k === 'done' && r.summary) good++; }
      const ms = Date.now() - t0;
      const p = Math.max(peak, now());
      w.terminate(); await new Promise((r) => setTimeout(r, 50));
      console.log(`load ${n}: ${a.out.trim().split('\n').join(' | ')} | cell ${c.value} | docs ${good}/${docs.length} | ${ms} ms | peak ${p} MB, after stop ${now()} MB`);
      peaks.push(p);
    }
    console.log('peaks', peaks.join(' '), 'MB');
    process.exit(0);
  })();
}
