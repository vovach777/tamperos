// Тест машины без браузера: Раунд 8 и зонды p1–p9 через настоящий worker.js, плюс /home (IDBFS), zip,
// таймаут через terminate() и через interrupt buffer.
const { Worker } = require('worker_threads');
const fs = require('fs'), path = require('path');
const here = __dirname, machineDir = path.join(here, '..'), docsDir = path.join(here, 'docs');
function spawn(interrupt) {
  const w = new Worker(path.join(here, 'node_worker_shim.cjs'), { workerData: { machineDir } });
  const ib = interrupt ? new Int32Array(new SharedArrayBuffer(4)) : null;
  let seq = 0, waiting = new Map(), readyRes, slotTimer = null;
  const ready = new Promise((r) => (readyRes = r));
  const st = { w, ready, killed: false, lastSlot: null };
  w.on('message', (m) => {
    if (m.k === 'ready' || m.k === 'bootfail') return readyRes(m);
    if (m.k === 'slot') {
      st.lastSlot = m;
      slotTimer = setTimeout(() => {
        if (ib) { Atomics.store(ib, 0, 2); slotTimer = setTimeout(() => kill(), 1000); }
        else kill();
      }, m.t * 1000);
      return;
    }
    if (m.k === 'slotend') { clearTimeout(slotTimer); return; }
    const cb = waiting.get(m.id); if (cb) { waiting.delete(m.id); cb(m); }
  });
  function kill() {
    st.killed = true; w.terminate();
    for (const [id, cb] of waiting) cb({ k: 'killed', id, slot: st.lastSlot });
    waiting.clear();
  }
  st.call = (msg) => new Promise((res) => { const id = ++seq; waiting.set(id, res); w.postMessage({ ...msg, id }); });
  w.postMessage({ k: 'init', ib: ib ? ib.buffer : undefined });
  return st;
}
(async () => {
  let ok = true;
  const check = (c, s) => { console.log((c ? 'OK   ' : 'FAIL ') + s); ok = ok && c; };
  const m = spawn(false);
  const r = await m.ready; console.log('boot:', JSON.stringify(r));
  const r8 = await m.call({ k: 'tvp', doc: fs.readFileSync(path.join(docsDir, 'r8_mandatory.md'), 'utf8') });
  console.log(r8.summary);
  check(/total: 14\/14/.test(r8.summary), 'Раунд 8 = 14/14 под Pyodide');
  for (const f of fs.readdirSync(docsDir).filter((f) => /^p\d/.test(f) && f !== 'p7_timeout_float_fires.md' && f !== 'p2_float_timeout.md').sort()) {
    const x = await m.call({ k: 'tvp', doc: fs.readFileSync(path.join(docsDir, f), 'utf8') });
    console.log('== ' + f + '\n' + (x.summary || x.error));
  }
  // сбой !def (как на oxalpha: await вне async) — это результат прогона, а не падение машины
  const de = await m.call({ k: 'tvp', doc: '!def get(url)\n    r = await js.fetch(url)\n    return r\n!table: t\n| 1 | `!?1 == 1` |\n' });
  check(de.k === 'done' && /💥 документ не выполнен: SyntaxError: 'await' outside async function в !def get\(url\), строка 1 тела: r = await js.fetch\(url\)/.test(de.summary) && /total: 0\/0/.test(de.summary), 'сбой !def → сводка для модели: ' + JSON.stringify(de.summary || de.error || de));
  // await в слотах и async !def (решение Владимира в 0.4.1): ждём промис браузера и корутину
  const aw = await m.call({ k: 'tvp', doc: '!def async twice(x)\n    import asyncio\n    await asyncio.sleep(0.01)\n    return 2 * x\n!table: a\n| 1 | `!await twice(21)` |\n| 2 | `!?prep__a__1 == 42` |\n| 3 | `!(await js.Promise.resolve(7))` |\n' });
  check(aw.k === 'done' && /total: 3\/3/.test(aw.summary), 'await в слотах и !def async: ' + JSON.stringify(aw.summary || aw.error || aw));
  // 0.4.3: !def видят js, raises, друг друга и !init; корутина без await ждётся сама
  const sh = await m.call({ k: 'tvp', doc: '!init: K=5\n!def plat()\n    return js.navigator is not None or True\n!def plusk(x)\n    return x + K\n!def twice(x)\n    return 2 * plusk(x)\n!def async later(x)\n    return x * 3\n!table: s\n| 1 | `!?plat()` |\n| 2 | `!?twice(1) == 12` |\n| 3 | `!?raises(lambda: plusk(None))` |\n| 4 | `!later(7)` |\n| 5 | `!?prep__s__1 == 21` |\n| 6 | `!js.Promise.resolve(9)` |\n| 7 | `!?prep__s__2 == 9` |\n' });
  check(sh.k === 'done' && /total: 7\/7/.test(sh.summary), '!def видят js, init, друг друга; корутина и промис без await ждутся: ' + JSON.stringify(sh.summary || sh.error || sh));
  await m.call({ k: 'put', files: [{ path: 'proj/a.txt', data: new TextEncoder().encode('hello').buffer }] });
  const ls = await m.call({ k: 'ls' }); check(JSON.stringify(ls.files) === '[["proj/a.txt",5]]', '/home: put + ls ' + JSON.stringify(ls.files));
  const z = await m.call({ k: 'zip' }); check(z.data && z.data.byteLength > 20, 'zip /home: ' + (z.data && z.data.byteLength) + ' байт');
  const pyr = await m.call({ k: 'py', code: 'print(open("proj/a.txt").read()); 6*7' });
  check(pyr.out.trim() === 'hello' && pyr.value === '42', 'консоль (cwd=/home): ' + JSON.stringify(pyr));
  // --- харнесс hx (контракт v3) в браузере: стартовый текст, шаг с переменной, следующий шаг её видит, check.py, DONE
  const hn = await m.call({ k: 'hx', op: 'new', sid: 'demo', goal: 'Посчитай 6*7 и положи в res.txt', contract: 'v3' });
  check(hn.hx && /^\[HARNESS RESUME PACK\] demo/.test(hn.hx.pack) && /ЗАДАЧА 1:/.test(hn.hx.pack), 'hx: стартовый текст (контракт v3 + цель), ' + (hn.hx ? hn.hx.pack.length : 0) + ' симв.' + (hn.error ? ' ' + hn.error : ''));
  const h1 = await m.call({ k: 'hx', op: 'step', sid: 'demo', reply: 'STEP 1\n<<<RUN\nx = 6*7\nprint("x =", x)\n>>>\n' });
  check(h1.hx && h1.hx.kind === 'ran' && /x = 42/.test(h1.hx.observation), 'hx: шаг 1 выполнен: ' + JSON.stringify(h1.hx && h1.hx.observation));
  const h2 = await m.call({ k: 'hx', op: 'step', sid: 'demo', reply: '<<<RUN\nopen("res.txt","w").write(str(x))\nprint("записал", x)\n>>>\n<<<WRITE path=check.py\nassert open("res.txt").read().strip() == "42"\nprint("CHECK: 1/1")\n>>>\nDONE\nЗаписал 42 в res.txt.' });
  check(h2.hx && h2.hx.kind === 'done' && /VERIFIED/.test(h2.hx.observation) && /записал 42/.test(h2.hx.observation), 'hx: шаг 2 видит x из шага 1 (ядро живёт), check.py → VERIFIED: ' + (h2.hx ? h2.hx.kind : h2.error));
  const hl = await m.call({ k: 'ls' });
  check(hl.files.some(([p]) => p === 'hx/harness.db') && hl.files.some(([p]) => /hx\/workspaces\/demo\/res\.txt/.test(p)), 'hx: БД и воркспейс в /home/hx (IndexedDB)');
  await m.w.terminate();
  // Перезапуск: файлы должны пережить новый воркер (IDBFS; здесь fake-indexeddb в том же процессе).
  // fake-indexeddb живёт в памяти каждого потока, поэтому настоящую персистентность проверит только браузер.
  // terminate-таймаут
  const t = spawn(false); await t.ready;
  const p2 = await t.call({ k: 'tvp', doc: fs.readFileSync(path.join(docsDir, 'p2_float_timeout.md'), 'utf8') });
  check(/total: 1\/1/.test(p2.summary), 'p2: дробный TIMEOUT=0.5 не мешает быстрому слоту');
  const t0 = Date.now();
  const p7 = await t.call({ k: 'tvp', doc: fs.readFileSync(path.join(docsDir, 'p7_timeout_float_fires.md'), 'utf8') });
  check(p7.k === 'killed', `p7 terminate: воркер убит через ${Date.now() - t0} мс на слоте ${JSON.stringify(p7.slot)}; слот 3 НЕ выполнен (strict=false не соблюдён)`);
  // interrupt-таймаут
  const i = spawn(true); const ir = await i.ready; console.log('boot(interrupt):', JSON.stringify(ir));
  const t1 = Date.now();
  const p7i = await i.call({ k: 'tvp', doc: fs.readFileSync(path.join(docsDir, 'p7_timeout_float_fires.md'), 'utf8') });
  console.log(p7i.summary || JSON.stringify(p7i));
  check(p7i.summary && /total: 2\/3/.test(p7i.summary), `p7 interrupt: ${Date.now() - t1} мс, прогон дошёл до конца как на CPython`);
  const spin = await i.call({ k: 'tvp', doc: '!init: TIMEOUT=0.3, strict=false\n!table: s\n| 1 | `!while True: pass` |\n| 2 | `!?1 == 1` |\n' });
  console.log(spin.summary || JSON.stringify(spin));
  // Мягкая проверка: изредка (≈1 из 10 прогонов) прерывание не доходит за 1 с и срабатывает запасной terminate().
  if (spin.k === 'killed') console.log('WARN interrupt: прерывание не дошло за 1 с, сработал запасной terminate()');
  else check(spin.summary && /total: 1\/2/.test(spin.summary), 'interrupt: чистый Python-цикл прерван, следующий слот выполнен');
  await i.w.terminate();
  console.log(ok ? 'ALL OK' : 'SOME FAIL');
  process.exit(ok ? 0 : 1);
})();
