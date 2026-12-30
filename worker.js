// ТамперОС: воркер машины. Pyodide + /home в IndexedDB (IDBFS).
// Протокол с главным потоком (machine.js), всё через postMessage:
//   main → worker: {k:'init', runner?, hxzip?} runner — текст runner_tamperos.py, hxzip — ArrayBuffer hxbrowser.zip
//                                             (их даёт скрипт из своих @resource; без них — fetch рядом с воркером)
//                  {k:'tvp', id, doc}         прогнать ТВП-документ
//                  {k:'py', id, code}         выполнить Python (консоль страницы)
//                  {k:'put', id, files:[{path, data}]}  положить файлы в /home
//                  {k:'write', id, path, text}          записать текстовый файл в /home
//                  {k:'read', id, path}                 прочитать текстовый файл из /home
//                  {k:'unzip', id, data}      распаковать zip в /home
//                  {k:'zip', id}              собрать /home в zip
//                  {k:'ls', id}               список файлов /home
//                  {k:'ensure', id, packages} поставить пакеты (pyodide / micropip)
//                  {k:'http', id, method, url, body, headers}  HTTP-запрос через pyfetch
//                  {k:'defs', id, op, text}   библиотека !def в /home/tos_defs.py (list/set/add/clear)
//                  {k:'hibernate', id}        снять гибернацию (journal/vars/пакеты) в /home/tos_hibernate.json
//                  {k:'wake', id}             проснуться: загрузить гибернацию и поставить пакеты
//                  {k:'wipe', id}             очистить /home (с сохранением самого монтирования IDBFS)
//   worker → main: {k:'ready', version} | {k:'slot', t, table, n} | {k:'slotend'}
//                  {k:'render', content, title, mime} | {k:'domreq', id, op, payload}
//                  {k:'done', id, ...} | {k:'fail', id, error}
//   main → worker: {k:'domres', id, result}   (ответ на domreq, вне очереди команд)
'use strict';
const PYODIDE_URL = 'https://cdn.jsdelivr.net/pyodide/v0.27.2/full/';
const HOME = '/home';
const CWD = '/home';   // cwd = /home: загруженные файлы видны по относительным путям
const DEFS_FILE = HOME + '/tos_defs.py';

// Встроенные хелперы, доступные каждому ТВП-документу как !def (переопределяются дефами модели и /home/tos_defs.py).
// Мост в DOM: воркер НЕ имеет document/window — результат уходит в главный поток через {k:'render'}.
const TOS_PRELUDE = [
  '!def async ensure(*names)',
  '    import json as _json, js',
  '    r = _json.loads(await js.tos_ensure(list(names)))',
  '    bad = [x for x in (r.get("installed") or []) if not x.get("ok")]',
  '    if r.get("error") or bad:',
  '        raise RuntimeError("ensure не установил: " + str(r.get("error") or bad))',
  '    return r',
  '!def async get(url, headers=None)',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_http("GET", url, None, headers))',
  '!def async post(url, json=None, headers=None)',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_http("POST", url, json, headers))',
  '!def render(content, title="", mime="text/plain")',
  '    import json as _json, js',
  '    js.tos_render(_json.dumps({"content": str(content), "title": str(title), "mime": str(mime)}))',
  '!def render_plot(title="график")',
  '    import json as _json, js, base64, io',
  '    import matplotlib.pyplot as plt',
  '    buf = io.BytesIO()',
  '    plt.savefig(buf, format="png", bbox_inches="tight")',
  '    plt.close("all")',
  '    js.tos_render(_json.dumps({"content": base64.b64encode(buf.getvalue()).decode("ascii"), "title": str(title), "mime": "image/png"}))',
  '!def async dom_find(selector, highlight=True)',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_dom("find", _json.dumps({"selector": str(selector), "highlight": bool(highlight)})))',
  '!def async dom_fill(selector, value, highlight=True)',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_dom("fill", _json.dumps({"selector": str(selector), "value": str(value), "highlight": bool(highlight)})))',
  '!def async dom_templates(data, selector=None, highlight=True)',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_dom("templates", _json.dumps({"data": data, "selector": selector, "highlight": bool(highlight)})))',
  '!def async dom_clear()',
  '    import json as _json, js',
  '    return _json.loads(await js.tos_dom("clear", "{}"))'
].join('\n');

let py = null, ib = null, ready = null, hxBoot = null, HXZIP = null;
const installedPkgs = new Set();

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

// Мост в DOM: главный поток (ox-machine-lib → oxalpha-agent) рисует переданное инлайново.
self.tos_render = (s) => {
  let p = {};
  try { p = JSON.parse(s); } catch (_) { p = {content: String(s)}; }
  postMessage({k: 'render', content: p.content, title: p.title || '', mime: p.mime || 'text/plain'});
};
// Запрос к DOM главной страницы: воркер не имеет document, поэтому просим адаптер найти / подсветить / заполнить.
// Идёт мимо queue команд, иначе слот, ждущий ответа, заблокировал бы сам себя.
let domSeq = 0;
const domWaiting = new Map();
self.tos_dom = (op, payload) => new Promise((resolve) => {
  const id = ++domSeq;
  let p = {};
  try { p = JSON.parse(payload); } catch (_) {}
  const t = setTimeout(() => {
    if (domWaiting.delete(id)) resolve(JSON.stringify({ok: false, error: 'DOM: таймаут 15 с'}));
  }, 15000);
  domWaiting.set(id, (r) => { clearTimeout(t); resolve(JSON.stringify(r)); });
  postMessage({k: 'domreq', id, op: String(op), payload: p});
});
const PKG_ALIAS = {
  date: ['python-dateutil', 'pytz'],
  plot: ['matplotlib', 'pandas'],
  full: ['numpy', 'pandas', 'matplotlib', 'python-dateutil', 'pytz', 'regex']
};
async function ensurePackages(names) {
  const list = (Array.isArray(names) ? names : String(names || '').split(/[,\s]+/))
    .map((s) => String(s).trim()).filter(Boolean);
  const flat = [];
  for (const x of list) for (const y of (PKG_ALIAS[x] || [x])) if (!flat.includes(y)) flat.push(y);
  if (!flat.length) return {installed: []};
  const out = [];
  for (const p of flat) {
    if (installedPkgs.has(p)) { out.push({name: p, ok: true, via: 'кэш'}); continue; }
    let via = '', err = '';
    try {
      // Встроенные пакеты Pyodide (numpy, pandas, matplotlib, scipy, sqlite3…)
      await py.loadPackage(p);
      via = 'pyodide';
    } catch (e1) {
      err = String(e1 && e1.message || e1);
      try {
        // Чистые wheel-пакеты PyPI (python-dateutil, pytz, regex…)
        await py.loadPackage('micropip');
        await py.runPythonAsync('import micropip\nawait micropip.install(' + JSON.stringify(p) + ')');
        via = 'micropip';
      } catch (e2) {
        err += ' | ' + String(e2 && e2.message || e2);
      }
    }
    if (via) { installedPkgs.add(p); out.push({name: p, ok: true, via}); }
    else out.push({name: p, ok: false, error: err});
  }
  return {installed: out};
}
self.tos_ensure = async (names) => {
  try { return JSON.stringify(await ensurePackages(names)); }
  catch (e) { return JSON.stringify({installed: [], error: String(e)}); }
};
async function httpCall(method, url, body, headers) {
  return toJs(await py.globals.get('_tos_http')(method, url, body, headers));
}
self.tos_http = async (method, url, body, headers) => {
  try { return JSON.stringify(await httpCall(method, url, body, headers)); }
  catch (e) { return JSON.stringify({status: 0, ok: false, text: '', json: null, error: String(e)}); }
};
function homePath(path) {
  const clean = String(path || '').replace(/^\/+/, '');
  if (!clean || clean.split('/').includes('..')) throw new Error('плохой путь: ' + path);
  return HOME + '/' + clean;
}
function defsText() {
  try { return py.FS.readFile(DEFS_FILE, 'utf8'); } catch (_) { return ''; }
}
function validateDefs(text) {
  const mod = py.globals.get('_tvp');
  try {
    const items = toJs(mod.parse_doc(String(text || '')));
    const bad = items.filter((it) => it[0] !== 'def');
    if (bad.length) throw new Error('в библиотеке дефов разрешены только !def-блоки (строка ' + (bad[0][1] || '?') + ')');
    return items.map((it) => String(it[1]).replace(/^async\s+/, '').split('(')[0].trim());
  } finally { mod.destroy(); }
}

function syncfs(populate) {
  return new Promise((res, rej) => py.FS.syncfs(populate, (e) => e ? rej(e) : res()));
}

async function boot(msg) {
  importScripts(PYODIDE_URL + 'pyodide.js');
  py = await loadPyodide({indexURL: PYODIDE_URL});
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
def _tos_hibernate():
    import json as _json
    snap = {}
    for k, v in list(_tvp_persist.items()):
        try:
            _json.dumps(v)
            snap[k] = v
        except Exception:
            snap[k] = repr(v)
    return _json.dumps({"journal": repr(_tvp_persist), "vars": snap})
def _tos_unhibernate(blob):
    import json as _json
    d = _json.loads(blob)
    if isinstance(d, dict) and "vars" in d: d = d["vars"]
    if not isinstance(d, dict): return 0
    for k, v in d.items():
        _tvp_persist[k] = v
    return len(d)
def _tos_wipe():
    import os, shutil
    n = 0
    for name in list(os.listdir("${HOME}")):
        p = os.path.join("${HOME}", name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p); n += 1
        else:
            os.remove(p); n += 1
    return n
async def _tos_ensure(names):
    import json as _json, micropip, pyodide_js
    out = []
    for p in names:
        p = str(p).strip()
        if not p: continue
        try:
            await pyodide_js.loadPackage(p)
            out.append({"name": p, "ok": True, "via": "pyodide"})
        except Exception as e1:
            try:
                await micropip.install(p)
                out.append({"name": p, "ok": True, "via": "micropip"})
            except Exception as e2:
                out.append({"name": p, "ok": False, "error": "%s | %s" % (e1, e2)})
    return out
async def _tos_http(method, url, body=None, headers=None):
    import json as _json
    from pyodide.http import pyfetch
    h = dict(headers or {})
    kw = {"method": str(method).upper(), "headers": h}
    if body is not None:
        if isinstance(body, (str, bytes)):
            kw["body"] = body
        else:
            kw["body"] = _json.dumps(body)
            h.setdefault("Content-Type", "application/json")
    r = await pyfetch(url, **kw)
    txt = await r.string()
    try: data = _json.loads(txt)
    except Exception: data = None
    return {"status": r.status, "ok": bool(r.ok), "text": txt, "json": data}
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
      const doc = TOS_PRELUDE + '\n' + defsText() + '\n' + (m.doc || '');
      const r = toJs(await g.get('_tos_run_tvp')(doc));   // корутина: слоты могут ждать промисы браузера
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
    case 'read':
      return {text: py.FS.readFile(homePath(m.path), 'utf8')};
    case 'write': {
      const full = homePath(m.path);
      py.FS.mkdirTree(full.slice(0, full.lastIndexOf('/')));
      const txt = String(m.text == null ? '' : m.text);
      py.FS.writeFile(full, new TextEncoder().encode(txt));
      await syncfs(false);
      return {path: full, size: txt.length};
    }
    case 'ensure':
      return await ensurePackages(m.packages || m.names || []);
    case 'http':
      return {http: await httpCall(m.method || 'GET', m.url, m.body, m.headers)};
    case 'defs': {
      const op = m.op || 'list';
      if (op === 'list') return {text: defsText(), names: validateDefs(defsText())};
      if (op === 'clear') {
        py.FS.writeFile(DEFS_FILE, new Uint8Array(0));
        await syncfs(false);
        return {text: '', names: []};
      }
      const add = String(m.text || '');
      if (op === 'set' || op === 'add') {
        const body = op === 'set' ? add : (defsText().trim() ? defsText().replace(/\s*$/, '') + '\n\n' : '') + add;
        const names = validateDefs(body);
        py.FS.writeFile(DEFS_FILE, new TextEncoder().encode(body));
        await syncfs(false);
        return {text: body, names};
      }
      throw new Error('неизвестная операция defs: ' + op);
    }
    case 'hibernate': {
      const snap = JSON.parse(g.get('_tos_hibernate')());
      const doc = {
        at: new Date().toISOString(), version: 1,
        packages: Array.from(installedPkgs),
        journal: snap.journal, vars: snap.vars,
        files: toJs(g.get('_tos_ls')()).length
      };
      py.FS.writeFile(HOME + '/tos_hibernate.json', new TextEncoder().encode(JSON.stringify(doc, null, 2)));
      await syncfs(false);
      return {hibernated: true, packages: doc.packages, vars: Object.keys(snap.vars || {}).length, files: doc.files};
    }
    case 'wake': {
      let doc = null;
      try { doc = JSON.parse(py.FS.readFile(HOME + '/tos_hibernate.json', 'utf8')); } catch (_) {}
      const restored = doc ? g.get('_tos_unhibernate')(JSON.stringify(doc.vars || {})) : 0;
      const pkgs = (doc && Array.isArray(doc.packages)) ? doc.packages : [];
      const r = pkgs.length ? await ensurePackages(pkgs) : {installed: []};
      return {woke: true, loaded: !!doc, vars: restored, packages: r.installed || [], at: doc && doc.at};
    }
    case 'wipe': {
      const n = g.get('_tos_wipe')();
      await syncfs(false);
      return {removed: n};
    }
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
  if (m.k === 'init') { ready = boot(m).catch((err) => postMessage({k: 'bootfail', error: String(err)})); return; }
  if (m.k === 'domres') {
    const cb = domWaiting.get(m.id);
    if (cb) { domWaiting.delete(m.id); cb(m.result || {ok: false, error: 'DOM: пустой ответ'}); }
    return;
  }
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
