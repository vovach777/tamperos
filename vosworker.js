// Машина vos.js для ТамперОС (tos3): sh из BusyBox и tcc, собранные в WebAssembly, над одной файловой системой в памяти.
// Запускается из tamperos.user.js как blob-воркер на странице чата. Файлы vos.js берёт с base (по умолчанию jsDelivr,
// закреплённый коммит vovach777/vos.js) — тот же хост, что и Pyodide, его пускают те же сайты.
// Терминала нет: каждая команда — `sh -c <строка>` в новом процессе, stdout и stderr отдельно, stdin пустой.
// Файлы живут, пока жив воркер (между командами остаются; F5 или перезапуск их стирает).
//
// Ячейки Python: долгоживущий python3 (CPython 3.12.8 от clang из vos.js) с ядром CELLS ниже: переменные живут
// между ячейками, stdout и stderr отдельно, sh() видит те же файлы. Ячейку прерывает байт 0x03 по таймауту; если и это
// не помогает (долгая операция внутри C), главный поток останавливает весь воркер.
//
//   main → worker: {k:'init', base}                      поднять машину
//                  {k:'cmd', id, line, cwd?}             выполнить команду
//                  {k:'cell', id, code}                  ячейка Python (ядро поднимается на первой)
//                  {k:'intr'}                            прервать текущую ячейку (0x03)
//                  {k:'write', id, path, data}           положить файл (ArrayBuffer)
//                  {k:'read', id, path}                  прочитать файл
//                  {k:'ls', id, path?}                   список каталога
//   worker → main: {k:'ready', applets} | {k:'bootfail', error}
//                  {k:'done', id, ...} | {k:'fail', id, error}
'use strict';

const HOME = '/root';
let VOS = '', fs = null, busybox = null, tcc = null, python = null, APPLETS = null;

async function bin(name) {
  const r = await fetch(VOS + 'bin/' + name);
  if (!r.ok) throw new Error(name + ': HTTP ' + r.status);
  return r;
}
const binGz = async (name) => new Uint8Array(await new Response((await bin(name)).body.pipeThrough(new DecompressionStream('gzip'))).arrayBuffer());

function untar(tar) {
  const str = (at, n) => { const b = tar.subarray(at, at + n), z = b.indexOf(0); return new TextDecoder().decode(z < 0 ? b : b.subarray(0, z)); };
  for (let at = 0; tar[at]; ) {
    const size = parseInt(str(at + 124, 12), 8), p = '/' + str(at, 100);
    for (let i = p.indexOf('/', 1); i > 0; i = p.indexOf('/', i + 1))
      try { fs.mkdir(p.slice(0, i)); } catch (e) { if (e.code !== 'EEXIST') throw e; }
    fs.writeFile(p, tar.subarray(at + 512, at + 512 + size), 0o644);
    at += 512 + Math.ceil(size / 512) * 512;
  }
}

async function boot(m) {
  VOS = m.base;
  importScripts(VOS + 'src/memfs.js', VOS + 'src/host.js', VOS + 'core/wasmproc.js', VOS + 'core/wasmterm.js',
    VOS + 'core/wasmcore.js', VOS + 'bin/applets.js', VOS + 'src/wasmmat.js');
  APPLETS = new Set(self.VOS_APPLETS);
  const [bb, tar] = await Promise.all([bin('busybox.wasm'), binGz('tcc-lib.tar.gz')]);
  busybox = new Uint8Array(await bb.arrayBuffer());
  fs = new self.VosMemFs.MemFs();
  for (const d of ['/bin', '/dev', '/etc', HOME, '/tmp']) fs.mkdir(d);
  fs.chmod('/tmp', 0o1777);
  for (const d of ['null', 'zero', 'tty', 'urandom']) fs.mkdev('/dev/' + d, d);
  fs.symlink('urandom', '/dev/random');
  fs.writeFile('/bin/busybox', busybox, 0o755, true);
  for (const a of APPLETS) fs.symlink('busybox', '/bin/' + a);
  untar(tar);
  fs.writeFile('/bin/tcc', 'tcc.wasm is fetched on the first run.\n', 0o755);
  fs.writeFile('/bin/python3', 'python.wasm is fetched on the first run.\n', 0o755);
  fs.symlink('python3', '/bin/python');
  fs.writeFile('/etc/passwd', 'root:x:0:0:root:' + HOME + ':/bin/sh\n');
  fs.writeFile('/etc/group', 'root:x:0:\n');
  postMessage({k: 'ready', applets: APPLETS.size});
}

const OPTS = {copyStack: true, yieldLoops: 100000};
const programs = (name) => {
  if (APPLETS.has(name)) return {name: 'busybox', moduleBytes: busybox};
  if (name === 'tcc') return tcc || bin('tcc.wasm').then((r) => r.arrayBuffer()).then((b) => (tcc = {name: 'tcc', moduleBytes: new Uint8Array(b)}));
  if (name === 'python3' || name === 'python') {
    return python || Promise.all([binGz('python.wasm.gz'), binGz('python-lib.tar.gz')])
      .then(([wasm, lib]) => { untar(lib); return (python = {name: 'python3', moduleBytes: wasm}); });
  }
  return null;
};

// ---- ячейки Python ----
// Ядро ячеек — cells.py из работы над CPython для vos.js: на входе JSON-строка {id, code}, на выходе JSON-строки
// {id, stream, text} по ходу ячейки и {id, done, value} в конце. Живёт в своём процессе с терминалом (без эха, не
// построчно), чтобы 0x03 доходил до него как Ctrl-C.
const CELLS = "\"\"\"A long-lived python3 for vos.js without a screen: one JSON line in, JSON lines out.\n\nin:   {\"id\": 1, \"code\": \"x = 5\\\\nx + 1\"}\nout:  {\"id\": 1, \"stream\": \"stdout\" | \"stderr\", \"text\": \"...\"}   while the cell runs\n      {\"id\": 1, \"done\": \"ok\" | \"error\" | \"interrupted\", \"value\": \"6\"}\nStart it with `stty -echo -icanon; python3 -u cells.py`; the byte 0x03 interrupts a cell.\n\"\"\"\nimport ast, builtins, io, json, os, subprocess, sys, traceback\n\nout = os.fdopen(os.dup(1), \"w\", encoding=\"utf-8\")\nspace = {\"__name__\": \"__main__\", \"__builtins__\": builtins}\ncurrent = None\n\n\ndef emit(**m):\n    out.write(json.dumps({\"id\": current, **m}) + \"\\n\")\n    out.flush()\n\n\nclass Stream(io.TextIOBase):\n    def __init__(self, name): self.name = name\n    def writable(self): return True\n    def write(self, s):\n        if s: emit(stream=self.name, text=s)\n        return len(s)\n\n\ndef sh(cmd, input=None):\n    \"\"\"sh and tcc see the same files; their output goes to the streams of the cell.\"\"\"\n    r = subprocess.run(cmd, shell=True, input=input, stdin=None if input else subprocess.DEVNULL,\n                       capture_output=True, text=True)\n    sys.stdout.write(r.stdout); sys.stderr.write(r.stderr)\n    return r.returncode\n\n\ndef run(code):\n    tree = ast.parse(code, \"<cell>\")\n    last = ast.Expression(tree.body.pop().value) if tree.body and isinstance(tree.body[-1], ast.Expr) else None\n    exec(compile(tree, \"<cell>\", \"exec\"), space)\n    return eval(compile(last, \"<cell>\", \"eval\"), space) if last else None\n\n\nspace[\"sh\"] = sh\nsys.stdout, sys.stderr = Stream(\"stdout\"), Stream(\"stderr\")\nemit(ready=True)\nwhile True:\n    try:\n        line = sys.stdin.readline()\n        if not line: break\n        if not line.strip(): continue\n        m = json.loads(line); current = m[\"id\"]\n        value = run(m[\"code\"])\n        emit(done=\"ok\", value=None if value is None else repr(value))\n    except KeyboardInterrupt:\n        emit(done=\"interrupted\")\n    except SystemExit as e:\n        emit(done=\"ok\", value=None)\n    except BaseException:\n        traceback.print_exc()\n        emit(done=\"error\")\n    current = None\n";
let kern = null;
function kernStart() {
  if (kern) return kern.ready;
  const k = kern = {buf: '', wait: new Map(), core: null, ready: null, alive: true};
  let readyNow;
  k.ready = new Promise((res, rej) => { readyNow = res; k.fail = rej; });
  mkdirs(HOME + '/.tos/x');
  put(HOME + '/.tos/cells.py', new TextEncoder().encode(CELLS), 0o644);   // второе ядро после выхода первого: файл уже есть
  const dec = new TextDecoder();
  const io = {rows: 24, cols: 200, ready: () => null, write(bytes) {
    k.buf += dec.decode(bytes, {stream: true});
    let i;
    while ((i = k.buf.indexOf('\n')) >= 0) {
      let l = k.buf.slice(0, i).replace(/\r$/, ''); k.buf = k.buf.slice(i + 1);
      const at = l.indexOf('{"id"'); if (at < 0) continue;
      let m; try { m = JSON.parse(l.slice(at)); } catch (_) { continue; }
      if (m.ready) { readyNow(true); continue; }
      const w = k.wait.get(m.id); if (!w) continue;
      if (m.stream) w[m.stream === 'stderr' ? 'err' : 'out'].push(m.text);
      if (m.done) { k.wait.delete(m.id); w.resolve({done: m.done, value: m.value, out: w.out.join(''), err: w.err.join('')}); }
    }
  }};
  const h = self.VosHost.createHost(fs, io, programs, (elf) => self.WasmMat.materialize(elf, OPTS).wasm);
  k.core = self.WasmGenCore.create(h, {
    rootBytes: busybox, rootName: 'busybox.wasm', argv: ['sh', '-c', 'stty -echo -icanon; exec python3 -u ' + HOME + '/.tos/cells.py'],
    env: {PATH: '/bin', HOME, PWD: HOME, USER: 'root', SHELL: '/bin/sh', TERM: 'dumb'},
    cwd: HOME, umask: 0o022, pid: 1, ppid: 0
  });
  k.core.run().then((code) => kernDead('ядро Python вышло с кодом ' + code), (e) => kernDead('ядро Python упало: ' + (e && e.message || e)));
  return k.ready;
}
function kernDead(why) {
  const k = kern; if (!k) return;
  kern = null; k.fail(new Error(why));
  for (const w of k.wait.values()) w.resolve({done: 'error', value: null, out: w.out.join(''), err: w.err.join('') + why + '\n'});
}
let cellSeq = 0;
async function cell(code) {
  await kernStart();
  const k = kern, id = ++cellSeq, t0 = performance.now();
  const r = await new Promise((resolve) => {
    k.wait.set(id, {resolve, out: [], err: []});
    k.core.feedTerminal(new TextEncoder().encode(JSON.stringify({id, code: String(code)}) + '\n'));
  });
  return Object.assign(r, {ms: Math.round(performance.now() - t0)});
}

// Одна команда: свой хост поверх общего fs. Дескрипторы 0–2 — не терминал: 0 пустой, 1 и 2 копятся отдельно.
async function cmd(line, cwd) {
  const out = [], err = [];
  let outN = 0, errN = 0;
  const LIMIT = 4 << 20;
  const keep = (arr, b, n) => { if (n < LIMIT) arr.push(b.slice(0, Math.max(0, Math.min(b.length, LIMIT - n)))); return n + b.length; };
  const io = {rows: 24, cols: 80, write: (b) => { errN = keep(err, b, errN); }, ready: () => null};
  const h = self.VosHost.createHost(fs, io, programs, (elf) => self.WasmMat.materialize(elf, OPTS).wasm);
  const write = h.write, read = h.read, fstat = h.fstat;
  h.isatty = () => false;
  h.write = (fd, buf, off, len, pos) => {
    if (fd === 1) { outN = keep(out, buf.subarray(off, off + len), outN); return len; }
    if (fd === 2) { errN = keep(err, buf.subarray(off, off + len), errN); return len; }
    return write(fd, buf, off, len, pos);
  };
  h.writeStderr = (b) => { errN = keep(err, b, errN); return b.length; };
  h.read = (fd, buf, off, len, pos) => (fd === 0 ? 0 : read(fd, buf, off, len, pos));
  h.fstat = (fd) => {
    if (fd > 2) return fstat(fd);
    const t = Date.now();
    return {dev: 1, ino: 0, mode: 0o010000 | 0o600, nlink: 1, uid: 0, gid: 0, rdev: 0, size: 0, blksize: 4096, blocks: 0,
      atimeMs: t, mtimeMs: t, ctimeMs: t, isFile: () => false, isDirectory: () => false, isSymbolicLink: () => false, isCharacterDevice: () => false};
  };
  const t0 = performance.now();
  const core = self.WasmGenCore.create(h, {
    rootBytes: busybox, rootName: 'busybox.wasm', argv: ['sh', '-c', String(line)],
    env: {PATH: '/bin', HOME, PWD: cwd || HOME, USER: 'root', SHELL: '/bin/sh', TERM: 'dumb'},
    cwd: cwd || HOME, umask: 0o022, pid: 1, ppid: 0
  });
  let code;
  try { code = await core.run(); } finally { try { h.dispose(); } catch (_) {} }
  const join = (a) => { const n = a.reduce((s, x) => s + x.length, 0), all = new Uint8Array(n); let at = 0; for (const x of a) { all.set(x, at); at += x.length; } return new TextDecoder().decode(all); };
  return {out: join(out), err: join(err), code, ms: Math.round(performance.now() - t0), cut: outN > LIMIT || errN > LIMIT};
}

const clean = (p) => {
  const s = String(p || '');
  if (s.split('/').includes('..')) throw new Error('плохой путь: ' + p);
  return s.startsWith('/') ? s : HOME + '/' + s;
};
// MemFs.writeFile только создаёт файл (на существующем — EEXIST): перезапись = удалить и создать заново.
function put(p, data, mode) {
  try { fs.unlink(p); } catch (e) { if (e.code !== 'ENOENT') throw e; }
  fs.writeFile(p, data, mode);
}
function mkdirs(p) {
  for (let i = p.indexOf('/', 1); i > 0; i = p.indexOf('/', i + 1))
    try { fs.mkdir(p.slice(0, i)); } catch (e) { if (e.code !== 'EEXIST') throw e; }
}

let ready = null;
self.onmessage = async (e) => {
  const m = e.data;
  if (m.k === 'init') { ready = boot(m).catch((err) => postMessage({k: 'bootfail', error: String(err && err.message || err)})); return; }
  try {
    await ready;
    let r;
    if (m.k === 'cmd') r = await cmd(m.line, m.cwd);
    else if (m.k === 'cell') r = await cell(m.code);
    else if (m.k === 'intr') { if (kern) kern.core.feedTerminal(new Uint8Array([3])); r = {}; }
    else if (m.k === 'write') { const p = clean(m.path); mkdirs(p); put(p, new Uint8Array(m.data), 0o644); r = {path: p}; }
    else if (m.k === 'read') { const p = clean(m.path); r = {path: p, text: new TextDecoder().decode(fs.readFile(p))}; }
    else if (m.k === 'ls') { const p = clean(m.path || HOME); r = {path: p, files: fs.readdir(p).map((e) => (e.isDirectory() ? e.name + '/' : e.name))}; }
    else throw new Error('неизвестная команда ' + m.k);
    postMessage(Object.assign({k: 'done', id: m.id}, r));
  } catch (err) {
    postMessage({k: 'fail', id: m.id, error: String(err && err.message || err)});
  }
};
