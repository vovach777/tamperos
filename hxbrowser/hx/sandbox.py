"""Running one step of model code.

Layers, from strongest to weakest:
  1. Process: `python -I -B -X utf8`, cwd = workspace, a minimal environment (no API keys,
     no PYTHON* vars), TEMP/HOME pointed into the workspace, timeout that kills the whole tree.
  2. Location: keys, bridge token and harness.db live in HOME, outside the workspace.
  3. Guardrail: a PEP 578 audit hook installed before model code runs. It refuses writes outside
     the workspace, reads/listing of HOME (except the own workspace), process spawning other than
     `python -m pip`, ctypes, and the gc/frame introspection that could reach the hook itself.

Honest limits of layer 3: audit hooks are not a security boundary. C extensions (and anything pip
installs, since pip runs in a child process without the hook) can touch the disk directly. It stops
accidents and naive prompt-injected code; against a hostile model use OS isolation (a separate
low-privilege Windows user / AppContainer, or a container) — see SPEC.md.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# Runs inside the child BEFORE model code. Kept as a string so the model cannot edit it.
BOOT = r'''
import sys, os, json
def _install(ws, home, flags):
    import os.path as P
    norm = lambda p: P.normcase(P.realpath(p))
    WS = norm(ws); HOME = norm(home); EXE = norm(sys.executable)
    LIBS = tuple(norm(p) for p in flags.get("libs", []))
    SECRET_NAMES = ("." + "secret", "." + "env", "bridge.token")
    def inside(p, root):
        return p == root or p.startswith(root + os.sep)
    def path_of(a):
        if isinstance(a, int) or a is None:
            return None
        if isinstance(a, bytes):
            a = os.fsdecode(a)
        if hasattr(a, "__fspath__"):
            a = os.fspath(a)
        if not isinstance(a, str):
            return None
        if a == ":memory:" or a == "":
            return None
        return norm(a)
    def deny(ev, what):
        raise PermissionError(f"[hx sandbox] {ev}: {what} is outside your workspace")
    SYSTEM = [norm(d) for d in {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, P.dirname(os.__file__)} if len(norm(d)) > 3]
    SYSTEM += [norm(d) for d in ([os.environ.get("SystemRoot") or "C:\\Windows"] if os.name == "nt" else
                                 ["/usr", "/lib", "/lib64", "/etc", "/dev", "/proc/self", "/proc/%d" % os.getpid(), "/proc/cpuinfo", "/proc/meminfo", "/sys", "/System", "/Library"])]
    def check_read(ev, a):
        p = path_of(a)
        if p is None:
            return
        if P.basename(p) in SECRET_NAMES and not inside(p, WS):
            deny(ev, a)
        if inside(p, WS) or any(inside(p, L) for L in LIBS):
            return
        # 0.2.5: everything else is closed too, not only the harness folder. Network is open to a step, so what it can read
        # it can send away. Left open: Python itself and the system's own directories (time zones, fonts, certificates)
        if inside(p, HOME) or not any(inside(p, d) for d in SYSTEM):
            deny(ev, a)
    RO_TMP = norm(P.join(ws, ".tmp"))
    KEEP = {norm(P.join(ws, x)) for x in flags.get("protected", [])}
    def check_write(ev, a, db=False):
        p = path_of(a)
        if p == norm(os.devnull):
            return
        if p is None:
            return
        if not inside(p, WS):
            deny(ev, a)
        if p in KEEP:
            raise PermissionError(f"[hx sandbox] {ev}: {a} was given by the user and is protected")
        # node checks run read-only: they may look at the workspace, not change it (temp files and
        # opening a sqlite DB are allowed; sqlite's own writes happen in C, below this hook)
        if flags.get("read_only") and not db and not inside(p, RO_TMP):
            raise PermissionError(f"[hx sandbox] {ev}: {a}: a check is read-only, it must not change the workspace")
        if flags.get("allow_browser") and any(inside(p, d) for d in (norm(P.join(ws, ".pw-browsers")), norm(P.join(ws, ".venv")))):
            raise PermissionError(f"[hx sandbox] {ev}: {a} is managed by pip/playwright, not writable from a step")
    WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    PATH_WRITE = {"os.remove": (0,), "os.rename": (0, 1), "os.mkdir": (0,), "os.rmdir": (0,),
                  "os.chmod": (0,), "os.chown": (0,), "os.link": (0, 1), "os.symlink": (0, 1),
                  "os.truncate": (0,), "os.utime": (0,), "os.chflags": (0,), "os.lchflags": (0,),
                  "shutil.rmtree": (0,), "shutil.move": (0, 1), "shutil.copyfile": (1,),
                  "shutil.copytree": (1,), "shutil.chown": (0,)}
    DENY = {"os.system", "os.exec", "os.spawn", "os.fork", "os.forkpty",
            "os.startfile", "os.kill", "os.killpg", "sys._current_frames",
            "gc.get_objects", "gc.get_referrers", "gc.get_referents", "sys.settrace", "sys.setprofile",
            "cpython.PyInterpreterState_Clear"}
    if flags.get("deny_ctypes", True):
        DENY |= {"ctypes.dlopen", "ctypes.dlsym", "ctypes.dlsym/handle", "ctypes.addressof",
                 "ctypes.string_at", "ctypes.wstring_at", "ctypes.cdata", "ctypes.call_function"}
    allow_pip = bool(flags.get("allow_pip", True))
    allow_browser = bool(flags.get("allow_browser", False))
    allow_gcc = bool(flags.get("allow_gcc", False))
    def is_gcc(argv):
        # the compiler, and what stands in the workspace (what it built)
        if not allow_gcc or not argv or isinstance(argv, str):
            return False
        exe = os.fspath(argv[0])
        return exe in ("gcc", "cc", "/usr/bin/gcc", "/usr/bin/cc") or (os.sep in exe and inside(norm(exe), WS) and not inside(norm(exe), PROTECTED[1]))
    # Browser binaries may only come from places the model's own process cannot write to
    # (pip / playwright-install write them from child processes, which run without this hook).
    EXEC_DIRS = (norm(P.join(ws, ".pw-browsers")),)
    PROTECTED = (norm(P.join(ws, ".pw-browsers")), norm(P.join(ws, ".venv")))
    def is_pip(argv):
        try:
            argv = [os.fspath(x) for x in argv]
        except TypeError:
            return False
        if len(argv) >= 3 and norm(argv[0]) == EXE and argv[1] == "-m" and argv[2] == "pip":
            return allow_pip
        if not allow_browser or not argv:
            return False
        if len(argv) >= 3 and norm(argv[0]) == EXE and argv[1] == "-m" and argv[2] == "playwright":
            return True
        exe = norm(argv[0])
        if any(inside(exe, d) for d in EXEC_DIRS):
            return True
        # Playwright's bundled node driver lives in the venv's site-packages
        # (or in the interpreter's own prefix, which the step cannot write to, when there is no session venv)
        return (inside(exe, norm(P.join(ws, ".venv"))) or inside(exe, norm(sys.prefix))) and (os.sep + "playwright" + os.sep + "driver" + os.sep) in exe
    def hook(ev, args):
        if ev == "open":
            path, mode, fl = (tuple(args) + (None, None, None))[:3]
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                      (isinstance(fl, int) and fl & WRITE_FLAGS)
            (check_write if writing else check_read)(ev, path)
        elif ev in ("os.listdir", "os.scandir", "glob.glob", "os.chdir"):
            if args:
                check_read(ev, args[0])
        elif ev == "sqlite3.connect":
            db = args[0] if args else None
            if isinstance(db, str) and db.startswith("file:"):
                deny(ev, "sqlite URI")
            check_write(ev, db, db=True)
        elif ev in PATH_WRITE:
            for i in PATH_WRITE[ev]:
                if i < len(args):
                    check_write(ev, args[i])
        elif ev == "subprocess.Popen":
            argv = args[1] if isinstance(args[1], (list, tuple)) else [args[0] or ""]
            if not is_pip(argv) and not is_gcc(argv):
                raise PermissionError("[hx sandbox] subprocess: only `python -m pip`" + (" and Playwright" if allow_browser else "") + (", gcc and programs in the workspace" if allow_gcc else "") + " are allowed")
        elif ev == "os.posix_spawn":   # subprocess uses it under the hood
            if not (len(args) > 1 and (is_pip(args[1]) or is_gcc(args[1]))):
                raise PermissionError("[hx sandbox] posix_spawn: only `python -m pip` is allowed")
        elif ev == "_winapi.CreateProcess":
            cmd = str(args[1] if len(args) > 1 else "")
            c = cmd.lower().replace('"', "")
            ok = norm(sys.executable).lower() in c and ((allow_pip and " -m pip" in c) or (allow_browser and " -m playwright" in c))
            ok = ok or (allow_browser and (norm(P.join(ws, ".pw-browsers")).lower() in c or
                                           (norm(P.join(ws, ".venv")).lower() in c and "playwright" in c and "driver" in c)))
            if not ok:
                raise PermissionError("[hx sandbox] CreateProcess: process not allowed")
        elif ev == "ctypes.dlopen" and args and args[0] is None and not hasattr(sys.modules.get("ctypes"), "pythonapi"):
            pass                       # `import ctypes` itself asks for the handle of the running program (Linux, Python 3.11 and 3.12); once, while it is being imported
        elif ev in DENY:
            raise PermissionError(f"[hx sandbox] {ev} is not allowed")
    sys.addaudithook(hook)
_step, _ws, _home, _flags = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.dont_write_bytecode = True
sys.path.insert(0, _ws)
for _l in _flags.get("libs", []):
    sys.path.append(_l)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
_install(_ws, _home, _flags)
del _install
with open(_step, "r", encoding="utf-8-sig") as _f:
    _src = _f.read()
sys.argv = [_step]
_g = {"__name__": "__main__", "__file__": _step, "__builtins__": __builtins__}
del _f, _ws, _home, _flags
exec(compile(_src, _step, "exec"), _g)
'''


@dataclass
class StepResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False

    def observation(self, limit: int) -> str:
        from .protocol import clip_output
        head = "=== TIMEOUT: killed by harness ===" if self.timed_out else f"=== EXIT CODE: {self.exit_code} ==="
        body = self.stdout
        if self.stderr.strip():
            body += ("\n" if body and not body.endswith("\n") else "") + "--- STDERR ---\n" + self.stderr
        return head + "\n" + clip_output(body, limit)


STDLIB_DIR = Path(__file__).resolve().parent / "stdlib"


def library_dirs(home: Path) -> list[Path]:
    """Read-only shared library: built-in hx/stdlib (hxtools) + HOME/lib (helpers promoted by a human).
    Readable and importable from every step; never writable from a step."""
    lib = Path(home).resolve() / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    return [STDLIB_DIR, lib]


def minimal_env(ws: Path) -> dict:
    tmp = ws / ".tmp"
    tmp.mkdir(exist_ok=True)
    env = {"PATH": os.environ.get("PATH", ""), "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
           "HOME": str(ws), "USERPROFILE": str(ws), "APPDATA": str(ws / ".appdata"),
           "LOCALAPPDATA": str(ws / ".appdata"), "PIP_CACHE_DIR": str(ws / ".pip-cache"),
           "PIP_DISABLE_PIP_VERSION_CHECK": "1", "LANG": "C.UTF-8", "PYTHONUTF8": "1",
           "PLAYWRIGHT_BROWSERS_PATH": str(ws.parent.parent / ".pw-browsers")}   # one download for all sessions
    if os.name == "nt":
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"):
            if k in os.environ:
                env[k] = os.environ[k]
    # proxies are needed for pip on some networks; they carry no harness secrets
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
              "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def ensure_venv(ws: Path, name: str = ".venv") -> Path:
    """Create the session venv. A half-made venv (e.g. Debian without python3-venv: python is
    there, pip is not) is removed, so the next call retries instead of silently using it."""
    import shutil
    venv = ws / name
    exe = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    marker = venv / ".hx_ok"
    if exe.exists() and marker.exists():
        return exe
    if venv.exists():
        shutil.rmtree(venv)
    r = subprocess.run([sys.executable, "-m", "venv", str(venv)], capture_output=True, text=True)
    if r.returncode != 0:
        shutil.rmtree(venv, ignore_errors=True)
        raise RuntimeError("could not create the venv (on Debian/Ubuntu: apt install python3-venv), "
                           "or set use_session_venv=false in config.json.\n" + (r.stderr or r.stdout).strip()[-800:])
    marker.write_text("ok", encoding="utf-8")
    return exe


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        proc.kill()


def run_step(code: str, ws: Path, home: Path, python: str, step_no: int, *,
             timeout_s: int = 180, allow_pip: bool = True, deny_ctypes: bool = True,
             allow_browser: bool = False, browser: str = "", script_name: str | None = None,
             read_only: bool = False, protected: tuple = (), allow_gcc: bool = False) -> StepResult:
    ws = Path(ws).resolve()
    hx_dir = ws / ".hx"
    hx_dir.mkdir(parents=True, exist_ok=True)
    step_path = hx_dir / (script_name or f"step_{step_no:04d}.py")
    step_path.write_text(code, encoding="utf-8")
    flags = json.dumps({"allow_pip": allow_pip, "deny_ctypes": deny_ctypes, "allow_browser": allow_browser, "allow_gcc": allow_gcc,
                        "read_only": read_only, "protected": list(protected), "libs": [str(p) for p in library_dirs(Path(home))]})
    argv = [python, "-I", "-B", "-X", "utf8", "-c", BOOT, str(step_path), str(ws), str(Path(home).resolve()), flags]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    t0 = time.monotonic()
    env = minimal_env(ws)
    if allow_browser and browser:
        env["HX_BROWSER"] = browser
    proc = subprocess.Popen(argv, cwd=str(ws), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        out, err = proc.communicate()
    dur = int((time.monotonic() - t0) * 1000)
    dec = lambda b: (b or b"").decode("utf-8", errors="replace")
    stderr = dec(err).replace(BOOT, "<hx boot>")
    return StepResult(proc.returncode if not timed_out else -1, dec(out), stderr, dur, timed_out)
