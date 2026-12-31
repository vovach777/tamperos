const fs = require('fs'), vm = require('vm');
const g = { console, TextDecoder, TextEncoder, WebAssembly, Uint8Array, atob }; g.globalThis = g; g.self = g; vm.createContext(g);
vm.runInContext(fs.readFileSync('/home/claude/try022/mach/src/wasmmat_wasm.js', 'utf8'), g);
const elf = new Uint8Array(fs.readFileSync('deep.elf'));
(async () => {
  const ma = g.VosWasmMat.fromBytes(new Uint8Array(fs.readFileSync('/tmp/main_wasmmat.wasm')));
  const mb = g.VosWasmMat.fromBytes(new Uint8Array(fs.readFileSync('/home/claude/try022/mach/bin/wasmmat.wasm')));
  for (const o of [{ copyStack: true, yieldLoops: 100000, optimize: true }, { copyStack: true, yieldLoops: 100000, optimize: false }, { copyStack: false, yieldLoops: 0, optimize: true }]) {
    const x = await ma(elf, o), y = await mb(elf, o);
    const xs = x.wasm || x, ys = y.wasm || y;
    let diff = 0; const n = Math.max(xs.length, ys.length); for (let i = 0; i < n; i++) if (xs[i] !== ys[i]) diff++;
    console.log(JSON.stringify(o), 'main', xs.length, '022', ys.length, diff ? 'разное, байт ' + diff : 'одинаково');
  }
})();
function secs(b) { const out = []; let i = 8; const leb = () => { let r = 0, s = 0, x; do { x = b[i++]; r |= (x & 0x7f) << s; s += 7; } while (x & 0x80); return r; };
  while (i < b.length) { const id = b[i++]; const sz = leb(); out.push([id, b.subarray(i, i + sz)]); i += sz; } return out; }
(async () => {
  await new Promise((r) => setTimeout(r, 2000));
  const ma = g.VosWasmMat.fromBytes(new Uint8Array(fs.readFileSync('/tmp/main_wasmmat.wasm')));
  const mb = g.VosWasmMat.fromBytes(new Uint8Array(fs.readFileSync('/home/claude/try022/mach/bin/wasmmat.wasm')));
  for (const o of [{ copyStack: true, yieldLoops: 100000, optimize: true }, { copyStack: true, yieldLoops: 100000, optimize: false }]) {
    const x = await ma(elf, o), y = await mb(elf, o); const X = secs(x.wasm || x), Y = secs(y.wasm || y);
    const rep = X.map(([id, d], k) => { const e = Y[k][1]; const same = d.length === e.length && d.every((v, i) => v === e[i]); return id + (same ? '=' : ':' + d.length + '/' + e.length); });
    console.log(o.optimize ? '-O1' : 'без -O1', rep.join(' '));
    if (!o.optimize) { const mx = Buffer.from(X[X.length - 1][1]).toString('latin1'), my = Buffer.from(Y[Y.length - 1][1]).toString('latin1'); console.log('  метаданные: core_end в 022:', /"core_end": null/.test(my), 'в main:', /core_end/.test(mx)); }
  }
})();
