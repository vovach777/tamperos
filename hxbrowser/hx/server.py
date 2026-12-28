"""Bridge mode: local runner for the Tampermonkey userscript.

Hardening against the drive-by RCE of the old runner (CORS *, no auth, text/plain POST):
- binds 127.0.0.1 only; rejects any Host header other than 127.0.0.1:<port> / localhost:<port>
  (stops DNS rebinding);
- every request needs header X-HX-Token == the token in HOME/bridge.token (constant-time compare).
  A custom header forces a CORS preflight in browsers, and the server sends NO CORS headers, so a
  web page can neither send the request nor read the answer. GM_xmlhttpRequest is not bound by CORS;
- POST bodies must be application/json, at most 1 MB;
- the userscript sends the whole last assistant message; the harness itself extracts the code,
  under the same one-block contract as the API mode, and refuses replays of the same text.
"""
from __future__ import annotations

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import __version__, context, engine
from .config import Config, check_session_name
from .files import FileServer
from .store import Store

MAX_BODY = 1 << 20


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg: Config, store: Store, port: int | None = None, contract: str = ""):
        self.cfg, self.store, self.contract = cfg, store, contract       # contract: for the sessions created here
        self.token = cfg.bridge_token()
        self.lock = threading.Lock()          # one step at a time, one DB writer
        super().__init__((cfg.bridge_host, cfg.bridge_port if port is None else port), Handler)
        p = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{p}", f"localhost:{p}"}
        self.files = FileServer(cfg, self.token, 0 if port == 0 else p + 1)      # another port: another origin for pages by a model

    def server_close(self):
        super().server_close()
        self.files.shutdown(); self.files.server_close()


class Handler(BaseHTTPRequestHandler):
    server: BridgeServer
    server_version = "hx-bridge"
    sys_version = ""

    def log_message(self, fmt, *args):  # quiet; the DB is the log
        pass

    def _send(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _gate(self) -> bool:
        if self.headers.get("Host", "") not in self.server.allowed_hosts:
            self._send(421, {"error": "bad host"})
            return False
        tok = self.headers.get("X-HX-Token", "")
        if not hmac.compare_digest(tok.encode(), self.server.token.encode()):
            self._send(401, {"error": "bad token"})
            return False
        return True

    def _json_body(self) -> dict | None:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send(415, {"error": "application/json only"})
            return None
        if "Content-Length" not in self.headers:
            self._send(411, {"error": "Content-Length required"})
            return None
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._send(413, {"error": "body too large"})
            return None
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, {"error": "bad json"})
            return None
        if not isinstance(data, dict):
            self._send(400, {"error": "object expected"})
            return None
        return data

    def do_OPTIONS(self):
        self._send(405, {"error": "no CORS here"})

    def do_GET(self):
        if not self._gate():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/health":
            return self._send(200, {"ok": True})
        if u.path in ("/resume", "/files"):
            try:
                sid = check_session_name((q.get("session") or [""])[0])
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            if self.server.store.session(sid) is None:
                return self._send(404, {"error": "no such session"})
            if u.path == "/files":
                return self._send(200, {"ok": True, "url": self.server.files.url(sid)})
            with self.server.lock:
                if engine.at_limit(self.server.cfg, self.server.store, sid) or engine.stopped(self.server.store, sid):
                    engine.go_on(self.server.store, sid)           # the user takes the session up again: the count of steps starts anew
                text = context.resume_pack(self.server.store, sid, self.server.cfg.workspace(sid),
                                           self.server.cfg.context_tokens - self.server.cfg.reserve_output_tokens,
                                           max_code_lines=self.server.cfg.max_code_lines,
                                           browser=self.server.cfg.allow_browser, out_chars=self.server.cfg.blocks_out_chars)
            return self._send(200, {"ok": True, "text": text})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._gate():
            return
        data = self._json_body()
        if data is None:
            return
        try:
            sid = check_session_name(str(data.get("session", "")))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        cfg, store = self.server.cfg, self.server.store
        path = urlparse(self.path).path
        with self.server.lock:
            if path == "/session":
                engine.open_session(cfg, store, sid, str(data.get("goal") or "") or None, self.server.contract)
                return self._send(200, {"ok": True, "session": sid})
            if store.session(sid) is None:
                return self._send(404, {"error": "no such session; POST /session first"})
            if path == "/step":
                reply = data.get("reply")
                if not isinstance(reply, str) or not reply.strip():
                    return self._send(400, {"error": "reply text required"})
                if store.is_blocks(sid) and data.get("raw") is not True:
                    # files travel in the text itself: a reply read back from the page's markup would corrupt them silently
                    return self._send(409, {"error": "нужен точный текст, а кнопка Copy у ответа не нашлась: меню Tampermonkey, hx: copy page diagnostics"})
                out = engine.handle_reply(cfg, store, sid, reply, "bridge", again=data.get("again") is True)
                return self._send(200, {"ok": True, **out.to_dict()})
            if path == "/continue":
                engine.go_on(store, sid)
                return self._send(200, {"ok": True})
            if path == "/user":
                text = data.get("text")
                if not isinstance(text, str) or not text.strip():
                    return self._send(400, {"error": "text required"})
                engine.human_message(store, sid, text)
                return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


def serve(cfg: Config, store: Store, contract: str = "") -> None:
    srv = BridgeServer(cfg, store, contract=contract)
    host, port = srv.server_address[:2]
    print(f"hx {__version__} bridge on http://{host}:{port}  home={cfg.home}" + (f"  contract={contract} for new sessions" if contract else "") + ("  browser on" if cfg.allow_browser else ""))
    print(f"token file: {cfg.token_path}  (paste the token into the userscript once)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
