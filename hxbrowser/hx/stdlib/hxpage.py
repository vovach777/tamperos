"""hxpage — run a web page in a real browser and get facts back as data: errors, text, the Three.js scene.

Works without eyes: everything is numbers and text. Needs the harness to run with allow_browser=true.

    from hxpage import probe
    r = probe("index.html")            # prints a short summary, returns a dict
    r["errors"]                        # page errors, console errors, failed requests: must be []
    r["text"]                          # visible text of the page
    r["value"]                         # result of js=..., if given:  probe("index.html", js="document.title")
    r["scene"]                         # Three.js objects (found by themselves, the page exports nothing):
                                       #   name, type, min/max [x,y,z] in world units, screen [x0,y0,x1,y1] (0..1 = inside the frame),
                                       #   color, count (instances), visible
    r["camera"]                        # position, fov, elevation (degrees above the horizon)
    from hxpage import find
    board = find(r, "surfboard")       # one object by its .name, so give your objects names: mesh.name = "surfboard"

Use the same calls in node checks: they see the page as it is now.
"""
from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading

__all__ = ["probe", "find"]

CACHE = pathlib.Path(".tmp") / "hxpage"      # the harness empties it before every round of checks
SKIP = {".venv", ".hx", ".tmp", ".pw-browsers", ".pip-cache", ".appdata", "__pycache__", "node_modules"}
ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]

# Three.js announces every scene and renderer to window.__THREE_DEVTOOLS__ if it exists
HOOK = """
window.__hxSeen = []; window.__THREE_DEVTOOLS__ = new EventTarget();
window.__THREE_DEVTOOLS__.addEventListener('observe', (e) => {
  const o = e.detail; window.__hxSeen.push(o);
  if (o && typeof o.render === 'function') { const f = o.render; o.render = function (s, c) { window.__hxLast = [s, c]; return f.apply(this, arguments); }; }
});
"""

COLLECT = """
() => {
  const r3 = (v) => Math.round(v * 1000) / 1000, last = window.__hxLast;
  const scene = last ? last[0] : window.__hxSeen.find((o) => o && o.isScene);
  if (!scene) return { scene: null, camera: null };
  scene.updateMatrixWorld(true);
  const cam = last && last[1]; let vp = null, camera = null;
  const mul = (a, b) => { const o = new Array(16).fill(0); for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) o[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k]; return o; };
  if (cam) {
    cam.updateMatrixWorld(); vp = mul(cam.projectionMatrix.elements, cam.matrixWorldInverse.elements);
    const e = cam.matrixWorld.elements;     // -z axis is where the camera looks
    camera = { type: cam.type, position: [r3(e[12]), r3(e[13]), r3(e[14])], fov: cam.fov ?? null, aspect: cam.aspect ? r3(cam.aspect) : null,
               elevation: r3(Math.asin(Math.max(-1, Math.min(1, e[9] / Math.hypot(e[8], e[9], e[10])))) * 180 / Math.PI) };
  }
  const box = (root) => {
    const b = { min: [1e9, 1e9, 1e9], max: [-1e9, -1e9, -1e9], s: [1e9, 1e9, -1e9, -1e9], n: 0, count: 0, color: null, behind: false };
    const put = (e, x, y, z) => {
      const p = [0, 1, 2].map((i) => e[i] * x + e[4 + i] * y + e[8 + i] * z + e[12 + i]);
      for (let i = 0; i < 3; i++) { b.min[i] = Math.min(b.min[i], p[i]); b.max[i] = Math.max(b.max[i], p[i]); }
      b.n++;
      if (vp) {
        const w = vp[3] * p[0] + vp[7] * p[1] + vp[11] * p[2] + vp[15];
        if (w <= 0) { b.behind = true; return; }
        const u = ((vp[0] * p[0] + vp[4] * p[1] + vp[8] * p[2] + vp[12]) / w + 1) / 2, v = (1 - (vp[1] * p[0] + vp[5] * p[1] + vp[9] * p[2] + vp[13]) / w) / 2;
        b.s = [Math.min(b.s[0], u), Math.min(b.s[1], v), Math.max(b.s[2], u), Math.max(b.s[3], v)];
      }
    };
    root.traverse((m) => {
      const pos = m.geometry && m.geometry.attributes && m.geometry.attributes.position;
      if (!pos || !(m.isMesh || m.isLine || m.isPoints)) return;
      const mat = Array.isArray(m.material) ? m.material[0] : m.material;
      if (!b.color && mat && mat.color) b.color = '#' + mat.color.getHexString();
      if (m.isInstancedMesh) {
        b.count += m.count; m.geometry.computeBoundingBox(); const g = m.geometry.boundingBox, ia = m.instanceMatrix.array;
        for (let i = 0; i < m.count; i++) { const e = mul(m.matrixWorld.elements, Array.from(ia.slice(i * 16, i * 16 + 16)));
          for (let k = 0; k < 8; k++) put(e, k & 1 ? g.max.x : g.min.x, k & 2 ? g.max.y : g.min.y, k & 4 ? g.max.z : g.min.z); }
      } else for (let i = 0; i < pos.count; i++) put(m.matrixWorld.elements, pos.getX(i), pos.getY(i), pos.getZ(i));
    });
    return b;
  };
  const out = [], add = (o, parent) => {
    const b = box(o); if (!b.n) return;
    out.push({ name: o.name || '', type: o.type, parent, children: o.children.length, visible: o.visible, min: b.min.map(r3), max: b.max.map(r3),
               screen: vp && !b.behind ? b.s.map(r3) : null, color: b.color, count: b.count || null });
  };
  const walk = (o, parent, depth) => { for (const c of o.children) { if (depth === 0 || c.name) add(c, parent); walk(c, c.name || parent, depth + 1); } };
  walk(scene, '', 0);
  return { scene: out, camera };
}
"""


def _install():
    try:
        import playwright  # noqa: F401
    except ImportError:
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError("could not install playwright: " + (e.stderr or "")[-400:]) from None


def _launch(p):
    """The browser named in config.json, else Playwright's Chromium, else an installed Chrome / Edge, else download Chromium."""
    want = os.environ.get("HX_BROWSER", "")
    if want:
        return p.chromium.launch(args=ARGS, **({"channel": want} if want in ("chrome", "msedge", "chromium") else {"executable_path": want}))
    for kw in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
        try:
            return p.chromium.launch(args=ARGS, **kw)
        except Exception as e:
            if "libraries" in str(e) or "PermissionError" in type(e).__name__:
                raise
    r = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("playwright install chromium failed; the user must install a browser, do not work around it:\n"
                           + (r.stderr or r.stdout or "")[-500:])
    return p.chromium.launch(args=ARGS)


def _serve(root="."):
    """A static server for the workspace on 127.0.0.1 (modules and fetch do not work from file://). Returns (server, base url)."""
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(pathlib.Path(root).resolve())))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/"


def _local(path):
    """Workspace-relative posix path of a page inside the workspace."""
    p, root = pathlib.Path(path).resolve(), pathlib.Path.cwd().resolve()
    if root not in p.parents:
        raise PermissionError("local pages must be inside the workspace")
    if not p.is_file():
        raise FileNotFoundError(path)
    return p.relative_to(root).as_posix()


def _key(*parts):
    """Hash of the request and of every workspace file, so a changed script or data file is a new page."""
    h = hashlib.sha256(json.dumps(parts).encode())
    for d, dirs, files in os.walk("."):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and x != "reports")
        for f in sorted(files):
            if not f.endswith((".db", ".db-wal", ".db-shm", ".png")):
                p = os.path.join(d, f)
                h.update(p.encode())
                with open(p, "rb") as fh:
                    h.update(fh.read())
    return h.hexdigest()[:24]


def probe(path, js=None, width=1024, height=640, wait_ms=800, quiet=False):
    """Open a workspace page in the browser; return and summarise errors, text, js value, Three.js scene and camera."""
    rel = _local(path)
    cached = CACHE / (_key(rel, js, width, height, wait_ms) + ".json")
    if cached.is_file():
        rep = json.loads(cached.read_text(encoding="utf-8"))
    else:
        rep = _open(rel, js, width, height, wait_ms)
        CACHE.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    if not quiet:
        _show(rel, rep)
    return rep


def _open(rel, js, width, height, wait_ms):
    _install()
    from playwright.sync_api import sync_playwright
    errors = []
    srv, base = _serve()
    try:
        with sync_playwright() as p:
            b = _launch(p)
            try:
                pg = b.new_page(viewport={"width": width, "height": height})
                pg.set_default_timeout(60000)
                pg.on("pageerror", lambda e: errors.append("page error: " + str(e)[:400]))
                pg.on("console", lambda m: errors.append("console: " + m.text[:400])
                      if m.type == "error" and "favicon.ico" not in str(m.location) else None)
                pg.on("requestfailed", lambda r: errors.append(f"request failed: {r.url[:200]} {r.failure}"))
                pg.add_init_script(HOOK)
                pg.goto(base + rel, wait_until="load")
                pg.wait_for_timeout(wait_ms)
                rep = pg.evaluate(COLLECT)
                rep["value"] = None
                if js:
                    try:
                        rep["value"] = pg.evaluate(js)
                    except Exception as e:                      # one line, not a page of traceback
                        errors.append(f"js={js[:80]!r}: {str(e).splitlines()[0][:200]} (variables of a module are not visible here)")
                rep["title"] = pg.title()
                rep["text"] = pg.evaluate("document.body ? document.body.innerText : ''")[:4000]
                rep["canvas"] = pg.evaluate("[...document.querySelectorAll('canvas')].map((c) => [c.width, c.height])")
            finally:
                b.close()
    finally:
        srv.shutdown()
        srv.server_close()
    rep["errors"] = errors
    return rep


def _show(rel, r):
    print(f"{rel}: errors {len(r['errors'])}, canvas {r['canvas']}, title {r['title'][:60]!r}")
    for e in r["errors"][:6]:
        print("  ! " + e[:300])
    if r["value"] is not None:
        print("  value: " + json.dumps(r["value"], ensure_ascii=False)[:600])
    if r["camera"]:
        c = r["camera"]
        print(f"  camera at {c['position']}, fov {c['fov']}, {c['elevation']} deg above the horizon")
    if r["scene"]:
        print(f"  scene: {len(r['scene'])} objects (name | min xyz | max xyz | screen box, 0..1 is inside the frame)")
        for o in r["scene"][:45]:
            n = f" x{o['count']}" if o["count"] else ""
            print(f"  {(o['name'] or '(no name) ' + o['type'])[:28]}{n} | {o['min']} | {o['max']} | {o['screen']}")
        if len(r["scene"]) > 45:
            print(f"  ... {len(r['scene']) - 45} more in the returned dict")


def find(report, name):
    """The one scene object with this .name; raises if there is none or several."""
    hits = [o for o in report["scene"] or [] if o["name"] == name]
    if len(hits) != 1:
        raise LookupError(f"{name!r}: {len(hits)} objects; names in the scene: {sorted({o['name'] for o in report['scene'] or [] if o['name']})}")
    return hits[0]
