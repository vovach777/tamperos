// ТамперОС: воркер машины. Pyodide + /home в IndexedDB (IDBFS).
// Протокол с главным потоком (machine.js), всё через postMessage:
//   main → worker: {k:'init', runner?, hxzip?} runner — текст runner_tamperos.py, hxzip — ArrayBuffer hxbrowser.zip
//                                             (их даёт скрипт из своих @resource; без них — fetch рядом с воркером)
//                  {k:'tvp', id, doc}         прогнать ТВП-документ
//                  {k:'py', id, code}         выполнить Python (консоль страницы)
//                  {k:'put', id, files:[{path, data}]}  положить файлы в /home
//                  {k:'unzip', id, data}      распаковать zip в /home
//                  {k:'zip', id}              собрать /home в zip
//                  {k:'ls', id}               список файлов /home
//   worker → main: {k:'ready', version} | {k:'slot', t, table, n} | {k:'slotend'}
//                  {k:'done', id, ...} | {k:'fail', id, error}
'use strict';
const PYODIDE_URL = 'https://cdn.jsdelivr.net/pyodide/v0.27.2/full/';
const HOME = '/home';
const CWD = '/home';   // cwd = /home: загруженные файлы видны по относительным путям

let py = null, ib = null, ready = null, hxBoot = null, HXZIP = null;

// hx грузится при первом запросе: sqlite3 из Pyodide и пакет hx (hxbrowser.zip рядом со страницей) в /opt/hxbrowser.
function hxReady() {
  if (hxBoot) return hxBoot;
  hxBoot = (async () => {
    await py.loadPackage('sqlite3');
    const z = HXZIP ? new Uint8Array(HXZIP) : new Uint8Array(await (await fetch('hxbrowser.zip', {cache: 'no-cache'})).arrayBuffer());
    py.FS.writeFile('/tmp/hxbrowser.zip', z);
    py.runPython(`
import zipfile, shutil, sys, json, js
shutil.rmtree('/opt/hxbrowser', ignore_errors=True)
zipfile.ZipFile('/tmp/hxbrowser.zip').extractall('/opt/hxbrowser')
sys.path.insert(0, '/opt/hxbrowser')
import tos_hx
tos_hx.set_timer(lambda t, name: js.tos_slot_begin(t, 'hx', 0), lambda: bool(js.tos_slot_end()))
def _tos_hx(args):
    a = json.loads(args)
    op, sid = a['op'], a['sid']
    if op == 'new':
        return json.dumps({'pack': tos_hx.new_session(sid, a['goal'], a['contract'])})
    if op == 'resume':
        return json.dumps({'pack': tos_hx.resume(sid)})
    if op == 'step':
        return json.dumps(tos_hx.step(sid, a['reply'], a['again']))
    if op == 'user':
        tos_hx.user(sid, a['text']); return json.dumps({'ok': True})
    if op == 'go_on':
        tos_hx.go_on(sid); return json.dumps({'ok': True})
    if op == 'sessions':
        return json.dumps({'sessions': tos_hx.sessions()})
    raise ValueError('неизвестная операция hx ' + op)
`);
  })();
  return hxBoot;
}

// Хуки таймера слота: Python зовёт их из runner_tamperos._run_code.
// slot_end возвращает true, если срок вышел по часам воркера (как сработал бы setitimer).
let deadline = Infinity;
self.tos_slot_begin = (t, table, n) => {
  deadline = performance.now() + Number(t) * 1000;
  postMessage({k: 'slot', t: Number(t), table: String(table), n: Number(n)});
};
self.tos_slot_end = () => {
  const expired = performance.now() > deadline;
  deadline = Infinity;
  if (ib) Atomics.store(ib, 0, 0); // гасим запоздалое прерывание
  postMessage({k: 'slotend'});
  return expired;
};

function syncfs(populate) {
  return new Promise((res, rej) => py.FS.syncfs(populate, (e) => e ? rej(e) : res()));
}

// Нарушения CSP сайта внутри воркера (blob-воркер живёт по политике страницы): что и каким правилом запрещено.
const cspSeen = [];
if (typeof self.addEventListener === 'function') self.addEventListener('securitypolicyviolation', (e) => { try { cspSeen.push(`${e.effectiveDirective || e.violatedDirective} запретил ${String(e.blockedURI || '').replace(/[?#].*$/, '')}`); } catch (_) {} });
const host = (u) => { try { return new URL(u).host; } catch (_) { return u; } };
const cspNote = () => (cspSeen.length ? '; CSP сайта: ' + [...new Set(cspSeen)].slice(0, 3).join('; ') : '');
async function boot(msg) {
  // Что именно не загрузилось и откуда: отдельные сообщения для pyodide.js и для остальных файлов Pyodide.
  try { importScripts(PYODIDE_URL + 'pyodide.js'); }
  catch (e) { await new Promise((r) => setTimeout(r, 0)); throw new Error(`не загрузился ${PYODIDE_URL}pyodide.js с хоста ${host(PYODIDE_URL)}: ${e && e.message || e}${cspNote()}`); }
  try { py = await loadPyodide({indexURL: PYODIDE_URL}); }
  catch (e) { throw new Error(`не загрузились файлы Pyodide (pyodide.asm.wasm, python_stdlib.zip) с хоста ${host(PYODIDE_URL)}: ${e && e.message || e}${cspNote()}`); }
  const FS = py.FS;
  try { FS.mkdirTree(HOME); } catch (e) {}
  FS.mount(FS.filesystems.IDBFS, {}, HOME);
  await syncfs(true);
  try { FS.mkdirTree('/home/pyodide'); } catch (e) {}  // $HOME Pyodide, внутри IDBFS
  if (msg.ib) {
    ib = new Int32Array(msg.ib);
    py.setInterruptBuffer(ib);
  }
  HXZIP = msg.hxzip || null;
  const src = msg.runner || await (await fetch('runner_tamperos.py', {cache: 'no-cache'})).text();
  FS.writeFile('/tmp/runner_tamperos.py', src);
  py.runPython(`
import sys, os, js
sys.path.insert(0, '/tmp')
os.chdir('${CWD}')
import runner_tamperos as _tvp
def _tos_start(t):
    js.tos_slot_begin(t, _tvp._SLOT_INFO["table"], _tvp._SLOT_INFO["n"])
def _tos_stop():
    return bool(js.tos_slot_end())
_tvp.set_timer(_tos_start, _tos_stop)
_tvp_persist = {}
def _tos_doc_error(doc, e):
    # Сбой раннера на всём документе (!def не компилируется, ошибка разбора и т.п.) — это результат прогона,
    # его получает модель: что упало, где и почему. Сам раннер не меняем.
    where = ""
    if isinstance(e, SyntaxError):
        try:
            for it in _tvp.parse_doc(doc):
                if it[0] == "def":
                    try:
                        h = it[1][6:].strip() if it[1].startswith("async ") else it[1]
                        compile(("async def " if it[1].startswith("async ") else "def ") + h + ":\\n" + "\\n".join(it[2]), "<def>", "exec")
                    except SyntaxError as e2:
                        ln = (e2.lineno or 1) - 1
                        txt = (e2.text or (it[2][ln - 1] if 0 < ln <= len(it[2]) else "")).strip()
                        where = " в !def %s, строка %s тела: %s" % (it[1], ln, txt)
                        e = e2
                        break
        except Exception:
            pass
    msg = "%s: %s%s" % (type(e).__name__, getattr(e, "msg", None) or e, where)
    if "await" in msg and "async" in msg:
        msg += " — для await пиши !def async имя(...)"
    return {"summary": "💥 документ не выполнен: " + msg + "\\n📊 total: 0/0 — прогон не начался, исправь документ", "results": [], "journal": "", "doc_error": msg}
async def _tos_run_tvp(doc):
    try:
        summary, results, journal = await _tvp.run_doc_async(doc, _tvp_persist)
    except Exception as e:
        return _tos_doc_error(doc, e)
    rows = [[t, n, s, shown, ok, why] for (t, n, s, shown, ok, why) in results]
    return {"summary": summary, "results": rows, "journal": repr(journal)}
def _tos_zip_home():
    import zipfile, io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk("${HOME}"):
            for f in files:
                p = os.path.join(root, f)
                z.write(p, os.path.relpath(p, "${HOME}"))
    return buf.getvalue()
def _tos_unzip(data):
    import zipfile, io
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
        names = z.namelist()
        for n in names:
            if n.startswith("/") or ".." in n.split("/"):
                raise ValueError("плохой путь в zip: " + n)
        z.extractall("${HOME}")
    return len(names)
def _tos_ls():
    out = []
    for root, dirs, files in os.walk("${HOME}"):
        for f in files:
            p = os.path.join(root, f)
            out.append([os.path.relpath(p, "${HOME}"), os.path.getsize(p)])
    return sorted(out)
`);
  postMessage({k: 'ready', version: py.version, interrupt: !!ib});
}

function toJs(v) {
  if (v && typeof v.toJs === 'function') {
    const r = v.toJs({dict_converter: Object.fromEntries});
    v.destroy();
    return r;
  }
  return v;
}

async function handle(m) {
  const g = py.globals;
  switch (m.k) {
    case 'tvp': {
      const r = toJs(await g.get('_tos_run_tvp')(m.doc));   // корутина: слоты могут ждать промисы браузера
      await syncfs(false);
      return r;
    }
    case 'py': {
      let out = '';
      py.setStdout({batched: (s) => { out += s + '\n'; }});
      py.setStderr({batched: (s) => { out += s + '\n'; }});
      try {
        const v = await py.runPythonAsync(m.code);
        const shown = v === undefined ? '' : String(v);
        if (v && v.destroy) v.destroy();
        return {out, value: shown};
      } finally {
        py.setStdout(); py.setStderr();
        await syncfs(false);
      }
    }
    case 'put': {
      for (const f of m.files) {
        const clean = f.path.replace(/^\/+/, '');
        if (clean.split('/').includes('..')) throw new Error('плохой путь: ' + f.path);
        const full = HOME + '/' + clean;
        py.FS.mkdirTree(full.slice(0, full.lastIndexOf('/')));
        py.FS.writeFile(full, new Uint8Array(f.data));
      }
      await syncfs(false);
      return {count: m.files.length};
    }
    case 'unzip': {
      const n = g.get('_tos_unzip')(new Uint8Array(m.data));
      await syncfs(false);
      return {count: n};
    }
    case 'zip': {
      const p = g.get('_tos_zip_home')();
      const bytes = p.toJs(); p.destroy();
      const copy = bytes.slice();
      return {data: copy.buffer, transfer: true};
    }
    case 'ls':
      return {files: toJs(g.get('_tos_ls')())};
    case 'hx': {                                   // харнесс hx (контракт v3 и др.) прямо здесь, см. hxbrowser/tos_hx.py
      await hxReady();
      const args = JSON.stringify({op: m.op, sid: m.sid, goal: m.goal || '', reply: m.reply || '', text: m.text || '', contract: m.contract || 'v3', again: !!m.again});
      const r = toJs(g.get('_tos_hx')(args));
      await syncfs(false);
      return {hx: JSON.parse(r)};
    }
    default:
      throw new Error('неизвестная команда ' + m.k);
  }
}

let queue = Promise.resolve();
self.onmessage = (e) => {
  const m = e.data;
  if (m.k === 'init') { ready = boot(m).catch((err) => postMessage({k: 'bootfail', error: String(err && err.message || err), csp: cspSeen.slice(0, 3)})); return; }
  queue = queue.then(async () => {
    await ready;
    try {
      // Сначала подтянуть /home из IndexedDB: если файлы менял кто-то ещё (другая вкладка-машина, старая копия),
      // а мы запишем своё устаревшее представление обратно (syncfs(false)), чужие файлы сотрутся. Так в 0.3.0
      // пропадал /home: при нескольких машинах выгрузка давала пустой zip.
      await syncfs(true);
      const r = await handle(m);
      if (r && r.transfer) postMessage({k: 'done', id: m.id, data: r.data}, [r.data]);
      else postMessage({k: 'done', id: m.id, ...r});
    } catch (err) {
      postMessage({k: 'fail', id: m.id, error: String(err && err.message || err)});
    }
  });
};
