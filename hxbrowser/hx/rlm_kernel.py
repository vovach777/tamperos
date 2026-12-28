"""The process behind the tool `ipython` of the contract "rlm": a Python that lives from cell to cell. Stdlib only, no IPython.

It is started by hx/rlm.py inside a namespace jail and never imported by hx itself. One JSON line per cell comes in on stdin, one JSON line per result
goes out on the first stdout; what a cell prints, its children included, goes to a pipe and is kept to its beginning and end.
The names and the behaviour of `rlm.shell`, `bash` and `edit` follow nano-rlm (https://github.com/PrimeIntellect-ai/nano-rlm, MIT License,
Copyright (c) 2026 Prime Intellect), the harness INTELLECT-4 was trained in; this is an own implementation of a part of them.
"""
import ast
import asyncio
import base64
import builtins
from collections.abc import Mapping
import importlib
import importlib.machinery
import importlib.util
import inspect
import json
import linecache
import os
import pprint
import re
import signal
import subprocess
import sys
import _thread
import tempfile
import threading
import time
import traceback
import types

HALF = 512 * 1024
ME = "<string>"                                # started with -c: the frames of this file carry this name


class CellTimeout(BaseException):
    pass


class Capture(threading.Thread):
    """Reads the pipe all the time, so a cell never blocks on a full one; keeps the first and the last HALF bytes."""

    def __init__(self, fd):
        super().__init__(daemon=True)
        self.fd, self.mark, self.lock, self.done = fd, b"\0hx-end-" + os.urandom(12).hex().encode() + b"\0", threading.Lock(), threading.Event()
        self.head, self.tail, self.size = bytearray(), bytearray(), 0

    def add(self, data):
        self.size += len(data)
        room = HALF - len(self.head)
        self.head += data[:room]
        self.tail += data[room:]
        if len(self.tail) > 2 * HALF:
            del self.tail[:-HALF]

    def run(self):
        hold = b""
        while True:
            data = os.read(self.fd, 65536)
            if not data:
                return
            hold += data
            with self.lock:
                at = hold.find(self.mark)
                if at >= 0:
                    self.add(hold[:at])
                    hold = hold[at + len(self.mark):]
                    self.done.set()
                keep = len(self.mark) - 1
                if len(hold) > keep:
                    self.add(hold[:-keep])
                    hold = hold[-keep:]

    def take(self):
        for f in (sys.stdout, sys.stderr):
            try:
                f.flush()
            except Exception:
                pass
        self.done.clear()
        os.write(1, self.mark)
        self.done.wait(5)
        with self.lock:
            tail = bytes(self.tail[-HALF:])
            lost = self.size - len(self.head) - len(tail)
            text = self.head.decode("utf-8", "replace") + (f"\n[... {lost} bytes of output omitted ...]\n" if lost else "") + tail.decode("utf-8", "replace")
            self.head, self.tail, self.size = bytearray(), bytearray(), 0
        return text


# ---- the shell

ENV, JOBS = {}, {}
BASH = ["bash", "-o", "pipefail", "-c"], ["bash", "-c"]           # with pipefail for rlm.shell.run and bash(), without for !command


def _killpg(proc):
    if not hasattr(os, "killpg"):              # Windows
        proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class _Work:
    def __init__(self, command, cwd, env, timeout):
        self.command, self.id, self.error, self.timed_out, self.cancelled, self.proc, self.timer = command, f"job-{len(JOBS) + 1}", None, False, False, None, None
        fd, self.path = tempfile.mkstemp(prefix="job_")
        argv = [*BASH[0], command] if isinstance(command, str) else [os.fspath(x) for x in command]
        try:
            self.proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **ENV, **(env or {})}, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT, start_new_session=True)
        except (OSError, ValueError) as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            os.close(fd)
        if timeout and self.proc:
            self.timer = threading.Timer(timeout, self._late)
            self.timer.daemon = True
            self.timer.start()
        JOBS[self.id] = self

    def _late(self):
        if self.proc.poll() is None:
            self.timed_out = True
            _killpg(self.proc)

    def over(self):
        if self.proc is None:
            return True
        if self.proc.poll() is None:
            return False
        if self.timer is not None:
            self.timer.cancel()
        _killpg(self.proc)                     # what it left behind with & ends with it
        return True

    async def wait(self, seconds):
        end, nap = time.monotonic() + seconds, 0.01
        while not self.over() and time.monotonic() < end:
            await asyncio.sleep(nap)
            nap = min(0.2, nap * 1.5)

    def read(self, cursor=0, size=None):
        with open(self.path, "rb") as f:
            f.seek(cursor)
            return f.read() if size is None else f.read(size)


class ShellJob:
    """A snapshot of a Bash job: .id .text .exit_code .ok .running .timed_out .truncated .error; result() waits and returns a fresh one."""
    CAP = 8192

    def __init__(self, work):
        self._work, self.id, self.running = work, work.id, not work.over()
        self.timed_out, self.error = work.timed_out, work.error
        self.exit_code = None if self.running or work.timed_out or work.proc is None else work.proc.returncode
        self.ok = self.exit_code == 0
        size = os.path.getsize(work.path)
        self.truncated = size > 2 * self.CAP
        if self.truncated:
            self.text = work.read(0, self.CAP).decode("utf-8", "replace") + f"\n[... bytes {self.CAP}:{size - self.CAP} omitted ...]\n" + work.read(size - self.CAP).decode("utf-8", "replace")
        else:
            self.text = work.read().decode("utf-8", "replace")

    def __repr__(self):
        return f"ShellJob(id={self.id!r}, running={self.running}, exit_code={self.exit_code}, truncated={self.truncated}, error={self.error!r}, text={self.text!r})"

    async def result(self, yield_after=300):
        """Wait up to yield_after seconds for the end and return a fresh ShellJob."""
        await self._work.wait(min(300, yield_after))
        return ShellJob(self._work)

    async def cancel(self):
        """Stop the job."""
        if not self._work.over():
            self._work.cancelled = True
            _killpg(self._work.proc)
            await self._work.wait(5)
        return ShellJob(self._work)

    async def read(self, cursor=0, max_bytes=65536):
        """A piece of the whole output by bytes: .text .next_cursor .done"""
        data = self._work.read(cursor, max_bytes)
        return types.SimpleNamespace(text=data.decode("utf-8", "replace"), next_cursor=cursor + len(data), done=self._work.over() and cursor + len(data) >= os.path.getsize(self._work.path), truncated=False)


async def shell_run(command, cwd=None, env=None, yield_after=10, timeout=None):
    """Run Bash and return a ShellJob. Waits up to yield_after seconds (0 returns at once, max 300); a command still going then comes back with .running True."""
    work = _Work(command, cwd, env, timeout)
    await work.wait(min(300, yield_after))
    return ShellJob(work)


async def shell_list():
    """All jobs of this kernel, as ShellJob snapshots."""
    return [ShellJob(w) for w in JOBS.values()]


async def shell_get(job_id):
    """The ShellJob of an id."""
    return ShellJob(JOBS[job_id])


async def shell_setenv(**env):
    """Variables for every later command."""
    ENV.update({k: str(v) for k, v in env.items()})


async def bash(command, timeout=300, cwd=None):
    """Run a shell command and return its combined output as a string, with the exit code at the end when it is not 0.
    If the cell is interrupted while it waits, the command is stopped too."""
    work = _Work(command, cwd, None, timeout)
    try:
        await work.wait(timeout + 5)
    except BaseException:
        if not work.over():
            work.cancelled = True
            _killpg(work.proc)
            if work.timer is not None:
                work.timer.cancel()
        raise
    if work.error:
        return "Error: " + work.error
    out = work.read().decode("utf-8", "replace")
    if work.timed_out:
        return out + f"\nError: command timed out after {timeout}s"
    return out + (f"\n[exit code {work.proc.returncode}]" if work.proc.returncode else "")


async def edit(path, old_str, new_str):
    """Replace a unique string in a file. old_str must appear exactly once. Says which line changed and what was there."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"{path} not found")
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:      # the line ends stay as they are
        text = f.read()
    n = text.count(old_str) if old_str else 0
    if n != 1:
        where, at = "", 0
        lines = []
        for _ in range(min(n, 10)):                 # where the occurrences are, to pick one of them
            at = text.index(old_str, at)
            lines.append(text.count("\n", 0, at) + 1)
            at += len(old_str)
        if lines:
            where = f"; it appears at line(s) {', '.join(map(str, lines))}" + (f" and {n - len(lines)} more" if n > len(lines) else "")
        raise ValueError(f"old_str must appear exactly once in {path} (found {n}){where}")
    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(text.replace(old_str, new_str, 1))
    at = text[:text.index(old_str)].count("\n") + 1
    old, new = old_str.split("\n"), new_str.split("\n") if new_str else []
    short = lambda x: x if len(x) <= 200 else x[:200] + "…"
    rows = [f"Edited {path}: line {at}, {len(old)} line(s) -> {len(new)} line(s)"] + ["-" + short(x) for x in old[:20]] + ["+" + short(x) for x in new[:20]]
    if len(old) > 20 or len(new) > 20:
        rows.append(f"[diff cut: {len(old)} line(s) before, {len(new)} after]")
    return Text("\n".join(rows))


class Text(str):
    """Text that shows as it is, not as a Python repr, when it is the last expression of a cell."""

    def __repr__(self):
        return str(self)


# ---- rlm_fresh_import: an import sees the file as it is now

class Fresh:
    """Python keeps a module after its file has changed, so a check run in the kernel after an edit tests the old code. With this an import first puts aside the
    modules of the working directory whose file has changed and those of them that import such a module, directly or through others. One that this import did not
    load again goes back to its place, so importlib.reload and the variables of the kernel work as before, and stays marked until it is loaded."""

    def __init__(self, ws):
        self.ws, self.busy = os.path.realpath(ws) + os.sep, False
        self.seen, self.needs, self.old = {}, {}, set()        # name -> (module, path, stat, source) as loaded; name -> what it imports; loaded before a change

    def install(self):
        loader, plain = importlib.machinery.SourceFileLoader, importlib.machinery.SourceFileLoader.exec_module

        def exec_module(this, module):
            path, name = os.path.realpath(this.path), module.__name__
            if not path.startswith(self.ws) or "site-packages" in path.split(os.sep):
                return plain(this, module)
            stat, source = self.stat(path), this.get_data(this.path)
            if name in self.seen and self.seen[name][3] != source:                         # importlib.reload comes here without an import
                self.old |= self.users({name})
            before, self.needs[name] = self.needs.get(name, set()), set()
            try:
                exec(this.source_to_code(source, this.path), module.__dict__)              # not from a .pyc: it knows the time of its source to a second only
            except BaseException:
                self.needs[name] |= before                                                 # the module of before may stay in use
                raise
            self.seen[name] = module, path, stat, source
            self.old.discard(name)
        loader.exec_module = exec_module
        builtins.__import__ = self.around(builtins.__import__, self.named)
        importlib.import_module = self.around(importlib.import_module, lambda g, name, package=None: [importlib.util.resolve_name(name, package)])

    @staticmethod
    def named(g, name, globals=None, locals=None, fromlist=(), level=0):
        """The modules an import statement may load: `from a import b` can mean a.b"""
        if level:
            g = globals or g
            name = importlib.util.resolve_name("." * level + name, g.get("__package__") or (g["__name__"] if "__path__" in g else g["__name__"].rpartition(".")[0]))
        return [name, *(f"{name}.{x}" for x in fromlist or ())]

    @staticmethod
    def stat(path):
        try:
            s = os.stat(path)
        except OSError:
            return None
        return s.st_mtime_ns, s.st_size, s.st_ino

    def changed(self, name):
        module, path, stat, source = self.seen[name]
        now = self.stat(path)
        if now == stat:
            return False
        try:
            with open(path, "rb") as f:
                same = f.read() == source
        except OSError:
            return True
        if same:
            self.seen[name] = module, path, now, source
        return not same

    def users(self, names):
        """These modules and all that import them, directly or through others."""
        found, todo = set(names), list(names)
        while todo:
            x = todo.pop()
            up, _, leaf = x.rpartition(".")
            star = up + ".*" if leaf in getattr(sys.modules.get(up), "__all__", ()) else x         # `from up import *` loads what up.__all__ names
            more = {n for n, needs in self.needs.items() if (x in needs or star in needs) and n in self.seen} - found
            found |= more
            todo += more
        return found

    def note(self, g, names, a, k):
        """Write down what a module of the working directory imports."""
        who = g.get("__name__")
        if who not in self.needs:
            return
        try:
            for x in names(g, *a, **k):
                while x:                       # `import a.b` runs a too
                    self.needs[who].add(x)
                    x = x.rpartition(".")[0]
        except (ImportError, TypeError, ValueError):
            pass                               # a wrong import: Python tells what is wrong with it

    def around(self, load, names):
        def fresh_import(*a, **k):
            self.note(sys._getframe(1).f_globals, names, a, k)
            if self.busy:                      # an import inside of an import
                return load(*a, **k)
            self.busy, aside = True, []
            try:
                self.old = self.users(self.old | {x for x in self.seen if self.changed(x)})
                for name in self.old:
                    old, (up, _, leaf) = self.seen[name][0], name.rpartition(".")
                    if sys.modules.get(name) is old:
                        parent = sys.modules.get(up)
                        held = parent is not None and getattr(parent, leaf, None) is old
                        aside.append((name, old, parent if held else None, leaf))
                for name, _, parent, leaf in aside:
                    del sys.modules[name]
                    if parent is not None:     # `from package import module` looks here first
                        delattr(parent, leaf)
                return load(*a, **k)
            finally:
                for name, old, _, _ in aside:
                    sys.modules.setdefault(name, old)
                for name, old, parent, leaf in aside:
                    new = sys.modules[name]
                    if parent is not None and not hasattr(parent, leaf):
                        setattr(parent, leaf, new)
                    if new is not old:         # a package loaded again: its modules that were not are still loaded
                        for x, m in list(sys.modules.items()):
                            if x.rpartition(".")[0] == name and not hasattr(new, x.rpartition(".")[2]):
                                setattr(new, x.rpartition(".")[2], m)
                self.busy = False
        return fresh_import


# ---- what is in the kernel

TOOLS = {"rlm", "bash", "edit", "asyncio", "_sh"}
NAMES = 60                                     # names reported; more is one line


def describe(ns: dict) -> list[str]:
    """What the model has in its namespace, short: a: int; f(x); class A; json: module json."""
    rows = []
    for name in sorted(ns):
        if name in TOOLS or name in ("_", "_exit_code") or name.startswith("__"):
            continue
        v = ns[name]
        try:
            if inspect.isfunction(v):
                try:
                    row = name + str(inspect.signature(v))
                except (TypeError, ValueError):
                    row = name + "(...)"
            elif inspect.isclass(v):
                row = f"class {name}"
            elif inspect.ismodule(v):
                row = f"{name}: module {getattr(v, '__name__', name)}"
            else:
                row = f"{name}: {type(v).__name__}"
        except Exception:
            row = f"{name}: ?"
        rows.append(row if len(row) <= 200 else row[:199] + "…")
        if len(rows) >= NAMES:
            rows.append(f"... and more (the first {NAMES} names)")
            break
    return rows


def job_state(w) -> str:
    if w.proc is None:
        return "did not start"
    if w.proc.poll() is None:
        return "running"
    if w.timed_out:
        return "timed out"
    if w.cancelled:
        return "cancelled"
    return f"exit {w.proc.returncode}"


def state_text(ns: dict) -> str:
    names = describe(ns)
    jobs = [f"{w.id}: {job_state(w)}" for w in JOBS.values()]
    more = f"; ... and {len(jobs) - 20} more" if len(jobs) > 20 else ""
    return "\n".join([
        f"Kernel: alive, pid {os.getpid()}",
        "Variables: " + ("; ".join(names) if names else "(none)"),
        "Tools: rlm (rlm.shell.run/list/get/setenv, rlm.state), bash, edit" + (", task" if "task" in ns else "") + (", history" if "history" in ns else ""),
        "Shell jobs: " + ("; ".join(jobs[:20]) + more if jobs else "(none)"),
    ])


# ---- the task object: finished cycles and the snapshot of a workspace at a cycle's border

class _Tree(Mapping):
    """The files of one snapshot of the workspace as a read-only mapping, fetched when asked: tree['pic.png'] is bytes.
    `.keys()`, `in` and iteration take only the names from the harness; `.values()`, `.items()` and `[path]` fetch bytes."""
    def __init__(self, ask, cycle: int, ref: str):
        self._ask, self._cycle, self._ref, self._keys = ask, cycle, ref, None

    def _paths(self) -> list[str]:
        if self._keys is None:
            self._keys = list(self._ask({"task": "tree", "cycle": self._cycle, "ref": self._ref})["paths"])
        return self._keys

    def __getitem__(self, path) -> bytes:
        try:
            ans = self._ask({"task": "file", "cycle": self._cycle, "ref": self._ref, "path": str(path)})
        except LookupError as e:
            raise KeyError(str(e)) from None
        return base64.b64decode(ans["data"])

    def __contains__(self, path) -> bool:
        return str(path) in self._paths()

    def __iter__(self):
        return iter(self._paths())

    def __len__(self) -> int:
        return len(self._paths())

    def __repr__(self) -> str:
        return f"<tree of {len(self._paths())} files>"


class _Snapshot:
    """The workspace at one border of a cycle."""
    def __init__(self, ask, cycle: int, ref: str):
        self._cycle, self.tree = cycle, _Tree(ask, cycle, ref)

    def __repr__(self) -> str:
        return f"<workspace at the {'entry' if self.tree._ref == 'in' else 'exit'} of cycle {self._cycle}>"


class _Cycle:
    """One cycle of the session: what the user asked, what changed, the workspace.
    .id is the message's id everywhere (`<session> · <N>`); .number is its N (the page's #N); .cycle is the cycle row number."""
    def __init__(self, ask, data: dict):
        self._ask = ask
        self.session = data.get("session") or ""
        self._num = int(data["num"])
        self.id = data.get("id") or f"{self.session} · {data.get('number', self._num)}"
        self.number = int(data.get("number", self._num))
        self.cycle = self._num
        self.asked = data.get("asked") or ""
        self.changed = set(data.get("changed") or [])
        self.status = data.get("status") or ""
        ref = "in" if data.get("current") else "out"
        self.workspace = _Snapshot(ask, self._num, ref)

    def __repr__(self) -> str:
        return f"{self.id}: {self.asked[:50]!r}"


class _Task:
    """The finished cycles of the session, oldest first; task.current is the cycle now being worked on."""
    def __init__(self, ask):
        self._ask = ask

    def _all(self) -> list[_Cycle]:
        return [_Cycle(self._ask, x) for x in self._ask({"task": "cycles"})["cycles"]]

    def __len__(self) -> int:
        return len(self._all())

    def __getitem__(self, i):
        return self._all()[i]

    def __iter__(self):
        return iter(self._all())

    def __repr__(self) -> str:
        return f"<task: {len(self._all())} finished cycles>"

    @property
    def session(self) -> str:
        """This chat's session id; every cycle .id and the page's #N belong to it."""
        return self._ask({"task": "cycles"}).get("session") or ""

    @property
    def current(self) -> _Cycle | None:
        d = self._ask({"task": "current"})["cycle"]
        return _Cycle(self._ask, d) if d else None


# ---- the history reader: the exact old conversation through the ask channel

def _history(ask):
    async def history(what=None, *, search=None, offset=0):
        """history() lists messages; history(n) reads message #n; history("#12.3") reads one place with its code
        and output; history(search="words") searches, and offset skips that many matches. Only this chat's history
        is visible."""
        if search is not None:
            req = {"task": "history", "search": str(search), "offset": offset}
        elif what is None:
            req = {"task": "history"}
        elif isinstance(what, int) and not isinstance(what, bool):
            req = {"task": "history", "number": what}
        else:
            req = {"task": "history", "ref": str(what)}
        return ask(req).get("text", "")
    return history


def _volume(ask):
    async def volume(learned=""):
        """Close a volume of finished work: await volume(learned="what you learned: where things are, which way is a
        dead end"). The closed volume never changes and stands in place in every later request. With no finished
        message before this one, a part of the current message is closed instead."""
        return ask({"task": "volume", "learned": str(learned or "")}).get("text", "")
    return volume


# ---- cells

def _sh(command, ns, keep=False):
    """`!command`; {name} and $name of a Python variable are put in, as IPython does."""
    command = re.sub(r"\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", lambda m: str(ns[m[1] or m[2]]) if (m[1] or m[2]) in ns else m[0], command)
    sys.stdout.flush()
    r = subprocess.run([*BASH[1], command], stdin=subprocess.DEVNULL, **({"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT} if keep else {}))
    if keep:
        return r.stdout.decode("utf-8", "replace").splitlines()
    ns["_exit_code"] = r.returncode


def _plain(code):
    """The few pieces of IPython syntax that turn up in practice, as Python."""
    m = re.match(r"\s*%%(?:bash|sh)[^\n]*\n", code)
    if m:
        return f"_sh({code[m.end():]!r}, globals())"
    rows = []
    for x in code.split("\n"):
        m = re.match(r"(\s*)(?:([A-Za-z_]\w*)\s*=\s*)?!(.+)$", x)
        d = re.match(r"(\s*)%(cd|pwd)\b\s*(.*)$", x)
        if m:
            x = f"{m[1]}{m[2] + ' = ' if m[2] else ''}_sh({m[3]!r}, globals(){', True' if m[2] else ''})"
        elif d:
            x = f"{d[1]}__import__('os').chdir(__import__('os').path.expanduser({d[3].strip()!r}))" if d[2] == "cd" else f"{d[1]}print(__import__('os').getcwd())"
        rows.append(x)
    return "\n".join(rows)


def _error(e):
    te = traceback.TracebackException(type(e), e, e.__traceback__)
    seen, todo = set(), [te]
    while todo:
        t = todo.pop()
        if t is None or id(t) in seen:
            continue
        seen.add(id(t))
        t.stack = traceback.StackSummary.from_list([f for f in t.stack if f.filename != ME and not f.filename.endswith("vroot.py") and "/asyncio/" not in f.filename and f.filename != ast.__file__])
        todo += [t.__cause__, t.__context__]
    return "".join(te.format())


def _show(v):
    if inspect.iscoroutine(v):                     # a call without await: say it instead of <coroutine object ...>
        v.close()
        return f"<coroutine {getattr(v, '__qualname__', 'call')} was never awaited: put `await` before the call>"
    return pprint.pformat(v, width=100, sort_dicts=False) if isinstance(v, (list, dict, tuple, set)) else repr(v)


BUILTINS = None                                # the cell's builtins, with the harness names in them (main sets it)


def _value(code, name, mode, ns, loop):
    if BUILTINS is not None:
        ns.setdefault("__builtins__", BUILTINS)        # after globals().clear() the last expression still finds bash, edit, ...
    co = compile(code, name, mode, flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True)
    v = eval(co, ns)
    if not (co.co_flags & inspect.CO_COROUTINE):
        return v
    task = loop.create_task(v)
    try:
        return loop.run_until_complete(task)
    except BaseException:
        if not task.done():
            task.cancel()
            try:
                loop.run_until_complete(asyncio.wait([task], timeout=1))
            except BaseException:
                pass
        raise


def alarm(seconds):
    """CellTimeout in the main thread after so many seconds; 0: no more"""
    global CLOCK
    if hasattr(signal, "setitimer"):
        signal.setitimer(signal.ITIMER_REAL, seconds)
        return
    if CLOCK:
        CLOCK.cancel()
    CLOCK = None
    if seconds:
        CLOCK = threading.Timer(seconds, _thread.interrupt_main)
        CLOCK.daemon = True
        CLOCK.start()


CLOCK = None


def run_cell(n, code, timeout, ns, loop):
    """0 fine, 1 an exception, -1 timed out"""
    name = f"Cell In[{n}]"
    try:
        alarm(timeout)
        try:
            tree = ast.parse(code, name)
        except SyntaxError:
            other = _plain(code)
            if other == code:
                raise
            code = other
            tree = ast.parse(code, name)
        finally:
            linecache.cache[name] = (len(code), None, [x + "\n" for x in code.split("\n")], name)
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) and not code.rstrip().endswith(";") else None
        if tree.body:
            _value(tree, name, "exec", ns, loop)
        if last is not None:
            v = _value(ast.Expression(last.value), name, "eval", ns, loop)
            if v is not None:
                ns["_"] = v
                print(_show(v))
        return 0
    except CellTimeout:
        print(f"\n[execution timed out after {timeout:g}s and was interrupted]")
        return -1
    except SystemExit as e:
        print(f"SystemExit: {e.code}")
        return 0 if not e.code else 1
    except BaseException as e:
        alarm(0)
        sys.stdout.flush()
        print(_error(e), end="")
        return 1
    finally:
        alarm(0)


def main():
    global BASH, BUILTINS
    inp, out = os.fdopen(os.dup(0), "r", encoding="utf-8"), os.fdopen(os.dup(1), "w", encoding="utf-8")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    r, w = os.pipe()
    os.dup2(w, 1)
    os.dup2(w, 2)
    os.close(w)
    cap = Capture(r)
    cap.start()
    sys.stdout = sys.__stdout__ = open(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
    sys.stderr = sys.__stderr__ = open(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)

    def late(*_):
        raise CellTimeout
    signal.signal(signal.SIGALRM if hasattr(signal, "setitimer") else signal.SIGINT, late)

    def say(x):
        out.write(json.dumps(x) + "\n")
        out.flush()
    ask_lock = threading.Lock()

    def ask(payload: dict) -> dict:
        """Ask the harness (outside the jail) and wait for its answer: the only way to the history."""
        with ask_lock:
            say({"ask": payload})
            line = inp.readline()
            if not line:
                raise LookupError("the harness did not answer")
            ans = json.loads(line)
            if "error" in ans:
                raise LookupError(ans["error"])
            return ans
    sys.path.insert(0, "")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rlm = types.ModuleType("rlm", "The part of the rlm API this harness has: rlm.shell and rlm.state")
    rlm.shell = types.SimpleNamespace(run=shell_run, list=shell_list, get=shell_get, setenv=shell_setenv)
    sys.modules["rlm"] = rlm
    main_mod = types.ModuleType("__main__")            # classes of a cell can be pickled, and __main__ is the model's
    sys.modules["__main__"] = main_mod
    ns = main_mod.__dict__
    hand = {"rlm": rlm, "bash": bash, "edit": edit, "asyncio": asyncio, "_sh": _sh}
    if "task" in sys.argv[1:]:
        TOOLS.add("task")
        hand["task"] = _Task(ask)
    if "digest" in sys.argv[1:]:
        TOOLS.add("history")
        hand["history"] = _history(ask)
        TOOLS.add("volume")
        hand["volume"] = _volume(ask)
    ns.update(hand)

    def state() -> Text:
        """What is alive in this kernel now: your variables with their types, the tools and the shell jobs."""
        return Text(state_text(ns))
    rlm.state = state
    if "python-shell" in sys.argv[1:]:         # hx/pysh.py comes as the first line: the jail does not show the files of hx
        fd, path = tempfile.mkstemp(prefix="pysh_", suffix=".py")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.loads(inp.readline())["shell"])
        BASH = [sys.executable, "-I", "-S", path, "--pipefail"], [sys.executable, "-I", "-S", path]
    if "fresh-import" in sys.argv[1:]:
        Fresh(os.getcwd()).install()
    del sys.argv[1:]
    cell_builtins = dict(vars(builtins))                   # after Fresh.install: imports of a cell go through it
    cell_builtins.update(hand)                            # so they still work after globals().clear() in the same cell
    ns["__builtins__"] = BUILTINS = cell_builtins
    base = {"__name__": "__main__", "__doc__": None, "__package__": None, "__spec__": None, "__loader__": None, "__builtins__": cell_builtins}

    def mend() -> list[str]:
        """The tools are the contract: put back any harness name a cell cleared or deleted, and the base names of __main__."""
        back = [k for k in hand if k not in ns]
        for k in back:
            ns[k] = hand[k]
        for k, v in base.items():
            ns.setdefault(k, v)
        return back

    say({"ready": True})
    n = 0
    for line in inp:
        q, n, t = json.loads(line), n + 1, time.monotonic()
        before = describe(ns)
        restored = mend()
        code = run_cell(n, q["code"], q["timeout"], ns, loop)
        after = describe(ns)
        missing = [k for k in hand if k not in ns]
        lost = [x for x in before if x not in after] if missing else []
        if missing:
            mend()
        say({"exit": code, "text": cap.take(), "ms": int((time.monotonic() - t) * 1000),
             "names": describe(ns), "restored": sorted(set(restored) | set(missing)), "lost": lost})


real = os.dup(2)                               # what kills the kernel itself is told to hx, not to the pipe
try:
    main()
except BaseException:
    os.write(real, traceback.format_exc().encode())
    raise
