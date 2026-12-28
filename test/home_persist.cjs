// /home переживает перезагрузку машины, и вторая вкладка-машина не стирает чужие файлы.
// Несколько «вкладок» = несколько экземпляров настоящего worker.js с Pyodide в ОДНОМ процессе,
// поэтому у них общий fake-indexeddb, как у вкладок одного браузера.
// Запуск: NODE_PATH=<каталог с node_modules> node test/home_persist.cjs
const fs = require('fs'), path = require('path');
require('fake-indexeddb/auto');
const machineDir = path.join(__dirname, '..');
const pyoDir = path.dirname(require.resolve('pyodide/pyodide.js'));
const { loadPyodide } = require('pyodide');
globalThis.self = globalThis;
globalThis.tos_slot_begin = () => {};      // таймер слота в этом тесте не нужен (Python зовёт js.* = globalThis)
globalThis.tos_slot_end = () => false;
const src = fs.readFileSync(path.join(machineDir, 'worker.js'), 'utf8')
  .replace(/self\.tos_slot_(begin|end) =/g, 'tab.tos_slot_$1 =');
const localFetch = async (u, o) => {
  const buf = fs.readFileSync(path.join(machineDir, u));
  return { text: async () => buf.toString('utf8'), arrayBuffer: async () => buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength) };
};
function tab(name) {
  const t = { name, seq: 0, waiting: new Map() };
  let readyRes; t.ready = new Promise((r) => (readyRes = r));
  const post = (m) => {
    if (m.k === 'ready' || m.k === 'bootfail') return readyRes(m);
    const cb = t.waiting.get(m.id); if (cb) { t.waiting.delete(m.id); cb(m); }
  };
  const imp = () => { t.loadPyodide = (o) => loadPyodide({ ...o, indexURL: pyoDir + '/' }); };
  const scope = { onmessage: null };
  new Function('self', 'postMessage', 'importScripts', 'fetch', 'tab', 'loadPyodide',
    src.replace(/\bloadPyodide\(/, 'tab.loadPyodide('))(scope, post, imp, localFetch, t, undefined);
  t.call = (msg) => new Promise((res) => { const id = ++t.seq; t.waiting.set(id, res); scope.onmessage({ data: { ...msg, id } }); });
  scope.onmessage({ data: { k: 'init' } });
  return t;
}
const zipNames = (buf) => {               // имена файлов из центрального каталога zip
  const b = Buffer.from(buf), out = [];
  for (let i = 0; i + 46 <= b.length; i++) if (b.readUInt32LE(i) === 0x02014b50) { const n = b.readUInt16LE(i + 28); out.push(b.toString('utf8', i + 46, i + 46 + n)); i += 45 + n; }
  return out;
};
(async () => {
  let ok = true;
  const check = (c, s) => { console.log((c ? 'OK   ' : 'FAIL ') + s); ok = ok && c; };
  // 1. запись из шага → «F5» → файл на месте → выгрузка zip его содержит
  const a = tab('A'); await a.ready;
  const w = await a.call({ k: 'py', code: 'open("/home/probe.txt","w").write("x"*45)' });
  check(w.k === 'done', 'A: записал /home/probe.txt (45 байт) ' + (w.error || ''));
  const a2 = tab('A после F5'); await a2.ready;
  const l2 = await a2.call({ k: 'ls' });
  check(l2.files.some(([p, n]) => p === 'probe.txt' && n === 45), 'после F5: /home/probe.txt на месте ' + JSON.stringify(l2.files));
  const z2 = await a2.call({ k: 'zip' });
  check(zipNames(z2.data).includes('probe.txt'), `выгрузка zip: ${z2.data.byteLength} байт, файлы ${JSON.stringify(zipNames(z2.data))}`);
  // 2. две машины: B пишет файл, C (поднялась раньше записи) делает любую операцию — файл B не пропадает
  const b = tab('B'); const c = tab('C'); await b.ready; await c.ready;
  await b.call({ k: 'put', files: [{ path: 'from_b.txt', data: new TextEncoder().encode('b').buffer }] });
  const lc = await c.call({ k: 'ls' });
  check(lc.files.some(([p]) => p === 'from_b.txt'), 'C видит файл, записанный B: ' + JSON.stringify(lc.files));
  await c.call({ k: 'tvp', doc: '!table: t\n| 1 | `!?1 == 1` |\n' });
  const zc = await c.call({ k: 'zip' });
  check(zipNames(zc.data).includes('from_b.txt'), 'выгрузка из C содержит файл B: ' + JSON.stringify(zipNames(zc.data)));
  const d = tab('D'); await d.ready;
  const ld = await d.call({ k: 'ls' });
  check(ld.files.some(([p]) => p === 'from_b.txt') && ld.files.some(([p]) => p === 'probe.txt'), 'после операции C в IndexedDB остались файлы A и B: ' + JSON.stringify(ld.files));
  console.log(ok ? 'ALL OK' : 'SOME FAIL');
  process.exit(ok ? 0 : 1);
})();
