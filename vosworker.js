// Машина vos.js для ТамперОС (tos3): sh из BusyBox и tcc, собранные в WebAssembly, над одной файловой системой в памяти.
// Запускается из tamperos.user.js как blob-воркер на странице чата. Файлы vos.js берёт с base (по умолчанию jsDelivr,
// закреплённый коммит vovach777/vos.js) — тот же хост, что и Pyodide, его пускают те же сайты.
// Терминала нет: каждая команда — `sh -c <строка>` в новом процессе, stdout и stderr отдельно, stdin пустой.
// Файлы живут, пока жив воркер (между командами остаются; F5 или перезапуск их стирает).
//
//   main → worker: {k:'init', base}                      поднять машину
//                  {k:'cmd', id, line, cwd?}             выполнить команду
//                  {k:'write', id, path, data}           положить файл (ArrayBuffer)
//                  {k:'read', id, path}                  прочитать файл
//                  {k:'ls', id, path?}                   список каталога
//   worker → main: {k:'ready', applets} | {k:'bootfail', error}
//                  {k:'done', id, ...} | {k:'fail', id, error}
'use strict';

const HOME = '/root';
let VOS = '', fs = null, busybox = null, tcc = null, APPLETS = null;

async function bin(name) {
  const r = await fetch(VOS + 'bin/' + name);
  if (!r.ok) throw new Error(name + ': HTTP ' + r.status);
  return r;
}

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
  const [bb, lib] = await Promise.all([bin('busybox.wasm'), bin('tcc-lib.tar.gz')]);
  busybox = new Uint8Array(await bb.arrayBuffer());
  const tar = new Uint8Array(await new Response(lib.body.pipeThrough(new DecompressionStream('gzip'))).arrayBuffer());
  fs = new self.VosMemFs.MemFs();
  for (const d of ['/bin', '/dev', '/etc', HOME, '/tmp']) fs.mkdir(d);
  fs.chmod('/tmp', 0o1777);
  for (const d of ['null', 'zero', 'tty']) fs.mkdev('/dev/' + d, d);
  fs.writeFile('/bin/busybox', busybox, 0o755, true);
  for (const a of APPLETS) fs.symlink('busybox', '/bin/' + a);
  untar(tar);
  fs.writeFile('/bin/tcc', 'tcc.wasm is fetched on the first run.\n', 0o755);
  fs.writeFile('/etc/passwd', 'root:x:0:0:root:' + HOME + ':/bin/sh\n');
  fs.writeFile('/etc/group', 'root:x:0:\n');
  postMessage({k: 'ready', applets: APPLETS.size});
}

const OPTS = {copyStack: true, yieldLoops: 100000};
const programs = (name) => {
  if (APPLETS.has(name)) return {name: 'busybox', moduleBytes: busybox};
  if (name !== 'tcc') return null;
  return tcc || bin('tcc.wasm').then((r) => r.arrayBuffer()).then((b) => (tcc = {name: 'tcc', moduleBytes: new Uint8Array(b)}));
};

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
    else if (m.k === 'write') { const p = clean(m.path); mkdirs(p); fs.writeFile(p, new Uint8Array(m.data), 0o644); r = {path: p}; }
    else if (m.k === 'read') { const p = clean(m.path); r = {path: p, text: new TextDecoder().decode(fs.readFile(p))}; }
    else if (m.k === 'ls') { const p = clean(m.path || HOME); r = {path: p, files: fs.readdir(p).map((e) => (e.isDirectory() ? e.name + '/' : e.name))}; }
    else throw new Error('неизвестная команда ' + m.k);
    postMessage(Object.assign({k: 'done', id: m.id}, r));
  } catch (err) {
    postMessage({k: 'fail', id: m.id, error: String(err && err.message || err)});
  }
};
