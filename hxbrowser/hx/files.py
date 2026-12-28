"""Session files in the browser: a list, pages opened live, downloads. Read-only.

A page here was written by a model, so it must not share an origin with the runner's API: this is a server of its own on another
port, and it has no way to act. The address holds a key made from the runner's token for one session only: a page can read its
own address and thus the files next to it, but not the token and not other sessions. Dot folders (.hx, .venv, .tmp) are not shown.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import io
import os
import stat
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import versions

# explicit: on Windows the registry may say that .js is text/plain, and then modules do not load
TYPES = {".html": "text/html", ".htm": "text/html", ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".json": "application/json",
         ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
         ".ico": "image/x-icon", ".pdf": "application/pdf", ".wasm": "application/wasm", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".mp4": "video/mp4",
         ".webm": "video/webm", ".woff2": "font/woff2", ".glb": "model/gltf-binary"}
ZIP_LIMIT = 300 << 20
CSS = """:root{color-scheme:light dark;background:light-dark(#ffffff,#1e1e2e);color:light-dark(#1f1f1f,#e6e6ef)}body{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:32px auto;padding:0 16px}h1{font-size:20px;margin:0 0 4px}
p{margin:0 0 16px;opacity:.75}table{border-collapse:collapse;width:100%}td{padding:7px 10px;border-top:1px solid #8884}td.n{text-align:right;white-space:nowrap;opacity:.75}
a{color:light-dark(#0b57d0,#8ab4f8);text-decoration:none}a:hover{text-decoration:underline}tr.page td:first-child{font-weight:600}"""


def key(token: str, sid: str) -> str:
    return hmac.new(token.encode(), b"files:" + sid.encode(), hashlib.sha256).hexdigest()[:32]


def _hidden(name: str) -> bool:
    return name.startswith(".") or name == "__pycache__" or name.endswith(".partial.meta")


def _size(n: int) -> str:
    return f"{n} Б" if n < 1024 else f"{n / 1024:.1f} КБ" if n < 1 << 20 else f"{n / (1 << 20):.1f} МБ"


def _ctype(name: str, data: bytes) -> str:
    ctype = TYPES.get(Path(name).suffix.lower())
    if ctype is None:
        ctype = "application/octet-stream" if b"\0" in data[:4096] else "text/plain"
    if ctype.startswith("text/") or ctype == "application/json":
        ctype += "; charset=utf-8"
    return ctype


def versions_page(cfg, sid: str, rel: list[str]) -> bytes:
    """The versions of one file as HTML (when, what, links to open or download); for the workspace itself, every file that ever had a version."""
    title = html.escape("/".join([sid, *rel]))
    if not rel:
        names = versions.names(cfg, sid)
        table = (f'<table>{"".join(f"<tr><td><a href=\"{quote(x)}?versions\">{html.escape(x)}</a></td></tr>" for x in names)}</table>'
                 if names else "<p>Версий пока нет.</p>")
        return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><title>Версии: {title}</title><style>{CSS}</style>'
                f'<h1>Версии: {title}</h1>{table}</html>').encode("utf-8")
    rows = versions.history(cfg, sid, "/".join(rel))
    if rows:
        body = "".join(
            f'<tr><td class=n>{time.strftime("%d.%m.%Y %H:%M", time.localtime(x["time"]))}</td><td>{html.escape(x["subject"])}</td>'
            f'<td class=n>{x["rev"][:12]}</td><td class=n><a href="?rev={x["rev"]}">открыть</a> · <a href="?rev={x["rev"]}&amp;dl">скачать</a></td></tr>'
            for x in rows)
        table = f'<table><tr><td>когда</td><td>что</td><td>версия</td><td></td></tr>{body}</table>'
    else:
        table = "<p>Версий пока нет.</p>"
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8"><title>Версии: {title}</title><style>{CSS}</style>'
            f'<h1>Версии: {title}</h1>{table}</html>').encode("utf-8")


def versioned(cfg, sid: str, rel: list[str], q: dict):
    """For ?rev=<commit> or ?versions: (code, body, content type, download name); None when neither is asked."""
    rev = (q.get("rev") or [""])[0]
    if rev:
        data = versions.show(cfg, sid, rev, "/".join(rel))
        if data is None:
            return 404, b"not found", "text/plain; charset=utf-8", None
        return 200, data, _ctype(rel[-1] if rel else "", data), rel[-1] if "dl" in q and rel else None
    if "versions" in q:
        return 200, versions_page(cfg, sid, rel), "text/html; charset=utf-8", None
    return None


def read_inside(ws: Path, rel: str, limit: int) -> bytes | None:
    """The first `limit` bytes of a file of the workspace. The model may put a link in the place of a file at any time, and hx sees more than the jail
    does: so the file that is open is asked where it is, not its name."""
    try:
        fd = os.open(ws / rel, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    with open(fd, "rb") as f:
        here = Path(f"/proc/self/fd/{fd}")
        real = Path(os.readlink(here)) if here.exists() else (ws / rel).resolve()
        return f.read(limit) if stat.S_ISREG(os.fstat(fd).st_mode) and real.is_relative_to(ws.resolve()) else None


def let_in(headers, local: set, public: str) -> str:
    """"" or why not. By the public name only what came through Cloudflare Access: its header is looked for, not verified (cloudflared does that, `access.required`),
    so that a tunnel without Access is a closed door and not an open one"""
    host = headers.get("Host", "").lower()
    if host in local:
        return ""
    if not public or host != public:
        return "bad host"
    return "" if headers.get("Cf-Access-Jwt-Assertion") else "для этого имени не включён Cloudflare Access"


class FileServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg, token: str, port: int):
        self.cfg, self.token = cfg, token
        try:
            super().__init__((cfg.bridge_host, port), FileHandler)
        except OSError:                                    # taken: any free one, the panel asks for the address anyway
            super().__init__((cfg.bridge_host, 0), FileHandler)
        p = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{p}", f"localhost:{p}"}
        self.public = cfg.files_public.strip().lower()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def url(self, sid: str, public: bool = False) -> str:
        """public: for a page that was opened by its name in the tunnel"""
        base = f"https://{self.public}" if public and self.public else f"http://127.0.0.1:{self.server_address[1]}"
        return f"{base}/{key(self.token, sid)}/{quote(sid)}/"


class FileHandler(BaseHTTPRequestHandler):
    server: FileServer
    server_version = "hx-files"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, data: bytes, ctype: str, name: str | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")          # the address is a key: not for the sites a page loads from
        if name:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
        self.end_headers()
        self.wfile.write(data)

    def _no(self, code: int, text: str) -> None:
        self._send(code, text.encode("utf-8"), "text/plain; charset=utf-8")

    def do_GET(self):
        why = let_in(self.headers, self.server.allowed_hosts, self.server.public)
        if why:
            return self._no(421, why)
        u = urlparse(self.path)
        parts = [unquote(x) for x in u.path.split("/")[1:]]
        if len(parts) < 2 or not hmac.compare_digest(parts[0].encode(), key(self.server.token, parts[1]).encode()):
            return self._no(404, "not found")
        sid, rel, q = parts[1], [x for x in parts[2:] if x], parse_qs(u.query, keep_blank_values=True)
        ws = self.server.cfg.workspace(sid).resolve()
        if any(_hidden(x) or x == ".." or "/" in x or "\\" in x or ":" in x or "\0" in x for x in rel):
            return self._no(404, "not found")
        p = ws.joinpath(*rel)
        try:
            if not p.resolve().is_relative_to(ws):
                return self._no(404, "такого файла нет")
            hit = versioned(self.server.cfg, sid, rel, q)             # a version asked for still answers after the file has gone
            if hit is not None:
                code, data, kind, name = hit
                return self._send(code, data, kind, name) if code == 200 else self._no(code, data.decode("utf-8", "replace"))
            if not p.exists():
                return self._no(404, "такого файла нет")
            if p.is_dir():
                if not u.path.endswith("/"):                         # relative links need the slash
                    self.send_response(301); self.send_header("Location", quote(u.path, safe="/%") + "/"); self.send_header("Content-Length", "0"); self.end_headers()
                    return
                if "export" in q and p == ws:
                    return self._export(sid)
                return self._zip(p, sid) if "zip" in q else self._list(p, ws, sid, "in" in q)
            data = p.read_bytes()
        except OSError as e:
            return self._no(500, str(e))
        self._send(200, data, _ctype(p.name, data), p.name if "dl" in q else None)

    def _list(self, d: Path, ws: Path, sid: str, inside: bool) -> None:
        """inside: shown in the panel's floating window, where everything opens in place."""
        keep, blank = ("?in", "") if inside else ("", ' target="_blank" rel="noopener"')
        def order(p):
            return (0 if p.suffix.lower() in (".html", ".htm") else 1 if p.is_dir() else 2, p.name.lower())
        rows = []
        if d != ws:
            rows.append('<tr><td><a href="../' + keep + '">↑ назад</a></td><td></td><td></td><td></td></tr>')
        for p in sorted((x for x in d.iterdir() if not _hidden(x.name)), key=order):
            st, name, href = p.stat(), html.escape(p.name), quote(p.name)
            when = time.strftime("%d.%m %H:%M", time.localtime(st.st_mtime))
            if p.is_dir():
                rows.append(f'<tr><td><a href="{href}/{keep}">📁 {name}</a></td><td class=n></td><td class=n>{when}</td><td class=n><a href="{href}/?zip">zip</a></td></tr>')
            else:
                page = p.suffix.lower() in (".html", ".htm")
                rows.append(f'<tr{" class=page" if page else ""}><td><a href="{href}"{blank}>{"▶ " if page else ""}{name}</a></td>'
                            f'<td class=n>{_size(st.st_size)}</td><td class=n>{when}</td><td class=n><a href="{href}?dl">скачать</a> · <a href="{href}?versions">версии</a></td></tr>')
        export = (' · <a href="?versions" title="все файлы, которые когда-либо были в этой папке, и их версии">Версии файлов</a>'
                  ' · <a href="?export" title="переписка (база и лог) и файлы, которые модель создала или изменила">Экспорт сессии</a>' if d == ws else "")
        where = html.escape("/".join([sid, *d.relative_to(ws).parts]))
        body = (f'<!doctype html><html lang="ru"><meta charset="utf-8"><title>{where}</title><style>{CSS}</style><h1>{where}</h1>'
                f'<p>Страницы (▶) открываются живьём, остальное показывается как есть. <a href="?zip">Скачать всё, zip</a>{export}</p>'
                f'<table>{"".join(rows) or "<tr><td>Пока пусто</td></tr>"}</table>'
                + ("<script>parent.postMessage('hx-files', '*')</script>" if inside else "") + "</html>")
        self._send(200, body.encode("utf-8"), "text/html; charset=utf-8")

    def _export(self, sid: str) -> None:
        import sqlite3
        from .snap import bundle
        try:
            data, _ = bundle(self.server.cfg, sid)
        except (RuntimeError, OSError, sqlite3.Error) as e:
            return self._no(500, str(e))
        self._send(200, data, "application/zip", f"{sid}_export.zip")

    def _zip(self, d: Path, sid: str) -> None:
        files, total = [], 0
        for p in sorted(d.rglob("*")):
            rel = p.relative_to(d)
            if p.is_file() and not p.is_symlink() and not any(_hidden(x) for x in rel.parts):
                total += p.stat().st_size; files.append((p, rel))
                if total > ZIP_LIMIT:
                    return self._no(413, "слишком много для одного архива, скачай по частям")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p, rel in files:
                z.write(p, rel.as_posix())
        self._send(200, buf.getvalue(), "application/zip", (sid if d == self.server.cfg.workspace(sid).resolve() else d.name) + ".zip")
