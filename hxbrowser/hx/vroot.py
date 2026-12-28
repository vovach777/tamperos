"""The contract "rlm" without a jail, on any system: the model sees a small Linux of its own. / is a folder of the workspace, /home/user the workspace itself.

    python vroot.py kernel|python|sh <workspace> <options, JSON> [arguments]

Two layers, both put in before any code of the model runs:
1. The functions of Python that take a path (open, os.*, sqlite3.connect, ...) are replaced by ones that turn the model's path into the real one and back.
   subprocess starts Python and the shell commands (hx/pysh.py) again through this file, so they see the same.
2. An audit hook refuses what went past them: a real path outside of the workspace, a program that is not allowed, the network.
It is a fence against mistakes, not a wall against an enemy: code in C (ctypes is closed, but not every extension) can go around both. On Linux the jail is the strong one.

    /home/user  the workspace        /tmp   <workspace>/.tmp        /usr, /etc, ... of a Linux or a Mac and Python itself: as they are, read only
    any other   <workspace>/.root/..."""
import builtins
import io
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
import types

HOME, TMP = "/home/user", "/tmp"
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"      # what the model sees; programs are looked for in the real one
ME = __file__                                  # Python takes __file__ away before it calls the excepthook
DEVICES = ("null", "zero", "full", "random", "urandom", "tty", "fd", "stdin", "stdout", "stderr")
T = threading.local()                          # .raw: inside of this file, paths are real; .ok: a process this file has looked at


class Raw:
    def __enter__(self): self.was, T.raw = getattr(T, "raw", False), True
    def __exit__(self, *_): T.raw = self.was


def user():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return "user"


def who(sh, st, io, args):
    """whoami, id, hostname, uname, readlink: only here, in the jail the real ones are used"""
    name, rest = args[0], args[1:]
    uid, gid = (os.getuid(), os.getgid()) if hasattr(os, "getuid") else (1000, 1000)
    if name == "readlink":
        code = 0
        for x in (x for x in rest if not x.startswith("-")):
            p = st.path(x)
            if any(re.fullmatch(r"-[femn]+", a) for a in rest):
                io.out(os.path.realpath(p) + "\n")
            elif os.path.islink(p):
                io.out(os.readlink(p) + "\n")
            else:
                code = 1
        return code
    if name == "id":
        told = {"-u": str(uid), "-g": str(gid), "-un": user(), "-gn": user()}
        text = told.get("".join(rest)) if rest else f"uid={uid}({user()}) gid={gid}({user()}) groups={gid}({user()})"
    elif name == "uname":
        parts = {"s": "Linux", "n": "hx", "r": "6.8.0", "v": "#1 SMP", "m": "x86_64", "o": "GNU/Linux"}
        flags = "".join(x.lstrip("-") for x in rest) or "s"
        text = " ".join(v for k, v in parts.items() if k in flags or "a" in flags) if set(flags) <= set("asnrvmpio") else None
    else:
        text = None if rest else user() if name == "whoami" else "hx"
    if text is None:
        io.err(f"{name}: {' '.join(rest)}: not supported here\n")
        return 2
    io.out(text + "\n")
    return 0


def under(p, root): return p == root or p.startswith(root if root.endswith(("/", "\\")) else root + ("\\" if "\\" in root else "/"))


class Map:
    """The path of the model <-> the real one"""

    def __init__(self, ws, nt=os.name == "nt", system=(), cwd=lambda: HOME):
        self.nt, self.P, self.ws, self.cwd = nt, ntpath if nt else posixpath, ws, cwd
        self.system = [self.P.normcase(x) for x in system]

    def to(self, p):
        q = p.replace("\\", "/") if self.nt else p
        if not q or self.nt and q.lower() == "nul":
            return p
        drive = self.P.splitdrive(p)[0] if self.nt else ""
        if not q.startswith("/") and not drive:
            if ".." not in q.split("/"):
                return p                       # the real folder is the same one
            q = posixpath.join(self.cwd(), q)
            drive = self.P.splitdrive(q)[0] if self.nt else ""
        full = self.P.normpath(q)
        if under(self.P.normcase(full), self.P.normcase(self.ws)) or any(under(self.P.normcase(full), x) for x in self.system):
            return full if q != p else p
        n = posixpath.normpath(q[len(drive):])
        n = "/" + n.lstrip("/")
        end = "/" if q.endswith("/") and n != "/" else ""
        for v, r in ((HOME, self.ws), (TMP, self.P.join(self.ws, ".tmp"))):
            if under(n, v):                    # C:\\home\\user\\x comes from os.path.abspath of Windows
                return (self.P.join(r, *n[len(v):].strip("/").split("/")) if len(n) > len(v) else r) + end
        if drive:
            return p                           # a real place: the hook says no
        if n.startswith("/dev/") and n.split("/")[2] in DEVICES:
            return "nul" if self.nt and n == "/dev/null" else n
        return (self.P.join(self.ws, ".root", *n.strip("/").split("/")) if n != "/" else self.P.join(self.ws, ".root")) + end

    def back(self, p):
        n, ws = self.P.normcase(p), self.P.normcase(self.ws)
        for r, v in ((self.P.join(ws, ".tmp"), TMP), (self.P.join(ws, ".root"), ""), (ws, HOME)):
            if under(n, self.P.normcase(r)):
                rest = p[len(r):]
                return v + (rest.replace("\\", "/") if self.nt else rest) or "/"
        return p


def install(ws, opts, sh, py):
    """sh, py: how the shell and Python are started again through this file"""
    import pysh
    norm = lambda p: os.path.normcase(os.path.realpath(p))
    nt, WS, HX, EXE = os.name == "nt", norm(ws), norm(opts["home"]), sys.executable
    system = [norm(d) for d in {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, os.path.dirname(os.__file__)} if len(norm(d)) > 4]
    system += [norm(os.environ.get("SystemRoot") or "C:\\Windows")] if nt else [x for d in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/etc", "/sys", "/System", "/Library", "/private/etc", "/private/var/db") for x in {d, norm(d)}]
    ENV = norm(os.path.join(opts["home"], "env"))                 # the packages of the user: the one folder of hx that may be read
    keep = {norm(os.path.join(ws, x)) for x in opts.get("keep", ())}
    gcc = ("gcc", "cc", "g++", "c++") if opts.get("gcc") else ()
    getcwd = os.getcwd
    m = Map(os.path.realpath(ws), system=[*system, *(() if nt else ("/proc",))], cwd=lambda: m.back(getcwd()))
    for d in (".tmp", ".root/tmp", ".root/home/user"):
        os.makedirs(os.path.join(ws, d), exist_ok=True)
    pids, folders = {os.getpid()}, {}          # folders: descriptor -> the real path of an open folder

    def path(p, fd=None):
        """The real path of an argument; a descriptor stays what it is"""
        if p is None or isinstance(p, int) or getattr(T, "raw", False):
            return p
        p = os.fspath(p)
        s = os.fsdecode(p)
        if fd is not None and not os.path.isabs(s):
            if fd not in folders:
                raise PermissionError(13, "[hx] this folder descriptor is not known", s)
            r = os.path.join(folders[fd], s)
        else:
            r = m.to(s)
        return os.fsencode(r) if isinstance(p, bytes) else r

    new = {}                                   # id of the original -> (original, what stands for it)

    def put(f, g):
        g.__name__, g.__doc__ = getattr(f, "__name__", "f"), getattr(f, "__doc__", None)
        new[id(f)] = f, g

    def told(e, p):
        """An error speaks of the path the model gave"""
        if e.filename is not None:
            e.filename = p
        return e

    def one(f, name="path", default=None):
        def g(*a, **k):
            if getattr(T, "raw", False):
                return f(*a, **k)
            a = list(a)
            p = a[0] if a else k.pop(name, default)
            fd = k.pop("dir_fd", None)
            try:
                return f(path(p, fd), *a[1:], **k) if p is not None else f(**k)
            except OSError as e:
                raise told(e, p)
        put(f, g)
        return g

    def two(f):
        def g(src, dst, *a, **k):
            if getattr(T, "raw", False):
                return f(src, dst, *a, **k)
            both = k.pop("dir_fd", None)       # os.symlink has one, for dst
            x, y = k.pop("src_dir_fd", None), k.pop("dst_dir_fd", both)
            try:
                s = os.fsdecode(os.fspath(src))
                real = src if f is symlink and not os.path.isabs(s) else path(src, x)
                if f is symlink and real is src and not under(norm_(os.path.join(os.path.dirname(os.path.abspath(os.fsdecode(path(dst, y)))), s)), WS):
                    raise PermissionError(1, "[hx] a link out of your files is not allowed")
                return f(real, path(dst, y), *a, **k)
            except OSError as e:
                if e.filename is not None:
                    e.filename = src
                if e.filename2 is not None:
                    e.filename2 = dst
                raise
        put(f, g)

    def norm_(p):
        with Raw():
            return norm(p)

    symlink = getattr(os, "symlink", None)
    for n in ("stat", "lstat", "mkdir", "rmdir", "remove", "unlink", "chmod", "lchmod", "chown", "lchown", "utime", "access", "truncate", "chdir", "statvfs", "mkfifo", "chflags", "lchflags", "getxattr", "listxattr", "setxattr", "removexattr"):
        if hasattr(os, n):
            one(getattr(os, n))
    own = lambda p: not isinstance(p, int) and norm_(os.fsdecode(p) or ".") == WS      # our two folders are not shown in /home/user
    hidden = (".tmp", ".root", b".tmp", b".root")
    listdir = os.listdir

    def list_dir(path_=".", **k):
        p = k.pop("path", path_)
        p = "." if p is None else p
        if getattr(T, "raw", False):
            return listdir(p)
        r = path(p)
        try:
            names = listdir(r)
        except OSError as e:
            raise told(e, p)
        return [n for n in names if n not in hidden] if own(r) else names
    put(listdir, list_dir)
    for n in ("rename", "replace", "link", "symlink"):
        if hasattr(os, n):
            two(getattr(os, n))
    os_open, scandir, readlink, realpath, abspath = os.open, os.scandir, getattr(os, "readlink", None), os.path.realpath, os.path.abspath

    def open_fd(p, flags, mode=0o777, *, dir_fd=None):
        if getattr(T, "raw", False):
            return os_open(p, flags, mode)
        r = path(p, dir_fd)
        try:
            fd = os_open(r, flags, mode)
        except OSError as e:
            raise told(e, p)
        with Raw():
            if os.path.isdir(r):
                folders[fd] = os.path.abspath(os.fsdecode(r))
            else:
                folders.pop(fd, None)
        return fd
    put(os_open, open_fd)
    one(io.open, "file")
    if hasattr(io, "open_code"):
        one(io.open_code)

    class Entry:
        """os.DirEntry with the path of the model"""

        def __init__(self, e, top): self._e, self.name, self.path = e, e.name, e.name if top is None else os.path.join(top, e.name)
        def __fspath__(self): return self.path
        def __repr__(self): return f"<DirEntry {self.name!r}>"
        def is_dir(self, *, follow_symlinks=True): return self._e.is_dir(follow_symlinks=follow_symlinks)
        def is_file(self, *, follow_symlinks=True): return self._e.is_file(follow_symlinks=follow_symlinks)
        def is_symlink(self): return self._e.is_symlink()
        def is_junction(self): return self._e.is_junction() if hasattr(self._e, "is_junction") else False
        def stat(self, *, follow_symlinks=True): return self._e.stat(follow_symlinks=follow_symlinks)
        def inode(self): return self._e.inode()

    class Scan:
        def __init__(self, it, top, skip): self.it, self.top, self.skip = it, top, skip
        def __iter__(self): return self
        def __next__(self):
            e = next(self.it)
            while e.name in self.skip:
                e = next(self.it)
            return Entry(e, self.top)
        def __enter__(self): return self
        def __exit__(self, *_): self.it.close()
        def close(self): self.it.close()

    def scan(path_=".", **k):
        p = k.pop("path", path_)
        p = "." if p is None else p
        if getattr(T, "raw", False):
            return scandir(p)
        try:
            r = path(p)
            return Scan(scandir(r), None if isinstance(p, int) else os.fspath(p), hidden if own(r) else ())
        except OSError as e:
            raise told(e, p)
    put(scandir, scan)
    put(getcwd, lambda: getcwd() if getattr(T, "raw", False) else m.back(getcwd()))
    put(os.getcwdb, lambda: os.fsencode(os.getcwd()))
    if readlink:
        def read_link(p, *, dir_fd=None):
            if getattr(T, "raw", False):
                return readlink(p)
            try:
                r = readlink(path(p, dir_fd))
            except OSError as e:
                raise told(e, p)
            return os.fsencode(m.back(os.fsdecode(r))) if isinstance(r, bytes) else m.back(r)
        put(readlink, read_link)
    if nt:                                     # these are C there and do not go through os.stat
        for n in ("exists", "lexists", "isfile", "isdir", "islink", "isjunction", "ismount"):
            if hasattr(os.path, n):
                one(getattr(os.path, n))

        def real_path(p, **k):
            if getattr(T, "raw", False):
                return realpath(p, **k)
            with Raw():
                r = realpath(m.to(os.fspath(p)), **k)
            return m.back(r)

        def abs_path(p):
            if getattr(T, "raw", False):
                return abspath(p)
            p = os.fspath(p)
            return p if ntpath.splitdrive(p)[0] else posixpath.normpath(posixpath.join(m.cwd(), p.replace("\\", "/")))
        put(realpath, real_path)
        put(abspath, abs_path)
    if "sqlite3" in sys.modules:
        one(sys.modules["sqlite3"].connect, "database")

    # -- processes

    popen = subprocess.Popen
    quote = lambda a: " ".join("'" + os.fsdecode(os.fspath(x)).replace("'", "'\\''") + "'" for x in a)

    full = lambda p: (p or PATH).replace(PATH, opts["path"])
    which = shutil.which
    put(which, lambda cmd, mode=os.F_OK | os.X_OK, path=None: which(cmd, mode, full(path or os.environ.get("PATH"))))

    def outside(args, env, cwd):
        """A real program: its arguments and variables get real paths, it knows nothing of ours"""
        rx = re.compile(r"^(-[A-Za-z]{1,2}|[^=/]*=)?(" + HOME + "|" + TMP + r")(?=/|$)(.*)$", re.S)
        turn = lambda x, f: (lambda t: (t[1] or "") + f(m.to(t[2] + t[3])) if t else x)(rx.match(x))
        env = {k: turn(v, str) for k, v in (os.environ if env is None else env).items()}
        env["PATH"] = full(env.get("PATH"))

        def near(p):
            """From the folder it starts in: what it prints then has no real path in it"""
            here = os.path.realpath(path(cwd) if cwd is not None else getcwd())
            return os.path.relpath(p, here) if under(norm(here), WS) else p
        return [args[0], *(turn(os.fsdecode(os.fspath(x)), near) for x in args[1:])], env

    def plan(args, exe, shell, env, cwd):
        """(argv, env)"""
        if isinstance(args, (str, bytes)) or hasattr(args, "__fspath__"):
            args = [os.fsdecode(args)]
            shell = shell or nt
        args = [os.fsdecode(os.fspath(x)) for x in args]
        if shell:
            return [*sh, args[0] if len(args) == 1 else quote(["bash", "-c", *args])], env
        name = os.fsdecode(os.fspath(exe)) if exe else args[0]
        base = posixpath.basename(name.replace("\\", "/") if nt else name)
        base = base.lower().removesuffix(".exe") if nt else base
        plain = "/" not in name and "\\" not in name or name.startswith(("/bin/", "/usr/bin/", "/usr/local/bin/"))
        if name == EXE or plain and re.fullmatch(r"python(3(\.\d+)?)?", base):
            return [*py, *args[1:]], env
        if plain and base in pysh.TOOLS:
            return [*sh, quote([base, *args[1:]])], env
        with Raw():
            if plain:
                where = which(base, path=full((env or os.environ).get("PATH")))
                if not where:
                    raise FileNotFoundError(2, "No such file or directory", name)
                ok = base in gcc
            else:
                where = m.to(name if name.startswith("/") or nt and ntpath.splitdrive(name)[0] else posixpath.join(m.cwd(), name))
                where = where + ".exe" if nt and not os.path.exists(where) and os.path.exists(where + ".exe") else where
                if not os.path.exists(where):
                    raise FileNotFoundError(2, "No such file or directory", name)
                ok = bool(gcc) and (under(norm(where), WS) or any(norm(where) == norm(x) for x in (which(g, path=opts["path"]) for g in gcc) if x))
                if under(norm(where), WS):
                    with open(where, "rb") as f:
                        top = f.read(200).split(b"\n")[0]
                    if top.startswith(b"#!"):
                        if not nt and not os.access(where, os.X_OK):
                            raise PermissionError(13, "Permission denied", name)
                        if re.search(rb"[/ ]python", top):
                            return [*py, name, *args[1:]], env
                        if re.search(rb"[/ ](ba|da)?sh\b", top):
                            return [*sh, quote(["bash", name, *args[1:]])], env
                        ok = False
        if not ok:
            raise PermissionError(13, "[hx] this program is not allowed here, only Python and the shell commands" + (", gcc and what it built" if gcc else ""), name)
        args, env = outside([where, *args[1:]], env, cwd)
        return args, env

    class Popen(popen):
        def __init__(self, args, bufsize=-1, executable=None, stdin=None, stdout=None, stderr=None, preexec_fn=None, close_fds=True, shell=False, cwd=None, env=None, **k):
            given = args
            if getattr(T, "raw", False):
                T.ok = True
            else:
                args, env = plan(args, executable, shell, env, cwd)
                executable, shell = None, False
                if nt and env is not None:     # Python does not start without it
                    env = {**{x: os.environ[x] for x in ("SYSTEMROOT",) if x in os.environ}, **env}
            here = path(cwd) if cwd is not None else None
            T.ok = True
            try:
                super().__init__(args, bufsize, executable, stdin, stdout, stderr, preexec_fn, close_fds, shell, here, env, **k)
            except OSError as e:
                if here is not None and e.filename == here:
                    e.filename = cwd
                raise
            finally:
                T.ok = False
            pids.add(self.pid)
            self.args = given                  # what the model wrote, not what became of it
    put(popen, Popen)
    Popen.__name__ = "Popen"
    status = lambda code: code if nt else code << 8 if code >= 0 else -code
    if hasattr(os, "system"):
        put(os.system, lambda command: status(subprocess.call(command, shell=True)))

    # -- everything that holds an original gets the new one

    for mod in list(sys.modules.values()):
        if mod is None or getattr(mod, "__name__", "") in (__name__, "ntpath" if not nt else "posixpath"):
            continue
        for k, v in list(getattr(mod, "__dict__", {}).items()):
            if id(v) in new and new[id(v)][0] is v:
                setattr(mod, k, new[id(v)][1])
    for s in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks, os.supports_effective_ids):
        s |= {new[id(f)][1] for f in s if id(f) in new}
    for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "PIP_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH"):
        os.environ.pop(k, None)
    if os.environ.get("PATH", opts["path"]) == opts["path"]:
        os.environ["PATH"] = PATH
    os.environ.setdefault("USER", user())
    os.environ.update(HOME=HOME, TMPDIR=TMP, TEMP=TMP, TMP=TMP, **({"USERPROFILE": HOME} if nt else {}))
    tempfile = sys.modules.get("tempfile")
    if tempfile:
        tempfile.tempdir = None

    # -- the hook

    read_ok = [*system, *(() if nt else ("/dev", "/proc/self", f"/proc/{os.getpid()}", "/proc/cpuinfo", "/proc/meminfo"))]
    null = {norm(os.devnull), os.path.normcase(os.devnull)}
    WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    CHANGE = {"os.remove": 1, "os.rename": 2, "os.mkdir": 1, "os.rmdir": 1, "os.chmod": 1, "os.chown": 1, "os.link": 2, "os.symlink": 0, "os.truncate": 1, "os.utime": 1, "os.chflags": 1, "os.lchflags": 1, "os.setxattr": 1, "os.removexattr": 1}
    NEVER = {"os.exec", "os.spawn", "os.startfile", "os.system", "ctypes.dlsym", "ctypes.dlsym/handle", "ctypes.addressof", "ctypes.string_at", "ctypes.wstring_at", "ctypes.cdata", "ctypes.call_function",
             "gc.get_objects", "gc.get_referrers", "gc.get_referents", "winreg.OpenKey", "winreg.CreateKey", "winreg.ConnectRegistry"}

    def no(what):
        raise PermissionError(13, f"[hx] {what}")

    def look(p, writing):
        if p is None or isinstance(p, int):
            return
        p = os.fsdecode(p)
        with Raw():
            r = norm(p) if p else WS
        if r in null or os.path.normcase(p) in null:
            return
        if under(r, WS):
            if writing and (r in keep or any(under(k, r) for k in keep) and writing == "move"):
                no(f"{m.back(p)} was given by the user and is protected")
            return
        if writing and not (not nt and re.fullmatch(r"/dev/(null|zero|full|tty|stdout|stderr|fd/\d+)|/proc/(self|\d+)/fd/\d+|/dev/pts/\d+", r)):
            no(f"{p} is outside of your files" if not any(under(r, d) for d in system) else f"{p} belongs to the system, it is read only")
        if not writing and (under(r, HX) and not under(r, ENV) or not any(under(r, d) for d in read_ok)):
            no(f"{p} is outside of your files")

    def host(h):
        h = h.decode() if isinstance(h, bytes) else h
        if h not in (None, "", "localhost", "::1", "0.0.0.0") and not str(h).startswith("127."):
            raise OSError(101, "Network is unreachable")

    def hook(ev, a):
        if getattr(T, "raw", False):
            return
        if ev == "open":
            p, mode, fl = (*a, None, None, None)[:3]
            look(p, isinstance(mode, str) and any(c in mode for c in "wax+") or isinstance(fl, int) and bool(fl & WRITE))
        elif ev in ("os.listdir", "os.scandir", "os.chdir"):
            look(a[0] if a else None, False)
        elif ev in CHANGE:
            for p in a[:CHANGE[ev]] or a[1:2]:
                look(p, "move" if ev in ("os.rename", "os.remove", "os.rmdir") else True)
        elif ev == "sqlite3.connect":
            if isinstance(a[0], (str, bytes)) and os.fsdecode(a[0]).startswith("file:"):
                no("sqlite URI are not allowed")
            if a[0] not in (":memory:", ""):
                look(a[0], True)
        elif ev in ("subprocess.Popen", "os.posix_spawn", "_winapi.CreateProcess"):
            if not getattr(T, "ok", False):
                no("start programs with subprocess")
        elif ev in ("os.kill", "os.killpg"):
            if abs(a[0]) not in pids and a[1] != 0:
                no(f"process {a[0]} is not yours")
        elif ev in ("socket.connect", "socket.sendto"):
            if isinstance(a[1], tuple):
                host(a[1][0])
        elif ev in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
            host(a[0])
        elif ev == "ctypes.dlopen":
            if not (a and a[0] is None and not hasattr(sys.modules.get("ctypes"), "pythonapi")):
                no("ctypes is not allowed")
        elif ev in NEVER:
            no(f"{ev} is not allowed")
    sys.addaudithook(hook)
    return m


def watch(parent):
    """Nothing is left behind when hx kills the kernel, also what was only starting then. On Windows hx kills the tree itself."""
    if os.name == "nt":
        return
    me = os.getpid()

    def look():
        while os.getppid() == parent:
            time.sleep(0.3)
        with Raw():
            if os.getpgrp() == me:
                os.killpg(me, 9)
        os._exit(137)
    threading.Thread(target=look, daemon=True).start()


def tell(kind, e, tb):
    """A traceback without the frames of this file"""
    te = traceback.TracebackException(kind, e, tb)
    todo = [te]
    while todo:
        t = todo.pop()
        if t is not None:
            t.stack = traceback.StackSummary.from_list([f for f in t.stack if f.filename != ME])
            todo += [t.__cause__, t.__context__]
    print("".join(te.format()), end="", file=sys.stderr, flush=True)


def python(args):
    """What `python args` does"""
    i, how = 0, None
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        i += 1
        if a in ("-V", "--version"):
            print("Python " + sys.version.split()[0])
            return
        if a in ("-X", "-W"):
            i += 1
        elif a.lstrip("-")[-1:] in ("c", "m") and re.fullmatch(r"-[uBIEsSOqb]*[cm]", a) or a[:2] in ("-c", "-m"):
            j = re.match(r"-[uBIEsSOqb]*[cm]", a).end()
            how = a[j - 1]
            if a[j:]:
                args = [*args[:i], a[j:], *args[i:]]
            break
        elif not re.fullmatch(r"-[uBIEsSOqb]+|-[XW].+", a):
            sys.exit(f"python: the option {a} is not supported here")
    sys.dont_write_bytecode = any(re.fullmatch(r"-[a-zA-Z]*B[a-zA-Z]*", a) for a in args[:i])
    rest = args[i:]
    if how and not rest:
        sys.exit(f"Argument expected for the -{how} option")
    main = types.ModuleType("__main__")
    main.__builtins__ = builtins
    sys.modules["__main__"] = main
    sys.path.insert(0, "")
    if how == "m":
        import runpy
        sys.argv = ["-m", *rest[1:]]
        sys.path[0] = os.getcwd()
        return runpy._run_module_as_main(rest[0])
    if how == "c":
        name, src, sys.argv = "<string>", rest[0], ["-c", *rest[1:]]
    elif not rest or rest[0] == "-":
        name, src, sys.argv = "<stdin>", sys.stdin.buffer.read(), rest or [""]
    else:
        name, sys.argv = rest[0], rest
        if os.path.isdir(name):
            name = os.path.join(name, "__main__.py")
        try:
            with open(name, "rb") as f:
                src = f.read()
        except OSError as e:
            print(f"python3: can't open file '{os.path.join(os.getcwd(), name)}': [Errno {e.errno}] {e.strerror}", file=sys.stderr)
            sys.exit(2)
        main.__file__, sys.path[0] = os.path.abspath(name), os.path.dirname(os.path.abspath(name))
    exec(compile(src, name, "exec"), main.__dict__)


def main():
    kind, ws, text, *args = sys.argv[1:]
    opts, here = json.loads(text), os.path.abspath(__file__)
    folder = os.path.dirname(here)
    opts.setdefault("path", os.environ.get("PATH") or os.defpath)
    sys.path[:] = [folder, *(p for p in sys.path if p != folder)]        # only for pysh
    again = lambda k, *more: [sys.executable, "-I", *more, "-B", "-X", "utf8", here, k, ws, json.dumps({**opts, "parent": os.getpid()})]
    sys.dont_write_bytecode = True
    import pysh
    del sys.path[0]
    pysh.TOOLS.update({n: who for n in ("whoami", "id", "hostname", "uname", "readlink")})
    src = None
    if kind != "sh":
        import tempfile
        import tokenize                        # noqa: they keep `open` of their own, so they must be here to be given the new one
        try:
            import sqlite3                     # noqa
        except ImportError:
            pass
    if kind == "kernel":
        with open(os.path.join(folder, "rlm_kernel.py"), encoding="utf-8") as f:
            src = f.read()
        os.chdir(ws)
    install(ws, opts, again("sh", "-S"), again("python"))
    if kind == "kernel":
        sys.argv = ["-c", *args]
        exec(compile(src, "<string>", "exec"), {"__name__": "hx_kernel", "__builtins__": builtins})
        return 0
    watch(opts.get("parent") or os.getppid())
    if kind == "sh":
        pysh.__file__ = here
        code = pysh.main(args)
        os._exit(code & 255)
    sys.excepthook = tell
    python(args)


if __name__ == "__main__":
    main()
