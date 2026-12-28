"""The contract "rlm": the native harness of INTELLECT-4. One native tool, `ipython`, a Python that lives from call to call; Bash and edits go through it.

The model was trained in nano-rlm / Prime Agent (https://github.com/PrimeIntellect-ai/nano-rlm). The name and the schema of the tool, the wording of the
system prompt, of the nudges and of the runtime events are taken from there and cut to what this harness has:

    MIT License, Copyright (c) 2026 Prime Intellect. Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
    associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy,
    modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so,
    subject to the following conditions: The above copyright notice and this permission notice shall be included in all copies or substantial portions of
    the Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED.

Left out: sub-agents, inbox, watches, services, web search, compaction by the model (hx tells the old history in short itself).

The kernel has a real shell, and the audit hook of sandbox.py cannot follow a shell. So the kernel stands in Linux namespaces: it sees the system read-only,
the workspace, a /tmp of its own and nothing else (no HOME, no keys, no other sessions), has no network and no capabilities. Without namespaces it does not start."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import blocks_mode
from .context import est_tokens
from .files import read_inside
from .sandbox import minimal_env
from .v3 import HUMAN

CONTRACT = "rlm"
OUT_BYTES = 20_000                             # of one result, the default of nano-rlm
TIMEOUT, TIMEOUT_MAX = 300, 600
HISTORY = 128_000                              # tokens; above it the older half is told in short
NUDGES = 3                                     # replies without a call in a row before the user is asked

TOOL = {"type": "function", "function": {
    "name": "ipython",
    "description": ("Execute Python in a persistent kernel, including top-level await. "
                    "Use await rlm.shell.run(command, yield_after=10) for Bash: "
                    "it waits up to yield_after seconds (0 returns at once, max 300) and returns a ShellJob "
                    "with .text, .exit_code and .running; await job.result() collects a job that is still "
                    "running. Commands support multiline Bash. "
                    "Variables persist across cells and compaction, but are lost on kernel restart. "
                    "Read recovery notices and reconstruct state before retrying interrupted work."),
    "parameters": {"type": "object", "properties": {
        "code": {"type": "string", "description": "Python or IPython code to execute."},
        "timeout": {"type": "integer", "description": f"Optional timeout in seconds. Default: {TIMEOUT}s. Maximum: {TIMEOUT_MAX}s."}},
        "required": ["code"]}}}
# Asked for in the prompt or in the task, the model keeps silent between its calls; a field of the call it does fill in.
# It stands after `code`: placed first, INTELLECT-4 often ran to the limit of the reply at the start and gave no call (10 of 24 first replies, 1 of 24 when it is last; the limit there was 1200 tokens)
SAY = {"type": "string", "description": "One short line shown to the user right away, in the user's language: what you found and what you do next."}

PROMPT = """You are an agent. Complete the user's task using the available tools.

## Agent context

You are the root agent. A final answer returns control to the caller. Do not claim completion while required work remains pending.

Working directory: {ws}

Available native tools: ipython, the only one. Several calls in one reply run in order, each with its own result.

## Runtime and ownership
You have a persistent IPython REPL as your execution environment. Each `ipython` tool call
runs a cell in the same kernel, so variables, imports, and functions remain available to
later cells. Use Python to program over tools and coordinate concurrent work.

Runtime notices, nudges and kernel-recovery notices arrive wrapped in
`<runtime_event kind="...">` tags. They share the user role with the task but are not the user.

A kernel recovery notice means Python variables/imports/in-kernel tasks were lost.
Reconstruct them. Never blindly repeat an interrupted cell: file writes may already have
happened. Compaction alone preserves the kernel.

The kernel sees the working directory, a private /tmp and the system read-only. There is no network.
`rlm.state()` shows what is alive in this kernel: your variables with their types, the tools, and the shell jobs. If a cell clears or deletes the harness names (`globals().clear()`, `del bash`), they still work in that cell and are put back before the next one, and a runtime event says what was lost.
What a cell prints is capped at 20,000 bytes: the first and last 10,000 bytes stay, around a marker that names what is omitted. Print only what you need, or re-run a narrower command.

## Finishing
A reply without a call is your final answer. If the workspace has `check_task.py`, hx runs it then, in a jail of its own with `check_task.py` read-only, and closes the task only when it exits 0; its output comes back to you when it fails. Read `check_task.py` to know what is checked. Without it, the answer goes to the user.

## Bash commands and jobs
`job = await rlm.shell.run(command, cwd=..., env=..., yield_after=10, timeout=None)` runs
Bash and returns a ShellJob. yield_after is how long to wait before the
call yields a handle instead of a result: 10 s by default, 0 returns at once, at most 300. A command that finished has .running False,
.exit_code, .ok (True only for a clean exit 0), .text (combined stdout/stderr, up to 16 KiB),
.truncated, .error (startup/capture failure) and .timed_out. A command still going when the wait ends
comes back with .running True, .exit_code None and the output so far, and keeps running;
`res = await job.result()` waits up to 300 s (or its yield_after=) and returns a fresh
ShellJob, with .running True if it is still not done. A ShellJob is a snapshot: its .running and .text do not change by
themselves, result() returns a fresh one. Nothing is killed by yielding; timeout=, if given, kills the process
group after that many seconds (.timed_out True, .exit_code None), and `await job.cancel()`
stops a job at any time. The command is a Bash string or an argv list.
```python
r = await rlm.shell.run("git status --short")                  # finished within 10 s
if not r.ok:
    print("FAILED", r.exit_code, r.text)
first, second = await asyncio.gather(job_a.result(), job_b.result())   # several jobs at once
```
Act on the exit code before reading the text: a nonzero .exit_code means the command failed
even if .text looks plausible, so branch on it rather than only printing it. Pass cwd=
instead of prefixing `cd dir &&`. Variables set with `await rlm.shell.setenv(NAME="value")` apply
to every later run(). Bash runs with pipefail on: a `grep` with no match makes the pipeline exit 1.

.text is capped at 16 KiB: longer output keeps its first and last 8 KiB around a marker
that names the omitted byte range. Prefer `grep -n`, `sed -n 'A,Bp'`, and `head` over printing
whole files; print the parts needed for your next decision. A pipeline cut short by `head`
exits 141 (SIGPIPE): the producer was interrupted, not failed. If .truncated is true, the
output is retained: `chunk = await job.read(cursor=8192, max_bytes=65536)` returns .text, .next_cursor and .done; cursors count bytes.
Write the command as a triple-quoted raw string so quotes, backslashes and newlines inside need no escaping, using
the triple quote the text does not contain (`r'''...'''` for text with `\"\"\"`, `r\"\"\"...\"\"\"` for text with `'''`).
Reuse Python variables and helpers across cells.
`await rlm.shell.list()` and `await rlm.shell.get(job_id)` recover a lost job. Before your final answer no job whose result you still need may be running.

Delegation is disabled at this depth. Work directly with your available tools.

Python tools (pre-imported): `bash`, `edit`. Each is async; use help(tool) for its signature.

For short, blocking shell work, use `out = await bash('''command here''')` — always triple-quote the command so shell quotes and multi-line scripts never need escaping. It returns the output as a string, useful for further Python processing.

Change existing files with the pre-imported async `edit` tool, not with `str.replace` + `write_text`: `await edit(path="pkg/file.py", old_str=..., new_str=...)` replaces exactly one occurrence and raises ValueError when old_str is absent or appears more than once, so a stale or ambiguous hunk cannot be applied silently. It answers with the line number and the lines removed and added. Several hunks go in one cell:
```python
for old, new in [(OLD_IMPORTS, NEW_IMPORTS), (OLD_CALL, NEW_CALL)]:
    print(await edit(path="src/pkg/module.py", old_str=old, new_str=new))
```
Use write_text only for files you create."""

DIGEST_PROMPT = """
The old history may be kept in closed volumes. To close a finished piece of work, call from Python: await volume(learned="what you learned: where things are, which way is a dead end, what comes next"). Do not call it after every step; the harness also closes a volume before a cut."""

TASK_PROMPT = """
The harness keeps `task`: the finished cycles of this session, oldest first, so `task[-1]` is the previous one; `task.current` is this cycle. `task.session` is this chat's session id. A cycle has `.id` (`<session> · <N>`, the same id the page shows as `#N` under the user's message and copies on a click; `#N` in the user's text means message N of this chat), `.number` (N), `.asked` (what the user asked), `.changed` (the set of files it made or changed) and `.workspace.tree`: `task[-1].workspace.tree['image.png']` is the bytes of that file at the end of that cycle, and `task.current.workspace.tree` is the workspace this cycle began with. All shown variants of a file: `[t.workspace.tree['pic.png'] for t in task if 'pic.png' in t.changed]`. """

RULES, RULES_MAX = "AGENTS.md", 16 << 10
# Only for hx web: in a terminal it would be untrue. Without it the model says that it cannot show a picture and draws the chart again with characters
# (asked to show it, 2026-12-28: without the line INTELLECT-4 did so in 5 of 5 replies and SubQ in 3 of 3, with it 0 of 3 and 1 of 3)
PAGE = """

## What the user sees
The user reads your replies on a chat page. The PNG, JPG, WebP, GIF and SVG files you create or change in the working directory while answering a message are shown as pictures right under that reply; other files get a download link there. To show an unchanged picture again, save it again. This always works, so a chart is an image file and needs no copy in characters "just in case"; draw with characters only when an image cannot be made."""
DEFAULT_RULES = Path(__file__).with_name("agents_default.md")


def rules(cfg, sid: str) -> str:
    """The instructions of the user: HX_HOME/AGENTS.md for all sessions, or the default ones while there is no such file (an empty one switches them off), then AGENTS.md of the workspace"""
    parts, own, page = [], cfg.home / RULES, PAGE if cfg.rlm_page else ""
    for data in ((own if own.is_file() else DEFAULT_RULES).read_bytes()[:RULES_MAX + 1], read_inside(cfg.workspace(sid), RULES, RULES_MAX + 1)):
        text = (data or b"")[:RULES_MAX].decode("utf-8", "replace").strip()
        if text:
            parts.append(text + ("\n[cut: only the first 16 KB of the file are read]" if len(data) > RULES_MAX else ""))
    return page + "\n\n## Instructions of the user (AGENTS.md)\nThey hold for every task; where they differ from the rules above, follow them.\n\n" + "\n\n".join(parts) if parts else page


# Some servers drop the unfinished argument (INTELLECT-4: `{}` in a stream, no call at all without one), so the model is told why its call looks empty
CUT = ("SyntaxError: the code was cut off: your reply reached its length limit. Nothing of this call was run, and what you wrote is lost or incomplete, "
       "so the call may look empty to you. It was too long: send it again in smaller parts.")
EMPTY = "Your last reply was empty (no text and no tool call). Continue the task: call a tool, or state your final answer in plain text."
PLAN = ("Your last reply reads as a plan, not a final answer, and made no tool call. If the task is complete, state what you changed; "
        "otherwise continue with the next action.")
RESTARTED = ("Supervisor: Your IPython kernel {why} and has been restarted. Python variables, imports, and in-kernel tasks were lost{lost}. Your conversation and the "
             "files in the working directory remain available. Recreate the variables you need. {cell}")


def _names(names: list[str], most: int = 20) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def restarted(why: str, cell: str = "", names: list[str] | None = None) -> str:
    """The notice of a kernel that has gone; names: what it held just before (from its last report)."""
    return RESTARTED.format(why=why, cell=cell, lost=f" (it held: {_names(names)})" if names else "")
_OPENER = re.compile(r"^(Let me|Let's|I'll|I will|Now let me|Now I|Next,? I|First,? I|I need to|I should)\b")


def looks_like_plan(text: str) -> bool:
    t = text.strip()
    return bool(t) and (t.endswith(":") or len(t) < 300 and bool(_OPENER.match(t)))


def event(kind: str, text: str) -> str:
    return f'<runtime_event kind="{kind}">\n{text}\n</runtime_event>'


def tool(say: bool = False) -> dict:
    """The tool as the model gets it; `say`: with the line for the user"""
    if not say:
        return TOOL
    f = TOOL["function"]
    p = f["parameters"]
    return {**TOOL, "function": {**f, "parameters": {**p, "properties": {**p["properties"], "say": SAY}, "required": [*p["required"], "say"]}}}


def provider(prov, say: bool = False):
    """The provider with the tool in it. For INTELLECT-4 the sampling of its card, which is strongly recommended there."""
    extra = {**(prov.extra or {}), "tools": [tool(say)]}
    if "INTELLECT-4" in prov.model:
        return dataclasses.replace(prov, temperature=1.0, extra={"top_p": 0.95, **extra})
    return dataclasses.replace(prov, extra=extra)


def limits(cfg, prov):
    """A window that holds the history of this contract, for the model that has it."""
    if "INTELLECT-4" in prov.model and prov.context_tokens == 0:
        return dataclasses.replace(cfg, context_tokens=1_048_576, blocks_history_tokens=HISTORY)
    if getattr(cfg, "rlm_digest", False) and "subq" in (prov.model or "").lower():
        return dataclasses.replace(cfg, blocks_history_tokens=min(cfg.blocks_history_tokens or HISTORY, HISTORY))
    return cfg


# ---- the jail and the kernel

JAIL = r'''
set -e
R="$1"; WS="$2"; KEEP="$3"; PY="$4"; ENV="$5"; shift 5
mount --make-rprivate / 2>/dev/null || true
mount -t tmpfs tmpfs "$R"
ro() { mkdir -p "$R$1"; mount --rbind "$1" "$R$1"; mount -o remount,ro,bind "$R$1" 2>/dev/null || mount -o remount,ro,bind,nosuid,nodev "$R$1"; }
for d in usr bin sbin lib lib32 lib64 etc; do
  if [ -L "/$d" ]; then cp -P "/$d" "$R/$d"; elif [ -d "/$d" ]; then ro "/$d"; fi
done
mkdir "$R/proc" "$R/dev" "$R/tmp" "$R/.old"; mount -t proc proc "$R/proc"; mount -t tmpfs tmpfs "$R/tmp"; chmod 1777 "$R/tmp"
for d in null zero full random urandom; do touch "$R/dev/$d"; mount --bind "/dev/$d" "$R/dev/$d"; done
ln -s /proc/self/fd "$R/dev/fd"
if [ -n "$PY" ]; then ro "$PY"; fi
if [ -n "$ENV" ]; then ro "$ENV"; fi
mkdir -p "$R$WS"; mount --bind "$WS" "$R$WS"
if [ -f "$WS/$KEEP" ]; then mount --bind "$WS/$KEEP" "$R$WS/$KEEP"; mount -o remount,ro,bind "$R$WS/$KEEP" 2>/dev/null || mount -o remount,ro,bind,nosuid,nodev "$R$WS/$KEEP"; fi
cd "$R"; pivot_root . .old; umount -l /.old; rmdir /.old
cd "$WS"; exec setpriv --no-new-privs --bounding-set=-all --inh-caps=-all "$@"
'''
_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")


def jailed(ws: Path, root: str, python: str, argv: list, env: str = "") -> list:
    base = os.path.realpath(sys.base_prefix)          # a Python that lives elsewhere (pyenv, uv) is shown too
    base = "" if base == "/" or any(base == d or base.startswith(d + "/") for d in _SYSTEM) else base
    return ["unshare", "--user", "--map-root-user", "--net", "--ipc", "--mount", "--pid", "--fork", "--kill-child", "--", "bash", "-c", JAIL, "jail", root, str(ws), HUMAN, base, env, python, *argv]


# the code comes as the first line of the input: a command line of Windows holds 32 K. Read byte by byte, the kernel reads the rest
LOAD = r"""
import json, os
b = b""
while not b.endswith(b"\n"):
    c = os.read(0, 1)
    if not c: raise SystemExit("no code came")
    b += c
exec(compile(json.loads(b), "<string>", "exec"))
"""


def contained(ws: Path, image: str, name: str, argv: list) -> list:
    """The command of a container that has the workspace as /home/user and nothing else of this machine"""
    mount = lambda src, dst, *more: ["--mount", ",".join(('"type=bind"', f'"source={src}"', f"target={dst}", *more))]
    keep = mount(ws / HUMAN, "/home/user/" + HUMAN, "readonly") if (ws / HUMAN).is_file() else []
    user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []          # what it writes belongs to the user
    env = {"HOME": "/home/user", "LANG": "C.UTF-8", "PYTHONUTF8": "1", "NO_COLOR": "1", "TERM": "dumb"}
    return ["docker", "run", "--rm", "-i", "--init", "--pull", "never", "--name", name, "--hostname", "hx", "--network", "none", "--read-only", "--tmpfs", "/tmp:exec,mode=1777",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "1024", *user, *mount(ws, "/home/user"), *keep, "--workdir", "/home/user",
            *(x for k, v in env.items() for x in ("--env", f"{k}={v}")), "--entrypoint", "python3", image, *argv]


def docker(*args, timeout=60):
    try:
        return subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise NoJail('"rlm_jail": "docker" needs the program docker, and it is not there') from None
    except subprocess.TimeoutExpired:
        raise NoJail(f"docker did not answer in {timeout} s") from None


def shown(cfg, sid: str) -> str:
    """The working directory as the model sees it"""
    return "/home/user" if cfg.rlm_jail in ("python", "docker") else str(cfg.workspace(sid))


def _env(ws: Path, venv: str = "") -> dict:
    env = {k: v for k, v in minimal_env(ws).items() if "proxy" not in k.lower()}
    env.update(PATH=(venv + "/bin:" if venv else "") + "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", TMPDIR="/tmp", TEMP="/tmp", TMP="/tmp", NO_COLOR="1", TERM="dumb")
    return env


class NoJail(RuntimeError):
    pass


class Stopped(Exception):
    """The user stopped the work (hx web)"""


_LIVE: dict[tuple[str, str], object] = {}      # kernels alive in this process: (home, session) -> Kernel


def _live_key(cfg, sid: str) -> tuple[str, str]:
    return str(Path(cfg.home).resolve()), sid


def close_live(cfg, sid: str) -> int:
    """Close every kernel of this session alive in this process (a rollback cannot leave it holding the future)."""
    n = 0
    for k in [k for kk, k in list(_LIVE.items()) if kk == _live_key(cfg, sid)]:
        _LIVE.pop(_live_key(cfg, sid), None)
        try:
            k.close()
        except Exception:
            pass
        n += 1
    return n


class Kernel:
    """One persistent Python per `hx run`."""

    def __init__(self, cfg, sid: str, stop=None):
        self.stop = stop                                   # an event: do not wait for the cell any more
        self.sid = sid
        self.cfg, self.ws, self.python, self.proc, self.root = cfg, cfg.workspace(sid), cfg.rlm_python(), None, None
        self.venv = str(cfg.env) if Path(self.python).is_relative_to(cfg.env) else ""
        self.box = None                                    # the name of the container
        self.names: list[str] = []                         # what the kernel held after its last cell
        self.ask = None                                     # callable: a request of the kernel about the cycles -> dict

    def fenced(self, kind: str, *args) -> list:
        """Without a jail: hx/vroot.py on any system"""
        opts = {"home": str(self.cfg.home), "gcc": self.cfg.allow_gcc, "keep": [HUMAN]}
        return [self.python, "-I", "-u", "-B", "-X", "utf8", str(Path(__file__).with_name("vroot.py")), kind, str(self.ws), json.dumps(opts), *args]

    def fenced_env(self) -> dict:
        return {k: v for k, v in {**minimal_env(self.ws), "NO_COLOR": "1", "TERM": "dumb"}.items() if "proxy" not in k.lower()}

    def start(self) -> None:
        self.close()
        self.names = []                                     # a new kernel has nothing of the old one
        if self.cfg.rlm_jail not in ("linux", "docker", "python"):
            raise ValueError(f'rlm_jail is "linux", "docker" or "python", not {self.cfg.rlm_jail!r}')
        flags = (["fresh-import"] if self.cfg.rlm_fresh_import else []) + (["task"] if self.cfg.rlm_task else []) + (["digest"] if self.cfg.rlm_digest else [])
        if self.cfg.rlm_jail == "python":
            self.err = tempfile.TemporaryFile()
            self.proc = subprocess.Popen(self.fenced("kernel", *flags), cwd=str(self.ws), env=self.fenced_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, start_new_session=True)
            self._listen()
            if self._line(30) is None:
                self.err.seek(0)
                why = self.err.read().decode("utf-8", "replace").strip()[-600:]
                self.close()
                raise NoJail("the kernel of the rlm contract did not start. " + why)
            self._live(True)
            return
        if self.cfg.rlm_shell not in ("bash", "python"):
            raise ValueError(f'rlm_shell is "bash" or "python", not {self.cfg.rlm_shell!r}')
        boxed = self.cfg.rlm_jail == "docker"
        if boxed:
            self.have_image()
        elif not sys.platform.startswith("linux") or not all(map(shutil.which, ("unshare", "setpriv", "bash"))):
            raise NoJail("the rlm contract needs Linux with unshare, setpriv and bash (on Windows: WSL): its kernel has a real shell and runs only in a jail. Any system: \"rlm_jail\": \"docker\" in config.json, or, with a weaker fence, \"python\"")
        self.err = tempfile.TemporaryFile()
        code = Path(__file__).with_name("rlm_kernel.py").read_text(encoding="utf-8")
        own = self.cfg.rlm_shell == "python"
        python = lambda text: ["-u", "-B", "-X", "utf8", "-c", text, *flags, *(["python-shell"] if own else [])]
        if boxed:
            self.box = "hx_" + secrets.token_hex(6)
            command, env = contained(self.ws, self.cfg.rlm_image, self.box, python(LOAD)), None
        else:
            self.root = tempfile.mkdtemp(prefix="hx_jail_")
            command, env = jailed(self.ws, self.root, self.python, python(code), self.venv), _env(self.ws, self.venv)
        self.proc = subprocess.Popen(command, cwd=str(self.ws), env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, start_new_session=True)
        self._listen()
        try:
            if boxed:
                self.proc.stdin.write(json.dumps(code).encode() + b"\n")
            if own:
                self.proc.stdin.write(json.dumps({"shell": Path(__file__).with_name("pysh.py").read_text(encoding="utf-8")}).encode() + b"\n")
            self.proc.stdin.flush()
        except OSError:
            pass                                       # it did not start: told below
        if self._line(60 if boxed else 30) is None:
            self.err.seek(0)
            why = self.err.read().decode("utf-8", "replace").strip()[-600:]
            self.close()
            raise NoJail(("the container" if boxed else "the jail") + " of the rlm contract did not start; without it nothing is run. " + why)
        self._live(True)

    def _live(self, on: bool) -> None:
        """A file in HX_HOME/kernels while this kernel lives: a rollback must not run under a live session."""
        p = self.cfg.home / "kernels" / f"{self.sid}.owner"
        try:
            if on:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(os.getpid()), encoding="utf-8")
                _LIVE[_live_key(self.cfg, self.sid)] = self
            else:
                p.unlink(missing_ok=True)
                if _LIVE.get(_live_key(self.cfg, self.sid)) is self:
                    _LIVE.pop(_live_key(self.cfg, self.sid), None)
        except OSError:
            pass

    def have_image(self) -> None:
        image = self.cfg.rlm_image
        r = docker("image", "inspect", "--format", "{{.Os}}", image)
        if r.returncode:
            gone = "no such" in r.stderr.lower()
            raise NoJail(f"the image {image} is not here yet, get it once: docker pull {image}" if gone else "docker does not work: " + r.stderr.strip()[-600:])

    def _listen(self) -> None:
        """A thread reads the answers: select does not take pipes on Windows"""
        out, lines = self.proc.stdout, queue.Queue()
        self.lines = lines

        def read():
            try:
                for line in out:
                    lines.put(line)
            except (OSError, ValueError):
                pass
            lines.put(b"")
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def _line(self, seconds: float) -> dict | None:
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if self.stop is not None and self.stop.is_set():
                raise Stopped
            try:
                line = self.lines.get(timeout=max(0, left if self.stop is None else min(left, 0.2)))
                break
            except queue.Empty:
                if left <= 0:
                    return None
        return json.loads(line) if line.endswith(b"\n") else None

    def execute(self, code: str, timeout: float) -> tuple[int, str, int, str]:
        """(exit code, output, ms, a recovery notice or "")"""
        if self.proc is None:
            self.start()
        t = time.monotonic()
        try:
            self.proc.stdin.write(json.dumps({"code": code, "timeout": timeout}).encode() + b"\n")
            self.proc.stdin.flush()
            end, r = time.monotonic() + timeout + 15, None
            while True:
                r = self._line(max(0.001, end - time.monotonic()))
                if r is None or "ask" not in r:
                    break
                try:
                    ans = self.ask(r["ask"]) if self.ask is not None else {"error": "the harness cannot answer this request"}
                except Exception as e:
                    ans = {"error": str(e)}
                self.proc.stdin.write(json.dumps(ans).encode() + b"\n")
                self.proc.stdin.flush()
        except (OSError, ValueError):
            r = None
        if r is not None:
            self.names = r.get("names") or []
            lost, back = r.get("lost") or [], r.get("restored") or []
            note = ""
            if lost or back:
                bits = ([f"lost {_names(lost)}"] if lost else []) + ([f"put back {', '.join(back)}"] if back else [])
                note = ("The last cell changed the kernel namespace itself: " + "; ".join(bits) + ". The tools are back."
                        + (" The variables that were lost are gone until you define them again." if lost else ""))
            return r["exit"], r["text"], r["ms"], note
        why = "crashed" if self.proc.poll() is not None or time.monotonic() - t < timeout + 14 else "did not respond to interruption"
        lost, self.names = list(self.names), []
        self.start()
        return 1, "[cell interrupted by kernel exit; not replayed]", int((time.monotonic() - t) * 1000), restarted(
            why, "The interrupted cell may have produced partial side effects; it was not replayed.", lost)

    def check(self) -> tuple[bool, str] | None:
        """The user's check in a jail of its own; None: there is none."""
        if not (self.ws / HUMAN).is_file():
            return None
        limit, root, box, argv = self.cfg.check_timeout_s, None, None, ["-B", "-X", "utf8", HUMAN]
        if self.cfg.rlm_jail == "python":
            command, env = self.fenced("python", HUMAN), self.fenced_env()
        elif self.cfg.rlm_jail == "docker":
            self.have_image()
            box = "hx_" + secrets.token_hex(6)
            command, env = contained(self.ws, self.cfg.rlm_image, box, argv), None
        else:
            root = tempfile.mkdtemp(prefix="hx_jail_")
            command, env = jailed(self.ws, root, self.python, argv, self.venv), _env(self.ws, self.venv)
        p = subprocess.Popen(command, cwd=str(self.ws), env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            out, late = p.communicate(timeout=limit)[0], False
        except subprocess.TimeoutExpired:
            _unbox(box)
            _kill(p)                                           # --kill-child: the rest goes with it
            out, late = p.communicate()[0], True
        finally:
            if root:
                _rmdir(root)
        return p.returncode == 0 and not late, out.decode("utf-8", "replace") + (f"\nTIMEOUT after {limit} s" if late else "")

    def close(self) -> None:
        self._live(False)
        if self.proc is not None:
            _unbox(self.box)
            self.box = None
            _kill(self.proc)
            self.proc.wait()
            self.reader.join(5)
            for f in (self.proc.stdin, self.proc.stdout, self.err):
                try:
                    f.close()
                except OSError:
                    pass
            self.proc = None
        if self.root:
            _rmdir(self.root)
            self.root = None


def _unbox(name: str | None) -> None:
    """Killing `docker run` leaves its container alive"""
    if name:
        try:
            docker("rm", "--force", name)
        except NoJail:
            pass


def _kill(proc) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    proc.kill()


def _rmdir(path: str) -> None:
    try:
        os.rmdir(path)                                         # the mount lived in the jail only: here it is an empty folder
    except OSError:
        pass


def clip(text: str, limit: int = OUT_BYTES) -> str:
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text
    head, tail = data[:limit // 2].decode("utf-8", "ignore"), data[-(limit // 2):].decode("utf-8", "ignore")
    return (f"Warning: truncated output (original token count: {(len(text) + 3) // 4})\nTotal output lines: {text.count(chr(10)) + 1}\n\n"
            f"{head}\n[... {len(data) - limit // 2 * 2} bytes truncated ...]\n{tail}")


# ---- the history

def _calls(turn) -> list:
    return json.loads(turn["calls"]) if turn["calls"] else []


def _args(raw) -> tuple[dict, str]:
    """(arguments, what is wrong with them)"""
    try:
        a = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as e:
        return {}, str(e)
    if not isinstance(a, dict):
        return {}, f"expected JSON object, got {type(a).__name__}"
    return a, "" if isinstance(a.get("code"), str) else "`code` must be a string"


def _whole(raw) -> str:
    """The arguments for the history: a server takes only whole JSON. Of a broken one what was written of the code stays:
    a model that sees `{}` in its place takes its call for an empty one and does not understand the error"""
    if isinstance(raw, str) and not _args(raw)[1]:
        return raw
    m = re.match(r'\s*\{.*?"code"\s*:\s*"((?:[^"\\]|\\.)*)', raw, re.S) if isinstance(raw, str) else None
    try:
        return json.dumps({"code": json.loads('"' + re.sub(r"\\u[0-9a-fA-F]{0,3}$", "", m[1]) + '"', strict=False)}, ensure_ascii=False) if m else "{}"
    except ValueError:
        return "{}"


def said(raw) -> str:
    """The line for the user in the arguments of a call, "" if there is none: a call without it is run all the same"""
    x = _args(raw)[0].get("say")
    return " ".join(x.split()) if isinstance(x, str) else ""


def _cut_index(body: list, size: list[int], trigger: int, tail: int) -> int:
    """The first turn of the part kept verbatim: the same walk at every request, always before an assistant turn."""
    first = 0
    for i in range(len(body)):
        if sum(size[first:i + 1]) > trigger:
            starts = [j for j in range(first + 1, i + 1) if body[j]["role"] == "assistant"]
            first = next((j for j in starts if sum(size[j:i + 1]) <= tail), starts[-1] if starts else first)
    return first



def _row_get(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _cut_rows(store, sid: str) -> list:
    fn = getattr(store, "digest_cuts", None) or getattr(store, "digest_decisions", None)
    return list(fn(sid)) if fn is not None else []


class ContextTooLong(RuntimeError):
    """The last message of the user alone does not fit the model window even after all concessions."""


def _record_cut(store, sid: str, turn_id: int, message_no: int, reason: str, cut: bool = True,
                 budget: int = 0, probability=None, model: str = "", outcome: str = "",
                 owner_model: str = "", force: bool = False, view: int = 0,
                 window_tokens: int = 0, fit: str = "") -> None:
    fn = getattr(store, "add_digest_cut", None)
    if fn is not None:
        fn(sid, turn_id, cut, reason, message_no, budget, probability, model, outcome,
           owner_model=owner_model, force=force,
           **({"view": view, "window_tokens": window_tokens}
              if view or window_tokens else {}),
           **({"fit": fit} if fit else {}))


def _turn_model(turn) -> str:
    try:
        return turn["model"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def messages(store, sid: str, ws: Path, high: int, key: str = "reasoning", rules: str = "", names: list[str] | None = None, task: bool = False, digest: bool = False,
              low: int | None = None, cold: bool = False, decide=None, model: str = "",
              window: int = 0, fit_to: int | None = None, record: bool = True) -> tuple[list[dict], int, int]:
    """(chat messages, their size in tokens, turns in the digest)
    digest: the older part is the harness's own digest (rlm_digest); a cut is a stored event.
    low: the lower size used when the cache is surely cold; cold: the cache is surely gone.
    decide(size): asked at a new message only when the cache is warm and the size is between low and high.
    model: the model of this request; when given, a thought is sent only to the model that wrote it and
    stretches of another model become synthetic digest blocks.
    window: the model's context window; the request is fitted to it (at most 3/4 of it, and
    leaving reserve_output_tokens) by hiding the digest's least important parts for this model only.
    fit_to: a smaller token ceiling after the provider refused the request because of its length.
    record: store cuts and fitting decisions in the database; False for a side request that only
    reads the history: it sees the last stored border plus newer steps, never chooses or records a
    cut, and changes nothing in digest_cuts or volumes."""
    system = PROMPT.replace("{ws}", str(ws)) + (TASK_PROMPT if task else "") + (DIGEST_PROMPT if digest else "") + rules
    task = store.task_at(sid)
    all_turns = store.turns(sid)
    turns = [t for t in all_turns if task is None or t["id"] >= task["goal_turn_id"]]
    goal = next((t["content"].strip() for t in reversed(turns) if t["role"] in ("goal", "goal_edit")), "")
    body = [t for t in turns if t["role"] in ("assistant", "observation", "user", "notice") and not t["content"].startswith("GO ON:")]
    size = [est_tokens(t["content"]) + (est_tokens(t["thought"] or "") if not model or _turn_model(t) == model else 0)
            + est_tokens(t["calls"] or "") for t in body]
    digest_mod = None
    if digest:
        from . import digest as digest_mod

    def render(first_idx: int, goal_text: str, after_digest: bool, items=None):
        out = [{"role": "system", "content": system},
               {"role": "user", "content": goal_text or "Greet the user and ask for the task."}]
        wait: list = []

        def lost():
            out.extend({"role": "tool", "tool_call_id": x, "content": "[cell interrupted: no result was recorded]"} for x in wait)
            wait.clear()
        after = after_digest
        for t in (body[first_idx:] if items is None else items):
            if isinstance(t, dict) and t.get("_digest"):
                lost()
                out.append({"role": "user", "content": t["content"]})
                after = False
                continue
            if t["role"] == "observation" and wait:
                out.append({"role": "tool", "tool_call_id": wait.pop(0), "content": t["content"] or "[no output]"})
                after = False
                continue
            if t["role"] == "observation":
                continue
            lost()
            if t["role"] == "assistant":
                m = {"role": "assistant", "content": t["content"]}
                if t["thought"] and (not model or _turn_model(t) == model):
                    m[key] = t["thought"]
                calls = _calls(t)
                if calls:
                    m["tool_calls"] = [{"id": f"call_{t['id']}_{k}", "type": "function", "function": {
                        "name": c["function"].get("name") or "ipython", "arguments": _whole(c["function"].get("arguments"))}} for k, c in enumerate(calls)]
                    wait.extend(c["id"] for c in m["tool_calls"])
                out.append(m)
                after = False
            elif out[-1]["role"] == "user" and not after:
                out[-1]["content"] += "\n\n" + t["content"]
            else:
                out.append({"role": "user", "content": t["content"]})
                after = False
        lost()
        if out[-1]["role"] == "assistant":
            out.append({"role": "user", "content": "Continue."})
        used = sum(est_tokens(m["content"]) + est_tokens(m.get(key) or "") + sum(est_tokens(c["function"]["arguments"]) for c in m.get("tool_calls", ())) for m in out)
        return out, used

    if digest_mod is None:                                   # the old briefs, unchanged except that no names stand in them
        first = _cut_index(body, size, high, high // 2)
        goal_text = goal
        if first:
            told = [{"role": "user" if t["role"] == "notice" else t["role"], "content": "\n".join(x for x in (t["content"], *(said(c["function"].get("arguments")) for c in _calls(t)), *(_args(c["function"].get("arguments"))[0].get("code") or "" for c in _calls(t))) if x)} for t in body[:first]]
            goal_text += "\n\n" + event("compaction", "The older part of the conversation in short: what you ran and how the answer began. The kernel and its variables are as you left them.\n"
                                       + blocks_mode._briefs(blocks_mode._pairs(told), high // 8, english=True))
        out, used = render(first, goal_text, False)
        return out, used, first

    warm_limit = high
    limit = low if (cold and low) else high
    rows = _cut_rows(store, sid)
    body_ids = {t["id"]: i for i, t in enumerate(body)}

    def humans_before(turn_id: int) -> int:
        return sum(1 for t in all_turns if t["id"] < turn_id and t["role"] in ("goal", "goal_edit", "user"))

    latest_human = next((t for t in reversed(turns) if t["role"] in ("goal", "goal_edit", "user")), None)
    all_points = store.restore_points(sid) if hasattr(store, "restore_points") else []
    from .config import Config, load_config
    try:
        digest_cfg = load_config(store.path.parent)
    except Exception:
        digest_cfg = Config(home=store.path.parent)
    window_tokens = int(window or getattr(digest_cfg, "context_tokens", 0) or 0)
    fit_cap = limit
    if window_tokens > 0:
        reserve = max(int(getattr(digest_cfg, "reserve_output_tokens", 0) or 0), 0)
        cap = min(window_tokens * 3 // 4, max(1, window_tokens - reserve))
        fit_cap = cap
        warm_limit = min(warm_limit, cap)
        limit = min(limit, cap)
        if low is not None:
            low = min(low, limit)
    if fit_to is not None:
        limit = min(limit, max(1, int(fit_to)))
        fit_cap = min(fit_cap, max(1, int(fit_to)))
        warm_limit = min(warm_limit, max(1, int(fit_to)))
        if low is not None:
            low = min(low, limit)
    # After a cut, keep a third of the warm cut threshold free for the work that follows it: a cold
    # cut only decides when to cut, and the next warm cut is at `high`, so a cold size must not
    # shorten the history. At a 64K window (high=low=32K) the target is ~21K; at 128K it is
    # ~85K, so a full digest of the real session (~66K) stands without hiding anything.
    fit_target = max(1, warm_limit - warm_limit // 3)
    volumes_rows = list(store.volumes(sid)) if hasattr(store, "volumes") else []
    vol_keep = int(getattr(digest_cfg, "rlm_volumes_keep", 2) or 0)
    vol_fold = int(getattr(digest_cfg, "rlm_volumes_fold_at", 5) or 0)

    def reload_volumes():
        if hasattr(store, "volumes"):
            volumes_rows[:] = list(store.volumes(sid))

    _finished_cache: dict = {}

    def finished_turns() -> set[int]:
        if "ids" not in _finished_cache:
            start = turns[0]["id"] if turns else None
            _finished_cache["ids"] = {
                g["user"]["turn_id"] for g in
                digest_mod.groups_of(all_turns, start_id=start)
                if g.get("answer") is not None}
        return _finished_cache["ids"]

    def render_digest(gs, bud, current=None, view=0, fit=None):
        return digest_mod.render(gs, bud, current=current, volumes=volumes_rows,
                                  keep=vol_keep, fold_at=vol_fold, model=model,
                                  store=store, sid=sid, finished=finished_turns(), view=view, fit=fit)

    def fit_request(measure, state: dict, target: int, maxes: dict) -> tuple[dict, list, int]:
        """Hide the least important old parts one by one (oldest first) until the real request fits
        under `target`; returns the chosen state, the messages and their size. Never hides when the
        target is smaller than the fixed system prompt: hiding everything could not reach it."""
        state = dict(state)
        out, used = measure(state)
        if used <= target or target <= est_tokens(system):
            return state, out, used
        for key in digest_mod.FIT_KEYS:
            if key == "steps":
                if int(state.get(key, 0)):
                    continue
                trial = dict(state)
                trial[key] = 1
                o, u = measure(trial)
                state, out, used = trial, o, u
                if used <= target:
                    return state, out, used
                continue
            cur = int(state.get(key, 0))
            if cur < 0:
                continue
            cap = int(maxes.get(key, 0))
            if cap <= cur:
                continue
            lo, hi, best = cur + 1, cap, None
            while lo <= hi:
                mid = (lo + hi) // 2
                trial = dict(state)
                trial[key] = mid
                o, u = measure(trial)
                if u <= target:
                    best = (mid, o, u)
                    hi = mid - 1
                else:
                    lo = mid + 1
            if best is not None:
                state[key] = best[0]
                return state, best[1], best[2]
            state[key] = cap
            out, used = measure(state)
        return state, out, used

    def fit_json(state: dict) -> str:
        return json.dumps(state, sort_keys=True) if digest_mod.fit_used(state) else ""

    def prep_for(human_id: int, cutoff_turn_id: int) -> str:
        """The model's learned text prepared ahead for this unfinished message, if it describes only
        steps before the cut. The steps made after it stay in the live tail."""
        if not human_id or not hasattr(store, "latest_volume_prep"):
            return ""
        last_part = max([int(v["last_turn_id"]) for v in volumes_rows
                          if (v["kind"] or "") == "part" and int(v["last_turn_id"]) >= int(human_id)] or [int(human_id)])
        row = store.latest_volume_prep(sid, int(human_id), last_part)
        if row is None or not (row["text"] or "").strip():
            return ""
        if int(row["upto_turn_id"]) > int(cutoff_turn_id):
            return ""
        return row["text"]

    def tail_limit(cutoff_turn_id: int) -> int:
        if latest_human is not None and int(cutoff_turn_id) > int(latest_human["id"]) and prep_for(int(latest_human["id"]), cutoff_turn_id):
            return max(0, int(getattr(digest_cfg, "rlm_volume_tail_tokens", 15000) or 15000))
        return limit // 2

    def ensure_prep() -> None:
        """A cut waits, boundedly, for a learned text already requested for this part of the unfinished
        message: cutting without it leaves a large live tail and forces another cut very soon."""
        if latest_human is None or not hasattr(store, "latest_volume_prep"):
            return
        human_id = int(latest_human["id"])
        vol = max([int(v["last_turn_id"]) for v in volumes_rows
                   if (v["kind"] or "") == "part" and int(v["last_turn_id"]) >= human_id] or [human_id])
        if store.latest_volume_prep(sid, human_id, vol) is not None:
            return
        from . import volumes as volumes_mod
        timeout = getattr(digest_cfg, "rlm_learned_timeout_s", 20.0)
        timeout = 20.0 if timeout is None else float(timeout)
        volumes_mod.wait_for_prep(sid, human_id, vol, timeout=timeout)
        reload_volumes()

    def close_volume(cutoff_turn_id: int, reason: str, cold_now: bool, owner_model: str, limit_now: int,
                      closed_by: str = "size"):
        if not hasattr(store, "volumes"):
            return
        from . import volumes as volumes_mod
        if latest_human is not None and int(cutoff_turn_id) > int(latest_human["id"]):
            learned = prep_for(int(latest_human["id"]), int(cutoff_turn_id))
            volumes_mod.maybe_close_for_cut(digest_cfg, store, sid, cutoff_turn_id, reason=reason,
                                             cold=cold_now, model=owner_model, limit=limit_now,
                                             closed_by=closed_by, learned=learned)
        reload_volumes()

    if model:
        # A model gets its own stretches natively (with its own thoughts) and another model's stretches
        # synthetically, as digest blocks. Borders belong to the model and its window that made them.
        models = {t["id"]: _turn_model(t) for t in all_turns}

        def same_window(r):
            rw = int(_row_get(r, "window_tokens", 0) or 0)
            return window_tokens == 0 or rw == 0 or rw == window_tokens

        def owned_rows(who):
            return [r for r in rows if _row_get(r, "cut", 1) and _row_get(r, "turn_id") in body_ids
                    and _row_get(r, "owner_model", "") == who and same_window(r)]

        made_border = False
        mine = owned_rows(model)
        if not mine and record:
            own_turns = [t for t in all_turns if t["role"] == "assistant" and models.get(t["id"]) == model]
            other_turns = [t for t in all_turns if t["role"] == "assistant" and models.get(t["id"]) != model]
            target = None
            if own_turns:
                first_own = min(t["id"] for t in own_turns)
                if any(t["id"] < first_own for t in other_turns):
                    target = next((t["id"] for t in reversed(turns)
                                   if t["role"] in ("goal", "goal_edit", "user") and t["id"] <= first_own), None)
            elif other_turns and latest_human is not None:
                target = latest_human["id"]
            if target is not None and target in body_ids:
                # The first message this model works on after another model: the earlier
                # finished messages come to it as digest blocks. The reason is kept with the border.
                _record_cut(store, sid, target, humans_before(target) + 1,
                             "model", True, digest_mod.budget_for(limit), outcome="cut", owner_model=model, force=True,
                             window_tokens=window_tokens)
                made_border = True
                rows = _cut_rows(store, sid)
                mine = owned_rows(model)
        if not mine and all(m in ("", model) for m in models.values()):
            mine = [r for r in rows if _row_get(r, "cut", 1) and _row_get(r, "turn_id") in body_ids
                    and not _row_get(r, "owner_model", "") and same_window(r)]
        border_row = max(mine, key=lambda r: (_row_get(r, "turn_id", 0), _row_get(r, "id", 0))) if mine else None
        border_idx = body_ids[_row_get(border_row, "turn_id")] if border_row is not None else None
        stored_budget = int(_row_get(border_row, "budget", 0) or 0) if border_row is not None else 0
        stored_view = int(_row_get(border_row, "view", 0) or 0) if border_row is not None else 0
        budget = stored_budget or digest_mod.budget_for(limit)
        border_points = all_points
        if border_row is not None:
            upto = _row_get(border_row, "points_upto", -1)
            if upto is not None and int(upto) >= 0:
                border_points = [p for p in all_points if int(p["id"]) <= int(upto)]

        stored_fit = None
        if border_row is not None:
            raw = _row_get(border_row, "fit", "") or ""
            if raw:
                try:
                    stored_fit = json.loads(raw)
                except ValueError:
                    stored_fit = None
        current_fit = digest_mod.fit_state(stored_view, stored_fit)

        def compose_model(border_turn_id, bud, points=None, fit_now=None):
            pts = all_points if points is None else points
            ft = current_fit if fit_now is None else fit_now
            gs_all = digest_mod.groups_of(all_turns, start_id=turns[0]["id"] if turns else None,
                                           points=all_points, cfg=digest_cfg, store=store, sid=sid)
            goal_text, has_initial = goal, False
            cutoff_id = border_turn_id
            if cutoff_id is not None:
                covered = [t for t in turns if t["id"] < cutoff_id]
                text = ""
                if covered:
                    gs = digest_mod.groups_of(all_turns, start_id=turns[0]["id"] if turns else None,
                                               upto_id=covered[-1]["id"], points=pts,
                                               cfg=digest_cfg, store=store, sid=sid)
                    text = render_digest(gs, bud, current=latest_human["id"] if latest_human is not None else None,
                                          fit=ft)
                if text:
                    latest = next((t for t in reversed(turns) if t["role"] in ("goal", "goal_edit")), None)
                    prefix = goal + "\n\n" if latest is not None and latest["id"] >= cutoff_id else ""
                    goal_text = prefix + event("digest", text)
                    has_initial = True
                elif covered:
                    told = [{"role": "user" if t["role"] == "notice" else t["role"], "content": "\n".join(x for x in (t["content"], *(said(c["function"].get("arguments")) for c in _calls(t)), *(_args(c["function"].get("arguments"))[0].get("code") or "" for c in _calls(t))) if x)} for t in covered]
                    goal_text += "\n\n" + event("compaction", "The older part of the conversation in short: what you ran and how the answer began. The kernel and its variables are as you left them.\n"
                                               + blocks_mode._briefs(blocks_mode._pairs(told), bud // 8, english=True))

            start_body = 0
            if cutoff_id is not None:
                start_body = next((i for i, t in enumerate(body) if t["id"] >= cutoff_id), len(body))
            items = []
            synthetic: list[str] = []

            def flush_synthetic():
                if synthetic:
                    items.append({"_digest": True, "content": digest_mod.HEAD + "\n\n" + "\n\n".join(synthetic)})
                    synthetic.clear()

            next_starts = [g["user"]["turn_id"] for g in gs_all[1:]] + [None]
            shown_foreign = digest_mod.foreign_answers_to_show(
                gs_all, model, latest_human["id"] if latest_human is not None else None)
            for gi, (g, next_id) in enumerate(zip(gs_all, next_starts)):
                gid = g["user"]["turn_id"]
                first = next((i for i in range(start_body, len(body)) if body[i]["id"] >= gid
                              and (next_id is None or body[i]["id"] < next_id)), None)
                if first is None:
                    continue
                last = first
                while last + 1 < len(body) and (next_id is None or body[last + 1]["id"] < next_id):
                    last += 1
                is_last_group = gi == len(gs_all) - 1
                interrupted = g.get("answer") is None and not is_last_group
                already_in_digest = cutoff_id is not None and gid < cutoff_id
                interrupted_live = interrupted and not already_in_digest

                # Split the group by the author of each assistant turn, keeping each call together
                # with its observations. Non-assistant leading turns are kept apart.
                lead: list[int] = []
                chunks: list[tuple[str, list[int]]] = []
                i = first
                while i <= last:
                    if body[i]["role"] != "assistant":
                        if chunks:
                            chunks[-1][1].append(i)
                        else:
                            lead.append(i)
                        i += 1
                        continue
                    author = models.get(body[i]["id"], "")
                    j = i + 1
                    while j <= last and body[j]["role"] != "assistant":
                        j += 1
                    chunks.append((author, list(range(i, j))))
                    i = j

                has_own = any(a == model for a, _ in chunks)
                # A foreign group with a point is fully represented by its point. Otherwise the
                # user's message stands whole before the synthetic block.
                if lead and (has_own or g.get("point") is None):
                    flush_synthetic()
                    items.extend(body[k] for k in lead)

                # One run is one author in a row: a banner names each model once for its stretch.
                runs: list[list[tuple[str, list[int]]]] = []
                for a, idxs in chunks:
                    if runs and runs[-1][0][0] == a:
                        runs[-1].append((a, idxs))
                    else:
                        runs.append([(a, idxs)])

                unfinished_shown = False
                point_author = (g.get("point") or {}).get("model") or ""
                for ri, run in enumerate(runs):
                    if all(a == model for a, _ in run):
                        flush_synthetic()
                        for _, idxs in run:
                            items.extend(body[k] for k in idxs)
                        continue
                    ids = {body[k]["id"] for _, idxs in run for k in idxs if body[k]["role"] == "assistant"}
                    steps = [st for st in g["steps"] if st["turn_id"] in ids]
                    answers = [a for a in g["answers"] if a["turn_id"] in ids]
                    point = None
                    if not has_own and g.get("point") is not None:
                        run_authors = {a for a, _ in run}
                        if (point_author and point_author in run_authors) or (
                                not point_author and ri == len(runs) - 1):
                            point = g.get("point")
                    if not steps and not answers and point is None and not interrupted_live:
                        continue
                    fg = {"number": g["number"], "user": g["user"], "steps": steps,
                          "answers": answers, "answer": answers[-1] if answers else None,
                          "point": point}
                    synthetic.append(digest_mod.foreign_block(
                        fg, store, sid, model, with_user=False,
                        shown_foreign=shown_foreign, interrupted=interrupted_live))
                    if interrupted_live:
                        unfinished_shown = True

                if interrupted_live and not unfinished_shown:
                    # An own interrupted stretch keeps its steps, then says it is unfinished.
                    synthetic.append(digest_mod.unfinished_text(g, store, sid, model))
            flush_synthetic()
            if start_body == 0 and not items and cutoff_id is not None:
                items = list(body)
            return render(0, goal_text, has_initial, items=items)

        base_id = _row_get(border_row, "turn_id") if border_row is not None else None
        out, used = compose_model(base_id, budget, border_points)
        decided = latest_human is not None and any(_row_get(r, "turn_id") == latest_human["id"] for r in rows)
        fit_maxes = {"steps": 1, "volumes": len(volumes_rows), "answers": len(all_turns),
                      "points": len(all_turns), "users": len(all_turns)}

        def apply_fit(bid, reason: str):
            nonlocal current_fit
            state, o, u = fit_request(lambda st: compose_model(bid, budget, border_points, fit_now=st),
                                       current_fit, fit_target, fit_maxes)
            if state != current_fit:
                current_fit = state
                fn = getattr(store, "add_digest_cut", None)
                if record and fn is not None and bid is not None and digest_mod.fit_used(current_fit):
                    fn(sid, bid, True, reason, humans_before(bid), 0, None, "", "cut",
                       owner_model=model, window_tokens=window_tokens, fit=fit_json(current_fit))
            return o, u

        # Fit a border that was just made (or a request the provider refused for length): hide the
        # least important old parts, oldest first, and keep the chosen state on the border.
        if (made_border or fit_to is not None) and used > fit_target:
            out, used = apply_fit(base_id, "model" if made_border else "fit")

        if record and used > limit:
            if record:
                ensure_prep()
            start = (border_idx + 1) if border_idx is not None else 1
            cands = [i for i in range(start, len(body)) if body[i]["role"] == "assistant"]
            # A learned text prepared ahead describes the steps up to its last turn. When it can be used,
            # cut after it: then the closed volume holds it and the tail is short.
            if latest_human is not None and hasattr(store, "latest_volume_prep"):
                last_part = max([int(v["last_turn_id"]) for v in volumes_rows
                                  if (v["kind"] or "") == "part"
                                  and int(v["last_turn_id"]) >= int(latest_human["id"])]
                                 or [int(latest_human["id"])])
                prep_row = store.latest_volume_prep(sid, int(latest_human["id"]), last_part)
                if prep_row is not None and (prep_row["text"] or "").strip():
                    later = [i for i in cands if body[i]["id"] > int(prep_row["upto_turn_id"])]
                    if later:
                        cands = later
            new_budget = digest_mod.budget_for(limit)
            target = max(1, limit - max(500, limit // 8))
            chosen = None
            if cands:
                lo, hi = 0, len(cands) - 1
                while lo <= hi:
                    mid = (lo + hi) // 2
                    _, u = compose_model(body[cands[mid]]["id"], new_budget, all_points)
                    if u <= target and sum(size[cands[mid]:]) <= tail_limit(body[cands[mid]]["id"]):
                        chosen = cands[mid]
                        hi = mid - 1
                    else:
                        lo = mid + 1
                if chosen is None:
                    chosen = cands[-1]
                    _, u = compose_model(body[chosen]["id"], new_budget, all_points)
                    if u > limit:
                        lo_b, hi_b, fit_b = 120, new_budget, None
                        while lo_b <= hi_b:
                            mid_b = (lo_b + hi_b) // 2
                            _, u = compose_model(body[chosen]["id"], mid_b, all_points)
                            if u <= limit:
                                fit_b = mid_b
                                lo_b = mid_b + 1
                            else:
                                hi_b = mid_b - 1
                        new_budget = fit_b if fit_b is not None else 120
                if record:
                    close_volume(body[chosen]["id"], "cold" if cold else "size", cold, model, limit)
                    _record_cut(store, sid, body[chosen]["id"], humans_before(body[chosen]["id"]),
                                 "cold" if cold else "size", True, new_budget, outcome="cut", owner_model=model,
                                 window_tokens=window_tokens, fit=fit_json(current_fit))
                base_id, budget = body[chosen]["id"], new_budget
                out, used = compose_model(base_id, budget, all_points)
                out, used = apply_fit(base_id, "cold" if cold else "size")
                if record and latest_human is not None and not decided:
                    _record_cut(store, sid, latest_human["id"], humans_before(latest_human["id"]) + 1,
                                 "cold" if cold else "size", False, 0, outcome="decided")
        elif record and decide is not None and low is not None and not cold and low <= used < high and latest_human is not None and not decided:
            latest_idx = body_ids.get(latest_human["id"])
            border_after = base_id is not None and base_id >= latest_human["id"]
            if latest_idx is not None and not border_after:
                made = decide(used)
                if made is not None:
                    made_idx = body_ids.get(made)
                    if made_idx is not None and (base_id is None or made_idx > body_ids.get(base_id, -1)):
                        new_budget = digest_mod.budget_for(limit)
                        close_volume(made, "new subject", True, model, limit, closed_by="decider")
                        _record_cut(store, sid, made, humans_before(made), "decider", True, new_budget,
                                     outcome="cut", owner_model=model,
                                     window_tokens=window_tokens, fit=fit_json(current_fit))
                        base_id, budget = made, new_budget
                        out, used = compose_model(base_id, budget, all_points)
                        out, used = apply_fit(base_id, "decider")
                else:
                    _record_cut(store, sid, latest_human["id"], humans_before(latest_human["id"]) + 1,
                                 "decider", False, 0, outcome="no")
        if used > limit and latest_human is not None and window_tokens > 0 and (
                est_tokens(system) + est_tokens(latest_human["content"]) > window_tokens):
            raise ContextTooLong("the last message of the user does not fit the model window")
        final_idx = body_ids.get(base_id) if base_id is not None else None
        return out, used, (final_idx if final_idx is not None else 0)

    # the last stored border that still exists in this task
    border_row = None
    for r in sorted(rows, key=lambda x: (_row_get(x, "turn_id", 0), _row_get(x, "id", 0)), reverse=True):
        if _row_get(r, "cut", 1) and _row_get(r, "turn_id") in body_ids:
            border_row = r
            break
    border_idx = body_ids[_row_get(border_row, "turn_id")] if border_row is not None else None
    stored_budget = int(_row_get(border_row, "budget", 0) or 0) if border_row is not None else 0
    stored_view = int(_row_get(border_row, "view", 0) or 0) if border_row is not None else 0
    budget = stored_budget or digest_mod.budget_for(limit)
    current_view = stored_view
    stored_fit = None
    if border_row is not None:
        raw = _row_get(border_row, "fit", "") or ""
        if raw:
            try:
                stored_fit = json.loads(raw)
            except ValueError:
                stored_fit = None
    current_fit = digest_mod.fit_state(stored_view, stored_fit)

    border_points = all_points
    if border_row is not None:
        upto = _row_get(border_row, "points_upto", -1)
        if upto is not None and int(upto) >= 0:
            border_points = [p for p in all_points if int(p["id"]) <= int(upto)]

    def compose(idx: int | None, bud: int, points=None, view_now=None, fit_now=None):
        vw = current_view if view_now is None else view_now
        goal_text, has_digest = goal, False
        if idx is not None:
            cutoff = body[idx]["id"] if idx < len(body) else None
            covered = [t for t in turns if cutoff is None or t["id"] < cutoff]
            text = ""
            if covered:
                gs = digest_mod.groups_of(all_turns, start_id=turns[0]["id"] if turns else None, upto_id=covered[-1]["id"],
                                           points=all_points if points is None else points,
                                           cfg=digest_cfg, store=store, sid=sid)
                text = render_digest(gs, bud, current=latest_human["id"] if latest_human is not None else None,
                                      view=vw, fit=current_fit if fit_now is None else fit_now)
            if text:
                latest = next((t for t in reversed(turns) if t["role"] in ("goal", "goal_edit")), None)
                prefix = goal + "\n\n" if latest is not None and cutoff is not None and latest["id"] >= cutoff else ""
                goal_text = prefix + event("digest", text)
                has_digest = True
            elif idx > 0:                                 # never drop turns silently if the digest has no text
                told = [{"role": "user" if t["role"] == "notice" else t["role"], "content": "\n".join(x for x in (t["content"], *(said(c["function"].get("arguments")) for c in _calls(t)), *(_args(c["function"].get("arguments"))[0].get("code") or "" for c in _calls(t))) if x)} for t in body[:idx]]
                goal_text += "\n\n" + event("compaction", "The older part of the conversation in short: what you ran and how the answer began. The kernel and its variables are as you left them.\n"
                                           + blocks_mode._briefs(blocks_mode._pairs(told), bud // 8, english=True))
        return render(0 if idx is None else idx, goal_text, has_digest)

    idx = border_idx
    out, used = compose(idx, budget, border_points)
    decided = latest_human is not None and any(_row_get(r, "turn_id") == latest_human["id"] for r in rows)
    fit_maxes = {"steps": 1, "volumes": len(volumes_rows), "answers": len(all_turns),
                  "points": len(all_turns), "users": len(all_turns)}

    def apply_fit(bid: int, reason: str):
        nonlocal current_fit
        state, o, u = fit_request(lambda st: compose(bid, budget, border_points, fit_now=st),
                                   current_fit, fit_target, fit_maxes)
        if state != current_fit:
            current_fit = state
            fn = getattr(store, "add_digest_cut", None)
            if record and fn is not None and bid is not None and digest_mod.fit_used(current_fit):
                fn(sid, body[bid]["id"], True, reason, humans_before(body[bid]["id"]), 0,
                   None, "", "cut", owner_model="", window_tokens=window_tokens,
                   fit=fit_json(current_fit))
        return o, u

    if fit_to is not None and used > fit_target:
        out, used = apply_fit(idx, "fit")

    if record and used > limit:
        # size (or cold) rule fires: choose the smallest border after the old one that makes the real request fit
        if record:
            ensure_prep()
        start = (idx + 1) if idx is not None else 1
        cands = [i for i in range(start, len(body)) if body[i]["role"] == "assistant"]
        if latest_human is not None and hasattr(store, "latest_volume_prep"):
            last_part = max([int(v["last_turn_id"]) for v in volumes_rows
                              if (v["kind"] or "") == "part"
                              and int(v["last_turn_id"]) >= int(latest_human["id"])]
                             or [int(latest_human["id"])])
            prep_row = store.latest_volume_prep(sid, int(latest_human["id"]), last_part)
            if prep_row is not None and (prep_row["text"] or "").strip():
                later = [i for i in cands if body[i]["id"] > int(prep_row["upto_turn_id"])]
                if later:
                    cands = later
        new_budget = digest_mod.budget_for(limit)
        target = max(1, limit - max(500, limit // 8))   # a reserve, so the next steps do not force another cut at once
        chosen = None
        if cands:
            lo, hi = 0, len(cands) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                _, u = compose(cands[mid], new_budget)
                if u <= target and sum(size[cands[mid]:]) <= tail_limit(body[cands[mid]]["id"]):   # deep enough to be rare; shorter with learned text
                    chosen = cands[mid]
                    hi = mid - 1
                else:
                    lo = mid + 1
            if chosen is None:
                chosen = cands[-1]                        # the smallest live part; try a smaller digest budget too
                _, u = compose(chosen, new_budget)
                if u > limit:
                    lo_b, hi_b, fit_b = 120, new_budget, None
                    while lo_b <= hi_b:
                        mid_b = (lo_b + hi_b) // 2
                        _, u = compose(chosen, mid_b)
                        if u <= limit:
                            fit_b = mid_b
                            lo_b = mid_b + 1
                        else:
                            hi_b = mid_b - 1
                    new_budget = fit_b if fit_b is not None else 120
            if record:
                close_volume(body[chosen]["id"], "cold" if cold else "size", cold, "", limit)
                _record_cut(store, sid, body[chosen]["id"], humans_before(body[chosen]["id"]),
                             "cold" if cold else "size", True, new_budget, outcome="cut",
                             window_tokens=window_tokens, fit=fit_json(current_fit))
            idx, budget = chosen, new_budget
            out, used = compose(idx, budget)
            out, used = apply_fit(idx, "cold" if cold else "size")
            if record and latest_human is not None and not decided:
                _record_cut(store, sid, latest_human["id"], humans_before(latest_human["id"]) + 1,
                             "cold" if cold else "size", False, 0, outcome="decided")
    elif record and decide is not None and low is not None and not cold and low <= used < high and latest_human is not None and not decided:
        latest_idx = body_ids.get(latest_human["id"])
        border_after = idx is not None and body[idx]["id"] >= latest_human["id"]
        if latest_idx is not None and not border_after:
            made = decide(used)
            if made is not None:
                made_idx = body_ids.get(made)
                if made_idx is not None and (idx is None or made_idx > idx):
                    new_budget = digest_mod.budget_for(limit)
                    close_volume(made, "new subject", True, "", limit, closed_by="decider")
                    _record_cut(store, sid, made, humans_before(made), "decider", True, new_budget,
                                 outcome="cut", window_tokens=window_tokens, fit=fit_json(current_fit))
                    idx, budget = made_idx, new_budget
                    out, used = compose(idx, budget)
                    out, used = apply_fit(idx, "decider")
            else:
                _record_cut(store, sid, latest_human["id"], humans_before(latest_human["id"]) + 1,
                             "decider", False, 0, outcome="no")
    if used > limit and latest_human is not None and window_tokens > 0 and (
            est_tokens(system) + est_tokens(latest_human["content"]) > window_tokens):
        raise ContextTooLong("the last message of the user does not fit the model window")
    return out, used, (idx if idx is not None else 0)

def _quiet(store, sid: str) -> int:
    """Replies without a call since the last call or word of the user."""
    n = 0
    for t in reversed(store.turns(sid)):
        if t["role"] in ("goal", "goal_edit", "user", "observation") or t["role"] == "notice" and t["content"].startswith("GO ON:"):
            break
        n += t["role"] == "assistant"
    return n


def handle(cfg, store, sid: str, text: str, thought: str, calls: list, source: str, kernel: Kernel, cut: bool = False, guard=None, model: str = ""):
    """cut: the reply ran into the limit of its length, so its last call is not whole.
    model: who wrote this reply, kept with the turn so its thought never goes to another model."""
    from . import transcript
    from .engine import Outcome
    out = Outcome(*_handle(cfg, store, sid, text, thought, calls, source, kernel, cut, guard=guard, model=model))
    try:
        transcript.save(cfg.home, store, sid)
    except OSError:
        pass
    return out


def _handle(cfg, store, sid, text, thought, calls, source, kernel, cut=False, guard=None, model: str = "") -> tuple:
    from .engine import at_limit
    from .tasks import report_rel
    turn = store.add_turn(sid, "assistant", text, source, model=model)
    store.set_calls(turn, json.dumps(calls, ensure_ascii=False) if calls else "", thought)
    task = store.task_at(sid)
    if calls:
        shown, step, code = [], None, 0
        for c in calls:
            name, raw = c["function"].get("name"), c["function"].get("arguments")
            a, wrong = _args(raw)
            src, note, ms = a.get("code") if not wrong else str(raw), "", 0
            step = store.add_step(sid, turn, src, next((x.strip() for x in (text or said(raw) or src).split("\n") if x.strip()), ""))
            if name != "ipython":
                code, res = 1, f"Error: unknown tool '{name}'. Available: ipython."
            elif cut and c is calls[-1]:                       # also when its JSON happens to be whole
                code, res = 1, CUT
            elif wrong:
                code, res = 1, f"Error: invalid JSON arguments for tool 'ipython': {wrong}\nThe call was skipped. Retry with a complete JSON object."
            elif task is None or task["status"] == "closed":
                code, res = 1, "Error: there is no open task, nothing was run. Wait for the user."
            else:
                refused = guard.check(src, said(raw)) if guard is not None else None
                if refused is not None:
                    code, res, ms, note = 1, refused, 0, ""
                else:
                    t = a.get("timeout")
                    t = min(TIMEOUT_MAX, max(1, t)) if isinstance(t, (int, float)) and not isinstance(t, bool) else TIMEOUT
                    code, res, ms, note = kernel.execute(src, t)
                res = clip(res)
                store.save_kernel_state(sid, kernel.names)
            obs = store.add_turn(sid, "observation", res, "harness")
            store.finish_step(step, code, obs, ms)
            if note:
                store.add_turn(sid, "notice", event("recovery", note), "harness")
            shown.append(res + ("\n" + note if note else ""))
        return ("limit" if at_limit(cfg, store, sid) else "ran", "[ipython]\n" + "\n".join(shown), step, code)
    if task is None:
        return ("talk",)
    if task["status"] == "closed":
        return ("done", "")
    n, stuck = _quiet(store, sid), "limit"
    nudge = CUT if cut else EMPTY if not text.strip() else PLAN if n == 1 and looks_like_plan(text) else ""
    if not nudge:
        res = kernel.check()
        if res is None:
            return ("talk",)                                   # no check of the user's: the answer goes to the user, who closes the task or goes on
        if res[0]:
            path = cfg.home / "logs" / f"{sid}_{Path(report_rel(task)).name}"      # not in the workspace: a link planted there by a shell would lead the write out of it
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + "\n", encoding="utf-8")
            store.save_report(task["id"], str(path), text)
            store.set_task_status(task["id"], "closed")
            store.set_status(sid, "done")
            return ("done", clip(res[1]))
        nudge = f"The task is not complete: {HUMAN}, the user's check, fails. Its output:\n{clip(res[1])}"
    store.add_turn(sid, "notice", event("nudge", nudge), "harness")
    return (stuck if n >= NUDGES else "rejected", nudge)
