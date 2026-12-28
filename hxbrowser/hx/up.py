"""`hx up`: runs `hx web` and keeps it, and the page, at the newest commit of the branches they are on.

A new commit is first tried aside: its own copy, an empty home, another port. Then the server is asked to leave: it agrees as soon as no answer is written
and the pages have got theirs, and takes no message after that. The variables of the kernels are lost, the files are not. The DB is copied, the branches move forward, this program starts again from
the new code and waits for the page. If it does not come, both branches go back and the commit is not tried again.
Only fast-forward of a clean tree on a branch with an upstream; anything else is said and left alone. Whoever can push to that branch runs code here."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from .config import Config

ROOT = Path(__file__).resolve().parents[1]
EVERY = int(os.environ.get("HX_UP_EVERY") or 300)            # seconds between looks at GitHub
ASK = min(3, EVERY)                     # and between questions whether the server can leave
START = 900                             # the first start after an update may install packages
COPIES = 2                              # of the DB, from before the updates


def say(text: str) -> None:
    print(f"[up {time.strftime('%H:%M')}] {text}", flush=True)


class Repo:
    def __init__(self, at: Path, name: str):
        self.at, self.name = at, name

    def git(self, *args: str, timeout: int = 60) -> str:
        r = subprocess.run(["git", "-C", str(self.at), *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"git {args[0]}: {r.returncode}")
        return r.stdout.strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def newer(self) -> str | None:
        """The commit to go to, None: there is nothing new. RuntimeError: why it cannot be known or done"""
        branch = self.git("symbolic-ref", "--short", "HEAD")
        remote = self.git("config", f"branch.{branch}.remote")
        self.git("fetch", "-q", remote, timeout=120)
        head, new = self.head(), self.git("rev-parse", "@{u}")
        if head == new or self.git("merge-base", head, new) == new:
            return None
        if self.git("status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError("есть незакоммиченные правки, не трогаю")
        if self.git("merge-base", head, new) != head:
            raise RuntimeError(f"ветка {branch} разошлась с GitHub, не трогаю")
        return new

    def export(self, commit: str, to: Path) -> None:
        to.mkdir(parents=True)
        tar = to.with_suffix(".tar")
        self.git("archive", "-o", str(tar), commit)
        subprocess.run(["tar", "-xf", str(tar), "-C", str(to)], check=True)
        tar.unlink()


def _child() -> None:
    ctypes.CDLL(None).prctl(1, signal.SIGINT)                  # PR_SET_PDEATHSIG: the server does not outlive this program
    signal.signal(signal.SIGINT, signal.default_int_handler)


def _get(port: int, timeout: float = 3) -> bytes | None:
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/", timeout=timeout) as r:
            return r.read()
    except (OSError, urllib.error.URLError):
        return None


def _stop(p: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGINT, 40), (signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        if p.poll() is not None:
            return
        p.send_signal(sig)
        try:
            p.wait(wait)
        except subprocess.TimeoutExpired:
            pass


def _ports() -> int:
    """A free port whose neighbour is free too: the files take the next one"""
    for _ in range(50):
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            p = a.getsockname()[1]
            try:
                b.bind(("127.0.0.1", p + 1))
                return p
            except (OSError, OverflowError):
                pass
    raise RuntimeError("нет свободных портов")


class Up:
    def __init__(self, cfg: Config, args: list[str]):
        self.cfg, self.args = cfg, args
        os.environ["HX_HOME"] = str(cfg.home)                  # for the server, and for this program started again
        self.port = int(self._arg("--port") or cfg.web_port)
        self.page = Path(self._arg("--page") or cfg.web_page).expanduser().resolve()
        self.repos = [Repo(ROOT, "hx")]
        try:
            top = Path(Repo(self.page.parent, "").git("rev-parse", "--show-toplevel")).resolve()
            if top != ROOT:
                self.repos.append(Repo(top, "страница"))
        except (RuntimeError, OSError):
            say(f"страница {self.page} лежит не в git, обновляю только hx")
        self.note = cfg.home / "up.json"
        self.child, self.told = None, {}
        self.tried: dict[str, str] = {}                        # what the trial said of these commits

    def _arg(self, name: str) -> str | None:
        got = None
        for i, x in enumerate(self.args):
            if x == name and i + 1 < len(self.args):
                got = self.args[i + 1]
            elif x.startswith(name + "="):
                got = x.split("=", 1)[1]
        return got

    def tell(self, about: str, text: str) -> None:
        """Once, until it changes"""
        if self.told.get(about) != text:
            self.told[about] = text
            if text:
                say(text)

    def state(self) -> dict:
        try:
            return json.loads(self.note.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write(self, d: dict) -> None:
        tmp = self.note.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.note)

    # ---- what is new
    def look(self) -> dict[Repo, str]:
        out, bad = {}, self.state().get("bad", [])
        for r in self.repos:
            try:
                new = r.newer()
                self.tell(r.name, "")
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                self.tell(r.name, f"{r.name}: обновление не проверено: {e}")
                continue
            if new and new in bad:
                self.tell(r.name, f"{r.name}: коммит {new[:7]} уже не завёлся, жду следующего")
            elif new:
                out[r] = new
        return out

    def trial(self, new: dict[Repo, str]) -> str:
        """Why the new code does not start; empty: it does"""
        with tempfile.TemporaryDirectory(prefix="hx-up-") as t:
            t, p = Path(t), None
            try:
                code, page = ROOT, self.page
                for i, (r, commit) in enumerate(new.items()):
                    to = t / f"r{i}"
                    r.export(commit, to)
                    if r.at == ROOT:
                        code = to
                    if self.page.is_relative_to(r.at):
                        page = to / self.page.relative_to(r.at)
                home = t / "home"
                home.mkdir()
                (home / "packages.txt").write_text("")         # an empty list: the trial installs nothing
                if (self.cfg.home / "config.json").exists():
                    shutil.copy(self.cfg.home / "config.json", home)
                port, log = _ports(), t / "log"
                env = {**os.environ, "HX_HOME": str(home)}
                subprocess.run([sys.executable, "-c", "import hx.up"], cwd=code, env=env, check=True, capture_output=True, timeout=60)
                with log.open("wb") as f:
                    p = subprocess.Popen([sys.executable, "-m", "hx", "web", *self.args, "--port", str(port), "--page", str(page)], cwd=code, env=env,
                                         stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True, preexec_fn=_child)
                for _ in range(60):
                    if p.poll() is not None or _get(port) == page.read_bytes():
                        break
                    time.sleep(1)
                else:
                    return "за минуту страница не открылась"
                return f"вышел с кодом {p.returncode}: " + log.read_text(errors="replace").strip()[-300:] if p.poll() is not None else ""
            except subprocess.CalledProcessError as e:
                return (e.stderr or b"").decode(errors="replace").strip()[-300:] or str(e)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
                return str(e)
            finally:
                if p is not None:
                    _stop(p)

    def ready(self) -> dict[Repo, str]:
        """New commits that have passed the trial"""
        new = self.look()
        if not new:
            return {}
        names = ", ".join(f"{r.name} {c[:7]}" for r, c in new.items())
        if names not in self.tried:
            say(f"новое: {names}, пробую в стороне")
            self.tried = {names: self.trial(new)}
            say(f"не годится, остаюсь на старом: {self.tried[names]}" if self.tried[names] else "проба прошла, обновлюсь сразу после текущего ответа")
        return {} if self.tried[names] else new

    # ---- the change itself
    def leave(self) -> bool:
        """May the server stop now? If it says yes, it takes no new message"""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/leave", b"{}", {"Content-Type": "application/json", "Authorization": "Bearer " + self.cfg.bridge_token()})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as r:
                return json.loads(r.read()).get("leave") is True
        except (OSError, ValueError):
            return False

    def copy_db(self, name: str) -> None:
        src = self.cfg.db_path
        if not src.exists():
            return
        to = self.cfg.home / "backups"
        to.mkdir(exist_ok=True)
        if shutil.disk_usage(to).free < 2 * src.stat().st_size + (1 << 30):
            say("мало места, база не скопирована")
            return
        tmp = to / "up.tmp"
        tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(src)) as a, closing(sqlite3.connect(tmp)) as b:
            a.backup(b)
        tmp.replace(to / f"up-{time.strftime('%Y%m%d-%H%M%S')}-{name[:7]}.db")
        for old in sorted(to.glob("up-*.db"))[:-COPIES]:
            old.unlink()

    def move(self, new: dict[Repo, str]) -> None:
        """With the server stopped: go to the new commits and start this program again from them"""
        was = {str(r.at): r.head() for r in new}
        if any(r.at == ROOT for r in new):
            self.copy_db(was[str(ROOT)])
        self.write({**self.state(), "from": was, "to": {str(r.at): c for r, c in new.items()}})
        try:
            for r, c in new.items():
                r.git("merge", "-q", "--ff-only", c)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            say(f"не вышло: {e}")
            self.back()
        self.again()

    def back(self) -> None:
        d = self.state()
        for r in self.repos:
            old = d.get("from", {}).get(str(r.at))
            if old and r.head() != old:
                r.git("reset", "-q", "--keep", old)            # keeps the edits of the user, refuses rather than lose them
        bad = [*d.get("bad", []), *d.get("to", {}).values()]
        self.write({"bad": bad[-20:]})

    def again(self) -> None:
        sys.stdout.flush()
        os.chdir(ROOT)
        os.execv(sys.executable, [sys.executable, "-m", "hx", "up", *self.args])

    # ---- the server
    def start(self) -> None:
        self.child = subprocess.Popen([sys.executable, "-m", "hx", "web", *self.args], cwd=ROOT, stdin=subprocess.DEVNULL, start_new_session=True, preexec_fn=_child)

    def came(self) -> bool:
        end = time.monotonic() + START
        while time.monotonic() < end and self.child.poll() is None:
            if _get(self.port) is not None:
                return True
            time.sleep(1)
        return False

    def run(self) -> int:
        def bye(*_):
            raise KeyboardInterrupt
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, bye)
        try:
            return self._run()
        except KeyboardInterrupt:
            say("останавливаюсь")
            return 0
        finally:
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(s, signal.SIG_IGN)               # a second Ctrl+C would leave the server behind
            if self.child is not None:
                _stop(self.child)

    def _run(self) -> int:
        if _get(self.port) is not None:
            say(f"порт {self.port} занят: останови прежний hx web")
            return 1
        if not self.state().get("to"):
            new = self.ready()
            if new:
                self.move(new)
        self.start()
        fresh = self.state()
        if not self.came():
            if fresh.get("to"):
                say("новое не поднялось, возвращаю старое")
                _stop(self.child)
                self.back()
                self.again()
            say("hx web не поднялся, причина выше")
            return self.child.poll() or 1
        if fresh.get("to"):
            self.write({"bad": fresh.get("bad", [])})
            say("обновился: " + ", ".join(f"{r.name} {fresh['to'][str(r.at)][:7]}" for r in self.repos if str(r.at) in fresh["to"]) + ". Обнови страницу в браузере")
        say(f"слежу за обновлениями, раз в {EVERY / 60:g} мин: " + ", ".join(f"{r.name} {r.head()[:7]}" for r in self.repos))
        looked, asked, since, new, falls = time.monotonic(), 0.0, time.monotonic(), {}, 0
        while True:
            time.sleep(1)
            now = time.monotonic()
            if self.child.poll() is not None:
                falls = falls + 1 if now - since < 300 else 1
                wait = min(60, 2 ** falls)
                say(f"hx web упал с кодом {self.child.returncode}, подниму через {wait} с")
                time.sleep(wait)
                self.start()
                since = time.monotonic()
                self.came()
                continue
            if now - looked >= EVERY:
                looked, new = now, self.ready()
            if new and now - asked >= ASK:
                asked = now
                if self.leave():
                    _stop(self.child)
                    self.move(new)


def main(cfg: Config, args: list[str]) -> int:
    if not sys.platform.startswith("linux"):
        print("[hx] up: only on Linux, as hx web")
        return 2
    return Up(cfg, args).run()
