"""`hx web`: the agent of the contract rlm behind a chat page in the browser.

The page is hx-playground, one HTML file made for llama-server. This server gives it out and speaks as much of the protocol of llama-server as it needs:
/v1/models and a streamed /v1/chat/completions. Behind a "model" stands `api_loop.run` with its jail, its kernel and its check.

- One chat is one session. The page sends the whole chat each time and no name of it, so every answer begins with the name of the session and the number of
  the message, and the next request brings them back. The truth is the DB: of the chat sent only the words the session has not had yet are taken.
- The kernel lives on between the messages of a chat, for IDLE seconds. A page that sends `hx_detach` may go away
  and come back: the work goes on, POST /v1/chat/resume gives the answer again from its beginning, POST /stop is the stop button. For any other client the
  end of the connection is the stop.
- A cell and its output are code blocks whose info string has a second word: `python hx-ask`, then `text hx-ok` or `text hx-err`, one for each call and in
  the order of the calls. The page gathers them into rows of squares; for any other page they are plain code blocks.
- What the work on a message has made or changed in the workspace is attached to the end of the answer: links, and the images themselves in `delta.images`.
  This is for the user: the model is not told of it, and the images do not go to it.
- A file of the user comes by POST /upload and waits in HX_HOME/uploads; the message that names its id moves it into the workspace, and the words of the
  user end with its name there. Nothing that is there already is overwritten.
- 127.0.0.1 only; by another name (`web_public`, a tunnel) only with Cloudflare Access in front. The Host header is checked, everything but the page itself needs the token of the bridge as the API key. No CORS headers.
- The system prompt of the page is written into AGENTS.md of the workspace when the session is made, and not looked at later: from then on the file is what
  holds, and the user and the model may change it. The samplers of the page are not used: the contract has its own."""
from __future__ import annotations

import base64
import dataclasses
import hmac
import io
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import api_loop, cycles, engine, forget, rlm, versions
from .config import Config, NoKey, clean_key
from .files import FileServer, _ctype, _hidden, _size, key, let_in, read_inside
from .sandbox import ensure_venv
from .store import Store

MAX_BODY = 64 << 20                    # the page sends the whole chat
IDLE = 1800
KEPT = 8                                # sessions whose kernel has gone and whose last answer can still be read again
SHOWN = 4000                           # characters of the output of a cell in the chat; the model gets it in full
MARK = re.compile(r"`(web-[0-9a-f-]+) · (\d+)`")
HUMAN = ("goal", "goal_edit", "user")
LISTED, SEEN = 20, 20                   # attachments named in an answer, and images shown in it
MAX_IMAGE, MAX_ALL = 20 << 20, 40 << 20  # bytes of an image and of all in an answer; the page keeps a smaller copy of a big one
MAX_FILE = 1 << 30
ATTACHED = "[Приложены файлы, они в рабочей папке: "
MAX_AS_IS = 2 << 20                     # but not of these: gif, svg
CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data: blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"


def fence(text: str, lang: str) -> str:
    n = max([2, *(len(x) for x in re.findall(r"`+", text))]) + 1
    return f"\n\n{'`' * n}{lang}\n{text.rstrip()}\n{'`' * n}\n\n"


def short(text: str) -> str:
    return text if len(text) <= SHOWN else f"{text[:SHOWN // 2]}\n[… {len(text) - SHOWN} знаков не показано …]\n{text[-SHOWN // 2:]}"


def look(ws: Path) -> dict:
    """The files of a workspace as they are now: name -> (when changed, size). Links are left out"""
    out = {}
    for d, dirs, names in os.walk(ws):
        dirs[:] = [x for x in dirs if not _hidden(x)]
        for n in names:
            if not _hidden(n):
                p = os.path.join(d, n)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue                                   # it is gone already
                if stat.S_ISREG(st.st_mode):
                    out[os.path.relpath(p, ws).replace(os.sep, "/")] = st.st_mtime_ns, st.st_size
    return out


def image_kind(rel: str, data: bytes) -> str | None:
    kind = next((k for head, k in ((b"\x89PNG\r\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif")) if data.startswith(head)), None)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        kind = "webp"
    if kind is None and rel.lower().endswith(".svg") and b"<svg" in data[:4096]:
        kind = "svg+xml"
    return kind


def picture(ws: Path, rel: str) -> tuple[bytes, str] | None:
    """The bytes and kind of an image of the workspace, within the limits"""
    data = read_inside(ws, rel, MAX_IMAGE + 1)
    if data is None or len(data) > MAX_IMAGE:
        return None
    kind = image_kind(rel, data)
    if kind in ("gif", "svg+xml") and len(data) > MAX_AS_IS:
        return None
    return (data, kind) if kind else None


def thumb(data: bytes, kind: str) -> tuple[bytes, str] | None:
    """A small webp of an image, if Pillow is here; None means the full picture is sent as before"""
    if kind not in ("png", "jpeg", "webp"):
        return None
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA") or "transparency" in im.info:
            im = im.convert("RGBA")
        else:
            im = im.convert("RGB")
        im.thumbnail((320, 320), getattr(Image, "Resampling", Image).LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=80, method=4)
        out = buf.getvalue()
        return (out, "image/webp") if out else None
    except Exception:
        return None


def image(ws: Path, rel: str) -> str | None:
    """An image of the workspace as a data: address"""
    pic = picture(ws, rel)
    return f"data:image/{pic[1]};base64,{base64.b64encode(pic[0]).decode()}" if pic else None


def plain(name: str) -> str:
    """The name of an uploaded file as it may stand in a workspace: no folders, not hidden"""
    name = re.sub(r"[\x00-\x1f\x7f`]", "_", re.split(r"[/\\]", name)[-1]).strip().lstrip(".")
    stem, dot, end = name.rpartition(".")
    end = dot + end if stem and len(end) < 20 else ""
    return (name.removesuffix(end).encode()[:200].decode(errors="ignore") + end) or "file"


class Log:
    """What the work on one message has said. It is kept, so that a page that comes back can read it again; None is the end"""

    def __init__(self):
        self.items, self.new = [], threading.Condition()

    def put(self, x) -> None:
        with self.new:
            self.items.append(x)
            self.new.notify_all()

    def after(self, n: int, wait: float) -> list:
        with self.new:
            self.new.wait_for(lambda: len(self.items) > n, wait)
            return self.items[n:]


def joined(items: list) -> list:
    """The same with the words that follow one another in one piece"""
    out = []
    for x in items:
        k = next(iter(x)) if x and len(x) == 1 else ""
        if k in ("content", "reasoning_content") and out and out[-1] and list(out[-1]) == [k]:
            out[-1][k].append(x[k])
        else:
            out.append({k: [x[k]]} if k in ("content", "reasoning_content") else x)
    return [{k: "".join(v) if k in ("content", "reasoning_content") else v for k, v in x.items()} if x else x for x in out]


class Live:
    """A session at work: `api_loop.run` in a thread of its own, which waits for the next message where a terminal would ask the user"""

    def __init__(self, web, sid: str, provider: str, keys: bool, prepare):
        self.web, self.sid, self.provider = web, sid, provider
        self.inbox, self.out = queue.Queue(), Log()
        self.public = False                                    # the page was opened by its name in the tunnel
        self.keys, self.box = keys, None                      # can the page ask for the key of a model; where a key is waited for, if one is
        self.gbox, self.guard_id = None, ""                   # where the guard waits for the user's answer about a cell
        self.number, self.placed = 0, []                       # of the message at work: its number, and its files as they are named in the workspace
        self.stop, self.lock, self.closed, self.busy = threading.Event(), threading.Lock(), False, True
        self.unread = True                                     # no page has had the answer to its end
        self._quiet = threading.local()                        # a restore point runs unseen and is not stopped by Stop
        self.ws = web.cfg.workspace(sid)
        self.before = look(self.ws)                            # the files at the time of the message; None: they have been attached
        self.cycle_before = 0                                  # cycles up to here belong to earlier messages
        self.thread = threading.Thread(target=self._work, args=(prepare,), daemon=True)
        self.thread.start()

    def take(self, text: str) -> bool:
        """The next message; False: the thread has ended or is about to"""
        with self.lock:
            if self.closed or self.stop.is_set():
                return False
            self.busy, self.unread, self.out, self.before = True, True, Log(), look(self.ws)
            self.cycle_before = cycles.last_num(self.web.cfg, self.sid)
            self.inbox.put(text)
            return True

    def end(self, wait: float = 10) -> bool:
        self.stop.set()
        self.inbox.put("exit")
        self.thread.join(wait)
        return not self.thread.is_alive()

    def _emit(self, **delta) -> None:
        if self.stop.is_set():
            raise rlm.Stopped
        self.out.put(delta)

    def _attach(self) -> None:
        """What is new in the workspace since the message, each link at the version of this answer"""
        old, self.before = self.before, None
        if old is None:
            return
        done = cycles.latest_closed(self.store, self.sid) if getattr(self, "store", None) is not None else None
        if done is not None and done["num"] > self.cycle_before and done["snapshot_out"]:
            rev, versioned = done["snapshot_out"], cycles.changed(done)
        else:                                                   # no cycle (an error before the first request): the old way
            rev = versions.commit(self.web.cfg, self.sid, "answer")
            versioned = versions.files(self.web.cfg, self.sid, rev) if rev else set()
        now = look(self.ws)
        new = {r for r in now if now[r] != old.get(r)} | {p for p in versioned if p in now}
        new = sorted(new, key=lambda r: now[r][0])
        if not new:
            return
        last = self.store.conn.execute("SELECT id FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 1", (self.sid,)).fetchone() if getattr(self, "store", None) is not None else None
        turn_id = last[0] if last else None
        rows, shown, sent = [], 0, 0
        for r in new:
            if shown < SEEN and r.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")):
                pic = picture(self.ws, r)
                if pic:
                    data, kind = pic
                    made = thumb(data, kind)
                    body = made[0] if made else data
                    if sent + len(body) <= MAX_ALL:
                        url = f"data:{made[1] if made else 'image/' + kind};base64,{base64.b64encode(body).decode()}"
                        shown, sent = shown + 1, sent + len(body)
                        if made and turn_id is not None:
                            self.store.add_answer_image(self.sid, turn_id, r, rev or "", body, made[1], len(data))
                        self._emit(images=[{"type": "image_url", "image_url": {"url": url}, "name": r}])
            if len(rows) < LISTED:
                name = re.sub(r"([\\`*_\[\]<>~$|&])", r"\\\1", " ".join(r.split()))
                rows.append(f"- 📎 [{name}]({self.web.files.url(self.sid, self.public)}{quote(r)}" + (f"?rev={rev}" if rev and r in versioned else "") + f") · {_size(now[r][1])} · {'изменён' if r in old else 'новый'}")
        if len(new) > len(rows):
            rows.append(f"- и ещё {len(new) - len(rows)}: они по ссылке «файлы» в начале ответа")
        self._emit(content="\n\n---\n\n" + "\n".join(rows))

    def _work(self, prepare) -> None:
        store, cfg = None, dataclasses.replace(self.web.cfg, rlm_page=True)
        try:
            self.store = store = Store(cfg.db_path)
            prepare(store)
            self.cycle_before = cycles.last_num(cfg, self.sid)
            api_loop.run(cfg, store, self.sid, provider=self.provider, ask_human=self._ask, say=self._say, transport=self._transport,
                          stop=self.stop, ask_key=self._ask_key, restore_transport=self._restore_transport,
                          guard_transport=getattr(self.web, "guard_transport", None), ask_guard=self._ask_guard,
                          guard_level=lambda: self.web.guard_level_for(self.sid))
        except rlm.Stopped:
            pass
        except Exception as e:                                 # whatever it is, the page must hear of it
            try:
                self._attach()                                 # an error of the model's server does not undo the files
            except (OSError, rlm.Stopped):
                pass
            said = {401: "сервер не принял ключ", 402: "сервер просит оплату: похоже, на счёте кончились деньги", 403: "доступа нет: к этой модели или отсюда"}.get(getattr(e, "code", 0))
            self.out.put({"error": f"{said + chr(10) if said else ''}{type(e).__name__}: {e}"})
        finally:
            with self.lock:
                self.closed, self.busy = True, False
                self.out.put(None)
            if store is not None:
                store.close()

    def _ask_key(self, prov, bad) -> str:
        """The work stands until the page brings a key, one appears in its usual place, or the user stops it. Only hx asks, never the model"""
        if not self.keys:
            return ""                                          # an older page would wait for nothing
        box = queue.Queue()
        with self.lock:
            self.box, self.refused = box, bool(bad)
        try:
            self._emit(hx_key={"provider": self.provider, "model": prov.model, "host": urlparse(prov.base_url).hostname or "", "why": "rejected" if bad else "missing"})
            end = time.monotonic() + self.web.idle
            while time.monotonic() < end:
                if self.stop.is_set():
                    raise rlm.Stopped
                try:
                    key = box.get(timeout=0.5) or bad[-1]      # None: the same key again
                except queue.Empty:
                    try:
                        key = self.web.cfg.api_key(prov, bad)
                    except NoKey:
                        continue
                self._emit(hx_key=None)
                return key
            return ""
        finally:
            with self.lock:
                self.box = None

    def _ask_guard(self, info: dict) -> bool:
        """The guard's question: the page shows its own dialog; no page or a long wait means no, and the cell does not run."""
        box, asked = queue.Queue(), {**info, "id": info.get("id") or secrets.token_hex(6)}
        with self.lock:
            self.gbox, self.guard_id = box, asked["id"]
        try:
            self._emit(hx_guard=asked)
            end = time.monotonic() + self.web.idle
            while time.monotonic() < end:
                if self.stop.is_set():
                    raise rlm.Stopped
                try:
                    allow = box.get(timeout=0.5)
                except queue.Empty:
                    continue
                if self.stop.is_set():
                    raise rlm.Stopped
                self._emit(hx_guard=None)
                return bool(allow)
            if self.stop.is_set():
                raise rlm.Stopped
            self._emit(hx_guard=None)
            return False
        finally:
            with self.lock:
                self.gbox, self.guard_id = None, ""

    def _ask(self, prompt: str) -> str:
        if prompt.startswith("Задача закрыта"):
            self._emit(content="\n\n**Задача закрыта:** проверка прошла.")
        elif prompt.startswith(("Лимит", "Остановка")):
            self._emit(content=f"\n\n**{prompt.split('.')[0]}.** Напиши что-нибудь, и я продолжу.")
        self._attach()
        with self.lock:
            self.busy = False
            self.out.put(None)
        end = time.monotonic() + self.web.idle
        while True:
            try:
                text = self.inbox.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                with self.lock:
                    if not self.inbox.empty():
                        continue
                    self.closed = True
                    return "exit"
            if self.stop.is_set():
                raise rlm.Stopped
            return text

    def _say(self, text: str) -> None:
        if text.startswith(("[hx]", "\n[model]")) or not text.strip():
            return                                             # the reply has been streamed already
        if text.startswith("[ipython]\n"):
            last = self.store.last_assistant(self.sid)["id"]
            turns = [t for t in self.store.turns(self.sid) if t["id"] > last]
            for s in self.store.steps(self.sid):
                if s["assistant_turn_id"] == last:
                    said = [t["content"] for t in turns if t["id"] == s["observation_turn_id"]]
                    note = next((t for t in turns if t["id"] == s["observation_turn_id"] + 1 and t["role"] == "notice"), None)
                    self._emit(content=fence(short("\n".join(said + ([re.sub(r"\A<runtime_event[^>]*>\n|\n</runtime_event>\Z", "", note["content"])] if note else []))), "text hx-err" if s["exit_code"] else "text hx-ok"))
        elif text.strip():
            self._emit(content=fence(short(text), "text"))

    def _transport(self, url: str, headers: dict, body: dict, timeout: int) -> dict:
        """As api_loop.http_transport, but what comes is shown at once"""
        silent = bool(getattr(self._quiet, "on", False))
        stop = None if silent else self.stop
        body = {**body, "stream": True, "stream_options": {"include_usage": True}}
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        first, shown = [], []

        def show(delta: dict) -> None:
            if isinstance(delta.get("content"), list):
                text, thought = api_loop.pieces(delta["content"])
                delta = {"content": text, "reasoning": thought}
            for key, name in (("reasoning", "reasoning_content"), ("reasoning_content", "reasoning_content"), ("content", "content")):
                if isinstance(delta.get(key), str) and delta[key]:
                    first or first.append(time.monotonic())
                    shown.append(name)
                    if not silent:
                        self._emit(**{name: delta[key]})

        def lines(r):
            for raw in r:
                if stop is not None and stop.is_set():
                    raise rlm.Stopped
                if raw.startswith(b"data:") and raw[5:].strip() != b"[DONE]":
                    try:
                        for ch in (json.loads(raw[5:]).get("choices") or [])[:1]:
                            show(ch.get("delta") or {})
                    except ValueError:
                        pass                                   # from_stream says what is wrong with it
                yield raw
        with self.web.requests:
            if stop is not None and stop.is_set():
                raise rlm.Stopped
            with urllib.request.urlopen(req, timeout=timeout) as r:
                try:
                    if "event-stream" in r.headers.get("Content-Type", ""):
                        data = api_loop.from_stream(lines(r))
                    else:                                      # a server that does not stream
                        data = json.loads(r.read().decode("utf-8"))
                        show(data["choices"][0]["message"])
                except ConnectionError:
                    if shown and not silent:
                        self._emit(content="\n\n*Связь оборвалась, спрашиваю ещё раз.*\n\n")
                    raise
                data["_http"] = {"status": r.status, "headers": dict(r.headers)}
        if not silent:
            for c in data["choices"][0]["message"].get("tool_calls") or []:
                a, wrong = rlm._args(c["function"].get("arguments"))
                line = rlm.said(c["function"].get("arguments"))
                self._emit(content=fence(str(c["function"].get("arguments")) if wrong else a["code"], ("text" if wrong else "python") + " hx-ask" + (" " + line.replace("`", "'").replace("\\", "/")[:400] if line else "")))
        u = data.get("usage") or {}
        n, spent = int(u.get("completion_tokens") or 0), time.monotonic() - (first[0] if first else time.monotonic())
        if n and not silent:
            hit = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or u.get("cached_tokens") or 0)
            self._emit(timings={"cache_n": hit, "predicted_n": n, "predicted_ms": spent * 1000, "predicted_per_second": n / spent if spent > 0.05 else 0})
        return data

    def _restore_transport(self, url: str, headers: dict, body: dict, timeout: int) -> dict:
        """A restore point's own request: unseen on the page and not cancelled by the Stop of the answer."""
        self._quiet.on = True
        try:
            return self._transport(url, headers, body, timeout)
        finally:
            self._quiet.on = False


class Web(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg: Config, page: Path, port: int | None = None, provider: str | None = None, idle: float = IDLE):
        self.cfg, self.page, self.first, self.idle = cfg, Path(page).read_bytes(), provider, idle
        self.token, self.live, self.lock = cfg.bridge_token(), {}, threading.Lock()
        self.sending, self.swept = [], float("-inf")           # bundles on their way to a page; when the old ones were last looked for
        self.requests = threading.BoundedSemaphore(4)          # INTELLECT-4 for nothing: at most 4 requests at a time
        super().__init__(("127.0.0.1", cfg.web_port if port is None else port), Handler)
        p = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{p}", f"localhost:{p}"}
        self.public = cfg.web_public.strip().lower()
        if self.public and self.public == cfg.files_public.strip().lower():
            raise ValueError("web_public и files_public должны быть разными именами")
        self.uploads = cfg.home / "uploads"
        self.uploads.mkdir(parents=True, exist_ok=True)
        for p in self.uploads.iterdir():                       # sent by the page and never by the user
            if time.time() - p.stat().st_mtime > 86400:
                p.unlink()
        self.leaving = float("-inf")                           # until then no new message is taken: `hx up` is about to stop this server
        self.guard_transport = None
        self.guard_levels = {}                     # session -> the level chosen on the page; missing: the config's guard level
        self.files = FileServer(cfg, self.token, 0 if port == 0 else p + 1)

    def guard_level_for(self, sid: str | None = None) -> str:
        from . import guard as guard_mod
        level = self.guard_levels.get(sid) if sid else None
        return guard_mod.normalize_level(level if level is not None else self.cfg.guard)

    def server_close(self):
        super().server_close()
        with self.lock:
            live, self.live = list(self.live.values()), {}
        for x in live:
            x.stop.set()
        for x in live:
            x.end()
        self.files.shutdown()
        self.files.server_close()

    def providers(self, locked: bool = False) -> list[str]:
        """Those that can be used now: there is a key, and a budget if they cost money. `locked`: those that want only a key"""
        out = []
        for name in dict.fromkeys([self.first or self.cfg.provider, *self.cfg.providers]):
            try:
                prov = self.cfg.provider_cfg(name)
                try:
                    self.cfg.api_key(prov)
                    there = True
                except NoKey:
                    there = False
                if there != locked:
                    out.append(name)
            except (RuntimeError, KeyError, OSError):
                pass
        return out

    def bundle(self, p: Path) -> dict:
        return {"name": p.name, "path": f"/bundle/{key(self.token, 'bundle/' + p.name)}/{p.name}", "left": forget.left(p), "size": p.stat().st_size, "got": forget.mark(p).exists()}

    def remove(self, p: Path) -> bool:
        """Not while it is being downloaded"""
        for _ in range(20):                                    # the last piece may just have gone
            if p.name not in self.sending:
                forget.remove(p)
                return True
            time.sleep(0.1)
        return False

    def service_actions(self):
        """Called by serve_forever twice a second"""
        if time.monotonic() - self.swept > 60:
            self.swept = time.monotonic()
            forget.expire(self.cfg, self.sending)

    def leave(self) -> dict:
        """May this server stop now? Yes when no answer is written and each has reached its page (one that nobody reads is waited for
        as long as its kernel lives). The variables of the kernels go, the model is told of it. After a yes it takes no message for a minute"""
        from . import restore
        with self.lock:
            busy = sum(x.busy for x in self.live.values())
            unread = sum(x.unread and not x.closed and not x.busy for x in self.live.values())
            ok = not (busy or unread or self.sending) and restore.wait(0)
            if ok:
                self.leaving = time.monotonic() + 60
            return {"leave": ok, "busy": busy, "unread": unread}

    def forget(self, sids: list, chat) -> Path:
        """Deletes the sessions of a chat -> the bundle they are in now. While it goes on, no message is taken"""
        with self.lock:
            for sid in sids:
                live = self.live.get(sid)
                if live is not None:
                    if not live.end():
                        raise RuntimeError("агент ещё останавливается")
                    del self.live[sid]
            return forget.forget(self.cfg, sids, chat)

    def model_id(self, name: str) -> str:
        return f"{name}/{self.cfg.provider_cfg(name).model}"

    def place(self, sid: str, files: list, placed: list) -> str:
        """Moves uploaded files into the workspace -> what the model is told of them"""
        ws, there = self.cfg.workspace(sid), []
        for fid, name in files:
            p = self.uploads / fid
            if not re.fullmatch(r"[0-9a-f]{32}", fid) or not p.is_file():
                raise ValueError(f"файла {name} на сервере уже нет: приложи его ещё раз")
            there.append((p, plain(name)))
        ws.mkdir(parents=True, exist_ok=True)
        said = []
        for p, name in there:
            stem, dot, end = name.rpartition(".")
            stem, end = (stem, dot + end) if stem else (name, "")
            n, to = 1, ws / name
            while os.path.lexists(to):                         # a link of the model counts too
                n += 1
                to = ws / f"{stem} ({n}){end}"
            size = p.stat().st_size
            shutil.move(p, to)
            placed.append({"id": p.name, "name": to.name})
            said.append(f"`{to.name}` ({_size(size)})")
        return ATTACHED + ", ".join(said) + "]" if said else ""

    def first_words(self, sid: str, system: str) -> None:
        """The system prompt of the page begins AGENTS.md of a new workspace; an AGENTS.md the user has attached goes after it"""
        if system.strip():
            f = self.cfg.workspace(sid) / rlm.RULES
            own = f.read_bytes() if f.is_file() else b""
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(system.strip().encode("utf-8", "replace") + b"\n" + (b"\n" + own if own else b""))

    def turn(self, provider: str, messages: list, public: bool = False, keys: bool = False, hint_session: str | None = None, guard: str | None = None) -> tuple[Live, str, int]:
        """The session a chat belongs to, at work on the new words of the user"""
        sid, done, new, files, system = None, 0, [], [], ""
        for m in messages:
            content = m.get("content")
            text = content if isinstance(content, str) else "\n\n".join(p.get("text") or "" for p in content or [] if p.get("type") == "text")
            mark = MARK.match(text) if m.get("role") == "assistant" else None
            if m.get("role") == "system":
                system = text
            elif mark:
                sid, done, new, files = mark[1], int(mark[2]), [], []
            elif m.get("role") == "assistant":
                new, files = [], []                            # another model of the page has answered these words, its "Эхо" for one
            elif m.get("role") == "user":
                if not isinstance(content, str) and any(p.get("type") not in ("text", "file") for p in content or []):
                    raise ValueError("картинки агент не принимает")
                new.append(text)
                files += [(str(p["file"].get("file_id")), str(p["file"].get("filename"))) for p in content if p.get("type") == "file"] if isinstance(content, list) else []
        text = "\n\n".join(x for x in new if x.strip()).strip()
        if not text and not files:
            raise ValueError("пустое сообщение")
        with self.lock:
            if time.monotonic() < self.leaving:
                raise ValueError("hx обновляется, повтори через минуту")
            placed = []
            for k in [k for k, x in self.live.items() if x.closed][:-KEPT]:
                del self.live[k]                               # their answers are in the chat of the page
            if hint_session:                                  # the page's own session wins over a mark inherited by a fork
                st = Store(self.cfg.db_path)
                try:
                    row = st.session(hint_session)
                finally:
                    st.close()
                if row is not None and row["contract"] == "rlm":
                    sid = hint_session
            if sid is None:
                sid = f"web-{time.strftime('%m%d')}-{secrets.token_hex(3)}"
                if guard is not None:
                    self.guard_levels[sid] = guard
                text = "\n\n".join(x for x in (text, self.place(sid, files, placed)) if x)
                self.first_words(sid, system)
                self.live[sid] = live = Live(self, sid, provider, keys, lambda s: engine.open_session(self.cfg, s, sid, text, "rlm"))
                live.number, live.placed, live.public = 1, placed, public
                return live, sid, 1
            store = Store(self.cfg.db_path)
            try:
                row = store.session(sid)
                if row is None or row["contract"] != "rlm":
                    raise ValueError(f"сессии {sid} нет в базе этого hx: начни новый чат")
                had = [t["content"] for t in store.turns(sid) if t["role"] in HUMAN]
            finally:
                store.close()
            again = len(had) > done and re.sub(r"(^|\n\n)" + re.escape(ATTACHED) + r".*\]\Z", "", had[-1].strip()) == text      # "Повторить": the session has these words already
            if guard is not None:
                self.guard_levels[sid] = guard
            live = self.live.get(sid)
            if live is not None and live.busy and not live.stop.is_set():
                raise ValueError("эта сессия ещё работает над прошлым сообщением")
            if not again:
                text = "\n\n".join(x for x in (text, self.place(sid, files, placed)) if x)
            if live is not None:
                live.keys = keys
            if live is None or live.provider != provider or not live.take("" if again else text):
                if live is not None and not live.end():
                    raise ValueError("прошлая работа ещё останавливается, повтори через несколько секунд")
                self.live[sid] = live = Live(self, sid, provider, keys, (lambda s: engine.go_on(s, sid)) if again else (lambda s: engine.human_message(s, sid, text)))
            live.number, live.placed, live.public = done + 1, placed, public
            return live, sid, done + 1


class Handler(BaseHTTPRequestHandler):
    server: Web
    server_version = "hx-web"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, data: bytes, kind: str, **more) -> None:
        self.send_response(code)
        for k, v in {"Content-Type": kind, "Content-Length": str(len(data)), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", **more}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _no(self, code: int, text: str) -> None:
        self._json(code, {"error": {"message": text, "code": code}})

    def _gate(self, key: bool = True) -> bool:
        why = let_in(self.headers, self.server.allowed_hosts, self.server.public)
        if why:
            self._no(421, why)
        elif key and not hmac.compare_digest(self.headers.get("Authorization", "").encode(), b"Bearer " + self.server.token.encode()):
            self._no(401, "нужен токен hx: python3 -m hx token")
        else:
            return True
        return False

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._gate(key=path != "/" and not path.startswith("/bundle/")):
            return
        if path.startswith("/bundle/"):
            return self._bundle(path.split("/")[2:])
        if path.startswith("/image/"):
            return self._image(path)
        if path == "/":
            return self._send(200, self.server.page, "text/html; charset=utf-8", **{"Content-Security-Policy": CSP})
        if path == "/v1/models":
            return self._json(200, {"object": "list", "data": [{"id": self.server.model_id(n), "object": "model", "architecture": {"input_modalities": ["text", "file"]}, "status": {"value": "loaded"}} for n in self.server.providers()],
                                    "hx_locked": [self.server.model_id(n) for n in self.server.providers(locked=True)]})      # a key is all they want: a page that sends hx_keys can offer them
        if path == "/props":
            return self._json(200, {"default_generation_settings": {"params": {}}})
        if path == "/guard-level":
            from . import guard as guard_mod
            sid = (parse_qs(urlparse(self.path).query).get("session") or [""])[0] or None
            return self._json(200, {"level": self.server.guard_level_for(sid), "levels": list(guard_mod.LEVEL_NAMES), "key": guard_mod.key_there(self.server.cfg)})
        if path == "/cycles":
            return self._cycles()
        if path == "/sessions":
            return self._sessions()
        self._no(404, "not found")

    def _image(self, path: str) -> None:
        """A picture of an answer: the original by its key and ?rev, or the stored thumbnail when the original is gone"""
        parts = path.split("/")[2:]
        if len(parts) < 3 or not hmac.compare_digest(parts[0], key(self.server.token, parts[1])):
            return self._no(404, "not found")
        sid = parts[1]
        rel = "/".join(unquote(x) for x in parts[2:])
        if not rel or any(x in ("", ".", "..") or "\\" in x or ":" in x or "\x00" in x or _hidden(x) for x in rel.split("/")):
            return self._no(404, "not found")
        rev = (parse_qs(urlparse(self.path).query).get("rev") or [""])[0]
        data, kind = None, ""
        if rev:
            old = versions.show(self.server.cfg, sid, rev, rel)
            if old is not None:
                data, kind = old, _ctype(rel, old)
        else:
            got = read_inside(self.server.cfg.workspace(sid).resolve(), rel, MAX_IMAGE + 1)
            if got is not None and len(got) <= MAX_IMAGE:
                data, kind = got, _ctype(rel, got)
        if data is not None:
            return self._send(200, data, kind, **{"X-Hx-Image": "original"})
        store = Store(self.server.cfg.db_path)
        try:
            row = store.answer_image(sid, rel, rev)
        finally:
            store.close()
        if row is None:
            return self._no(404, "картинка недоступна")
        return self._send(200, bytes(row["thumb"]), row["thumb_type"] or "image/webp", **{"X-Hx-Image": "thumbnail"})

    def _sessions(self) -> None:
        ids = [x for x in (parse_qs(urlparse(self.path).query).get("ids") or [""])[0].split(",") if x]
        store = Store(self.server.cfg.db_path)
        try:
            out = []
            for sid in ids:
                row = store.session(sid)
                if row is not None:
                    out.append({"id": row["id"], "parent": row["parent_id"], "cycle": row["fork_cycle"], "created_at": row["created_at"]})
            return self._json(200, {"sessions": out})
        finally:
            store.close()

    def _cycles(self) -> None:
        from . import rollback
        sid = (parse_qs(urlparse(self.path).query).get("session") or [""])[0]
        store = Store(self.server.cfg.db_path)
        try:
            if not sid or store.session(sid) is None:
                return self._no(404, f"нет сессии {sid!r}")
            live = self.server.live.get(sid)
            row = store.session(sid)
            return self._json(200, {"session": sid, "cycles": cycles.for_page(store, sid),
                                     "undo": rollback.undo_info(self.server.cfg, sid),
                                     "parent": row["parent_id"], "fork_cycle": row["fork_cycle"],
                                     "live": bool(live is not None and not live.closed),
                                     "busy": bool(live is not None and live.busy)})
        finally:
            store.close()

    def _feedback(self, data: dict) -> None:
        from . import feedback
        asked = str(data.get("id") or "")
        if not asked:
            return self._no(400, "нужен id сообщения")
        rec = feedback.add(self.server.cfg, str(data.get("session") or ""), asked,
                            str(data.get("message") or ""), str(data.get("answer") or ""))
        return self._json(200, {"ok": True, "record": rec})

    def _fork(self, data: dict) -> None:
        from . import cycles, fork
        sid = str(data.get("session") or "")
        raw, message = data.get("cycle"), data.get("message")
        num = None
        if raw not in (None, "", "last", "all"):
            try:
                num = int(raw)
            except (TypeError, ValueError):
                return self._no(400, "номер цикла должен быть числом")
        dry, allow = data.get("dry_run") is True, data.get("allow_warnings") is True
        store = Store(self.server.cfg.db_path)
        try:
            if store.session(sid) is None:
                return self._no(404, f"нет сессии {sid!r}")
            if message not in (None, ""):
                parsed = cycles.parse_message_id(message)
                if parsed is None:
                    return self._no(400, "нужен номер сообщения или id вида '<session> · <N>'")
                msid, mnum = parsed
                if msid and msid != sid:
                    return self._no(400, f"это id другого чата ({msid})")
                try:
                    num = cycles.before_message(store, sid, mnum)
                except ValueError:
                    return self._no(400, "такого сообщения нет в истории чата")
            p = fork.plan(self.server.cfg, store, sid, num)
            public = self.headers.get("Host", "").lower() == self.server.public
            if dry:
                ans = fork.public(p, True)
                ans["files_url"] = self.server.files.url(ans["session"], public)
                return self._json(200, ans)
            if p["not_brought"] and not allow:
                return self._json(409, {"error": {"message": "не всё можно перенести: " + "; ".join(f"{r} ({why})" for r, why in p["not_brought"]), "code": 409},
                                         "not_brought": p["not_brought"], "lines": fork.public(p, True)["lines"]})
            made = fork.create(self.server.cfg, store, sid, num, allow_warnings=allow, planned=p)
            guard_levels = getattr(self.server, "guard_levels", None)
            parent_guard = guard_levels.get(sid) if guard_levels is not None else None
            if parent_guard is not None:
                guard_levels[made["session"]] = parent_guard
            ans = fork.public(p, False, made)
            ans["files_url"] = self.server.files.url(made["session"], public)
            return self._json(200, ans)
        except fork.ForkError as e:
            return self._no(400, fork.error_ru(e))
        finally:
            store.close()

    def _rollback(self, data: dict) -> None:
        from . import cycles, rollback
        sid = str(data.get("session") or "")
        message = data.get("message")
        num = None
        if message in (None, ""):
            try:
                num = int(data.get("cycle"))
            except (TypeError, ValueError):
                return self._no(400, "нужен номер цикла")
        dry = data.get("dry_run") is True
        live = self.server.live.get(sid)
        if live is not None and live.busy and not live.stop.is_set():
            return self._no(409, "эта сессия ещё пишет ответ; дождитесь конца ответа или остановите его")
        store = Store(self.server.cfg.db_path)
        try:
            if store.session(sid) is None:
                return self._no(404, f"нет сессии {sid!r}")
            if message not in (None, ""):
                parsed = cycles.parse_message_id(message)
                if parsed is None:
                    return self._no(400, "нужен номер сообщения или id вида '<session> · <N>'")
                msid, mnum = parsed
                if msid and msid != sid:
                    return self._no(400, f"это id другого чата ({msid})")
                try:
                    num = cycles.before_message(store, sid, mnum)
                except ValueError:
                    return self._no(400, "такого сообщения нет в истории чата")
            if live is None:
                pid = rollback.live_owner(self.server.cfg, sid)
                if pid is not None:
                    return self._no(409, f"сессия ещё работает в процессе {pid}; остановите её и повторите")
            p = rollback.plan(self.server.cfg, store, sid, num)       # read-only: says no before anything is touched
            if dry:
                return self._json(200, rollback.public(p, True))
            with self.server.lock:
                live = self.server.live.get(sid)
                if live is not None:
                    if live.busy and not live.stop.is_set():
                        return self._no(409, "эта сессия ещё пишет ответ; дождитесь конца ответа или остановите его")
                    if not live.end(10):
                        return self._no(409, "прошлая работа ещё останавливается, повторите через несколько секунд")
                    self.server.live.pop(sid, None)
            pid = rollback.live_owner(self.server.cfg, sid)
            if pid is not None:
                return self._no(409, f"сессия ещё работает в процессе {pid}; остановите её и повторите")
            done = rollback.rollback(self.server.cfg, store, sid, num, dry_run=False, out=lambda x: None)
            return self._json(200, rollback.public(done, False))
        except rollback.RollbackError as e:
            return self._no(400, rollback.error_ru(e))
        finally:
            store.close()

    def _rollback_undo(self, data: dict) -> None:
        from . import rollback
        sid = str(data.get("session") or "")
        dry = data.get("dry_run") is True
        live = self.server.live.get(sid)
        if live is not None and live.busy and not live.stop.is_set():
            return self._no(409, "эта сессия ещё пишет ответ; дождитесь конца ответа или остановите его")
        store = Store(self.server.cfg.db_path)
        try:
            if store.session(sid) is None:
                return self._no(404, f"нет сессии {sid!r}")
            if live is None and not dry:
                pid = rollback.live_owner(self.server.cfg, sid)
                if pid is not None:
                    return self._no(409, f"сессия ещё работает в процессе {pid}; остановите её и повторите")
            p = rollback.undo(self.server.cfg, store, sid, data.get("id"), dry_run=dry, out=lambda x: None)
            return self._json(200, rollback.public_undo(p, dry))
        except rollback.RollbackError as e:
            return self._no(400, rollback.error_ru(e))
        finally:
            store.close()

    def _bundle(self, at: list) -> None:
        """The address is the key, as with the files: the browser itself downloads, and can't send the token"""
        p = forget.bundle(self.server.cfg, at[1]) if len(at) == 2 and hmac.compare_digest(at[0].encode(), key(self.server.token, "bundle/" + at[1]).encode()) else None
        if p is None:
            return self._no(404, "not found")
        try:
            f = open(p, "rb")
        except OSError:
            return self._no(404, "not found")
        with f:
            self.server.sending.append(p.name)                 # before the first byte: a page that has a byte already must find it waiting
            try:
                self.send_response(200)
                for k, v in {"Content-Type": "application/zip", "Content-Length": str(os.fstat(f.fileno()).st_size), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                             "Content-Disposition": f'attachment; filename="{p.name}"'}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.connection.settimeout(60)                 # one that has fallen silent must not hold the bundle for ever
                shutil.copyfileobj(f, self.wfile, 1 << 18)
            except OSError:
                pass
            finally:
                self.server.sending.remove(p.name)

    def do_POST(self):
        if not self._gate():
            return
        if urlparse(self.path).path == "/upload":
            return self._upload()
        path = urlparse(self.path).path
        if path not in ("/v1/chat/completions", "/v1/chat/resume", "/stop", "/key", "/guard", "/guard-level", "/guard-key", "/forget", "/bundle", "/rollback", "/rollback/undo", "/fork", "/feedback", "/leave"):
            return self._no(404, "not found")
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self._no(415, "application/json only")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._no(411, "Content-Length required")
        if not 0 <= n <= MAX_BODY:
            return self._no(413, "body too large")
        public = self.headers.get("Host", "").lower() == self.server.public
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            chosen_guard = None
            if path in ("/v1/chat/completions", "/v1/chat/resume") and isinstance(data, dict) and "guard" in data:
                from . import guard as guard_mod
                try:
                    chosen_guard = guard_mod.normalize_level(data.get("guard"))
                except ValueError as e:
                    return self._no(400, str(e))
            if path == "/guard-level":
                from . import guard as guard_mod
                if not isinstance(data, dict) or not data.get("session"):
                    return self._no(400, "session required")
                try:
                    level = guard_mod.normalize_level(data.get("level"))
                except ValueError as e:
                    return self._no(400, str(e))
                self.server.guard_levels[str(data["session"])] = level
                return self._json(200, {"level": level})
            if path == "/leave":
                return self._no(403, "только с этой машины") if public else self._json(200, self.server.leave())
            if path == "/guard-key":
                from . import guard as guard_mod
                bad = guard_mod.take_key(self.server.cfg, data.get("key"), self.server.guard_transport)
                return self._no(400, bad) if bad else self._json(200, {"key": True})
            if path == "/feedback":
                return self._feedback(data)
            if path == "/fork":
                return self._fork(data)
            if path == "/rollback":
                return self._rollback(data)
            if path == "/rollback/undo":
                return self._rollback_undo(data)
            if path == "/forget":
                return self._json(200, self.server.bundle(self.server.forget(data["sessions"], data["chat"])))
            if path == "/bundle":
                p = forget.bundle(self.server.cfg, data["name"])
                if p is None:
                    return self._no(404, "этих данных уже нет")
                if "received" in data:                         # the page has counted what has come to it: what was sent proves nothing, a tunnel takes it all at once
                    if data["received"] != forget.digest(p):
                        return self._no(409, "дошло не всё")
                    forget.mark(p).touch(0o600)
                if data.get("delete") is not True:
                    return self._json(200, self.server.bundle(p))
                if not forget.mark(p).exists() and data.get("refused") is not True:
                    return self._no(409, "данные не скачаны")
                if not self.server.remove(p):
                    return self._no(409, "данные ещё скачиваются")
                return self._json(200, {})
            if path != "/v1/chat/completions":
                with self.server.lock:
                    live = self.server.live.get(str(data["session"]))
                    if live is None or live.number != data["number"]:
                        return self._no(404, "этого ответа в памяти hx web уже нет: его перезапускали, или прошло много времени")
                    if path == "/key":
                        key = None if data.get("again") is True else clean_key(data["key"])
                        with live.lock:
                            if live.box is None:
                                return self._no(409, "ключ сейчас не ждут")
                            if key is None and not live.refused:
                                return self._no(400, "ключа ещё нет")
                            live.box.put(key)
                        return self._json(200, {})
                    if path == "/guard":
                        with live.lock:
                            box = live.gbox
                            if box is None:
                                return self._no(409, "сейчас не спрашивают о коде")
                            if data.get("id") not in (None, "") and str(data.get("id")) != str(getattr(live, "guard_id", "")):
                                return self._no(409, "этот вопрос уже не ждёт ответа")
                            live.gbox = None                 # one answer is for one cell
                            box.put(data.get("allow") is True)
                        return self._json(200, {})
                    if path == "/stop":
                        live.stop.set()
                        return self._json(200, {})
                    if path == "/v1/chat/resume" and chosen_guard is not None:
                        self.server.guard_levels[live.sid] = chosen_guard
                live.public = public
                return self._answer(live, live.sid, live.number, True, True)
            name = str(data.get("model") or "").split("/")[0]
            keys = data.get("hx_keys") is True
            if name not in self.server.providers() and not (keys and name in self.server.providers(locked=True)):
                raise ValueError(f"нет модели {name!r}, для которой есть ключ")
            messages = data["messages"]
            if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
                raise ValueError("messages must be a list of objects")
            live, sid, number = self.server.turn(name, messages, public, keys, data.get("hx_session"), chosen_guard)  # the page's level goes with the message, so a restarted hx web cannot forget it
        except (ValueError, KeyError, AttributeError, TypeError) as e:
            return self._no(400, str(e))
        except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as e:
            if path not in ("/forget", "/bundle"):
                raise
            return self._no(500, f"не удалено: {e}")
        self._answer(live, sid, number, data.get("hx_detach") is True)

    def _answer(self, live: Live, sid: str, number: int, detach: bool, again: bool = False) -> None:
        out, n, files = live.out, 0, self.server.files
        mine, other = files.url(sid, live.public), files.url(sid, not live.public)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._event({"content": f"`{sid} · {number}` [файлы]({mine})\n\n", **({"placed": live.placed} if live.placed else {})})
            if again:
                old = out.after(0, 0)
                n = len(old)
                if self._events([{**x, "content": x["content"].replace(other, mine)} if x and "content" in x else x for x in joined(old)], {"caught_up": True}):
                    live.unread = live.unread and live.out is not out
                    return
            while True:
                new = out.after(n, 1)
                n += len(new)
                if not new:
                    self.wfile.write(b": still at work\n\n")   # a closed page is noticed only by writing to it
                    self.wfile.flush()
                    continue
                if self._events(new):
                    live.unread = live.unread and live.out is not out
                    return
        except OSError:
            if not detach:
                live.stop.set()

    def _events(self, items: list, then: dict | None = None) -> bool:
        """True: that was the end of the answer"""
        end = any(x is None or "error" in x for x in items)
        for x in [*items[:-1], then, items[-1]] if end and then else [*items, *([then] if then else [])]:
            if x is None:
                self._event({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                self._event(x)
        return end

    def _upload(self) -> None:
        if self.headers.get("Content-Type", "") != "application/octet-stream":      # not what a form of another site can send
            return self._no(415, "application/octet-stream only")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._no(411, "Content-Length required")
        if not 0 <= n <= MAX_FILE:
            return self._no(413, f"файл больше {_size(MAX_FILE)}")
        if shutil.disk_usage(self.server.uploads).free < n + (200 << 20):
            return self._no(507, "на диске нет места")
        fid = secrets.token_hex(16)
        part = self.server.uploads / (fid + ".part")
        try:
            with open(part, "xb") as f:
                left = n
                while left:
                    data = self.rfile.read(min(left, 1 << 20))
                    if not data:
                        return                                 # the page has gone or the user took the file back
                    f.write(data)
                    left -= len(data)
            part.rename(self.server.uploads / fid)
        except OSError as e:
            return self._no(500, str(e))
        finally:
            part.unlink(missing_ok=True)
        self._json(200, {"id": fid, "size": n})

    def _event(self, x: dict, finish: str | None = None) -> None:
        if "error" in x:
            d = {"error": {"message": x["error"]}}
        else:
            d = {"choices": [{"index": 0, "delta": {k: v for k, v in x.items() if k != "timings"}, "finish_reason": finish}], **({"timings": x["timings"]} if "timings" in x else {})}
        self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n\n")
        self.wfile.flush()


def first_rules(cfg: Config) -> bool:
    """The first start puts agents_default.md in HX_HOME/AGENTS.md, to be edited there; it holds without the file too (rlm.rules). What is there stays, an empty file too: that is how it is switched off"""
    try:
        with open(cfg.home / rlm.RULES, "x", encoding="utf-8") as f:
            f.write(rlm.DEFAULT_RULES.read_text(encoding="utf-8"))
        return True
    except FileExistsError:
        return False


PACKAGES = "packages.txt"
_MISSING = """import sys
from importlib.metadata import distribution, PackageNotFoundError
from pip._vendor.packaging.requirements import Requirement, InvalidRequirement
for line in sys.stdin.buffer.read().decode("utf-8", "replace").splitlines():
    line = line.split(" #")[0].strip()
    if not line or line[0] == "#": continue
    try: r = Requirement(line)
    except InvalidRequirement: print("?" + ascii(line)); continue
    if r.marker and not r.marker.evaluate(): continue
    try: distribution(r.name)
    except PackageNotFoundError: print("+" + line)
"""


def packages(cfg: Config, say=print) -> list[str]:
    """What HX_HOME/packages.txt names and the environment has not is installed; returns what was missing. The first start copies the list of the repo there.
    A package that is there in another version stays: the user may have put it by hand. No network or a bad name: said, and hx web starts all the same"""
    own = cfg.home / PACKAGES
    if not own.exists():
        own.write_text((Path(__file__).parents[1] / PACKAGES).read_text(encoding="utf-8"), encoding="utf-8")
        say(f"Список пакетов для модели записан в {own}: допиши строку, и пакет встанет при следующем старте, пустой файл это выключает")
    text = own.read_bytes()
    if cfg.python or not text.strip():
        return []
    try:
        exe = str(ensure_venv(cfg.home, "env"))
        r = subprocess.run([exe, "-I", "-c", _MISSING], input=text, capture_output=True, timeout=60)
        if r.returncode:
            raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-300:])
        lines = r.stdout.decode("utf-8", "replace").splitlines()
        for x in lines:
            if x[0] == "?":
                say(f"[hx] не понял строку в {own}: {x[1:]}")
        need = [x[1:] for x in lines if x[0] == "+"]
        if need:
            say(f"Ставлю недостающие пакеты: {', '.join(need)}")
            if subprocess.run([exe, "-I", "-m", "pip", "install", "--disable-pip-version-check", "--", *need]).returncode:
                say("[hx] пакеты не встали, причина выше. Работаю без них, попробую при следующем старте")
        return need
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        say(f"[hx] пакеты не проверены: {e}")
        return []


def serve(cfg: Config, page: Path, port: int | None = None, provider: str | None = None) -> int:
    if not Path(page).is_file():
        print(f"[hx] нет страницы {page}. Скачай её: git clone https://github.com/vovach777/hx-playground ~/hx-playground, или дай путь: --page")
        return 2
    web = Web(cfg, page, port, provider)
    if first_rules(cfg):
        print(f"Правила для модели записаны в {cfg.home / rlm.RULES}: правь как хочешь, пустой файл их выключает")
    packages(cfg)
    versions.warn(print)
    names = web.providers()
    print(f"hx web: http://localhost:{web.server_address[1]}   модели: {', '.join(names) or 'нет ни одного ключа'}")
    if web.public:
        print(f"В туннеле: https://{web.public} -> http://localhost:{web.server_address[1]}, "
              + (f"файлы https://{web.files.public} -> http://localhost:{web.files.server_address[1]}" if web.files.public else "имя для файлов не задано (files_public), ссылки на них откроются только здесь"))
    print("API-ключ для настроек страницы печатает: python3 -m hx token   Остановить: Ctrl+C")
    try:
        web.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        web.server_close()
    return 0
