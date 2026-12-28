"""Git-kept history of a session's workspace.

Every session has a bare git repository of its own in `HX_HOME/versions/<session>.git`, outside the workspace and
outside the jail. The workspace itself is the work tree, never the repository: every call names its own GIT_DIR and
GIT_WORK_TREE, has no system or global config, no hooks, no filters, no fsmonitor, and its own `info/attributes`
turns every attribute off. The model writes everything in the workspace, so nothing in it may name a program for git
to run. Repositories of the model inside the workspace are just folders of files to this history: their `.git` is
neither read nor written, and their files are versioned as files.

Limits: files over MAX_FILE (20 MiB) are not versioned, nor are the harness folders SKIP (`.tmp`, `.root`, `.git`,
`__pycache__`, virtualenvs, node_modules); symlinks are not versioned. A file skipped is still attached to the
answer as before, its link opens the current file. The commits are the borders of cycles (`hx/cycles.py`): the entry
and the exit of one user message and its answer. `commit` returns a commit only when its tree is the workspace as it
is now; a full history or a git failure returns None, never an older commit.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

MAX_FILE = 20 << 20                    # bytes; a larger file is left out of the history
MAX_TOTAL = 512 << 20                  # bytes of one session's history; after that new changes are not versioned
SKIP = frozenset((".git", ".tmp", ".root", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache", ".ipynb_checkpoints"))
ATTR = "* -text -filter -ident -working-tree-encoding !diff -merge\n"
REV = re.compile(r"[0-9a-f]{7,64}")


def which() -> str | None:
    """The git program, or None: a machine without git still works, without the history."""
    p = shutil.which("git")
    return os.path.abspath(p) if p else None


def missing() -> str:
    return "git не найден: версии файлов не ведутся, ссылки на файлы откроют их нынешнее состояние"


_warned = False


def warn(say=print) -> bool:
    """Say once per process that git is missing; True if it was said now."""
    global _warned
    if _warned or which() is not None:
        return False
    _warned = True
    say("[hx] " + missing())
    return True


def repo(cfg, sid: str) -> Path:
    return cfg.versions / f"{sid}.git"


def _empty(cfg) -> Path:
    folder = cfg.versions
    folder.mkdir(parents=True, exist_ok=True)
    try:
        folder.chmod(0o700)
    except OSError:
        pass
    for name in ("empty", "empty.gitconfig", "empty.attributes"):
        p = folder / name
        if not p.exists():
            p.mkdir(exist_ok=True) if name == "empty" else p.write_bytes(b"")
    return folder


def _env(cfg) -> dict:
    folder = _empty(cfg)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(folder / "empty.gitconfig"),
        "GIT_CONFIG_SYSTEM": str(folder / "empty.gitconfig"),
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "hx", "GIT_AUTHOR_EMAIL": "hx@localhost",
        "GIT_COMMITTER_NAME": "hx", "GIT_COMMITTER_EMAIL": "hx@localhost",
        "HOME": str(folder), "XDG_CONFIG_HOME": str(folder),
        "LC_ALL": "C", "LANG": "C",
    })
    return env


def _flags(cfg, sid: str) -> list[str]:
    folder = _empty(cfg)
    return [f"--git-dir={repo(cfg, sid)}", f"--work-tree={cfg.workspace(sid)}", "--literal-pathspecs",
            "-c", f"core.hooksPath={folder / 'empty'}", "-c", "core.fsmonitor=false",
            "-c", f"core.attributesFile={folder / 'empty.attributes'}", "-c", "gc.auto=0",
            "-c", "maintenance.auto=false", "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false"]


def _write_attributes(r: Path) -> None:
    """Keep info/attributes current, also for a repository made by an older version."""
    (r / "info").mkdir(exist_ok=True)
    p = r / "info" / "attributes"
    if not p.exists() or p.read_bytes() != ATTR.encode("utf-8"):
        p.write_text(ATTR, encoding="utf-8")


def _run(cfg, sid: str, args: list[str], data: bytes | None = None, timeout: int = 120):
    git = which()
    if not git:
        return None
    r = repo(cfg, sid)
    if (r / "HEAD").exists():
        try:
            _write_attributes(r)
        except OSError:
            pass
    ws = cfg.workspace(sid)
    try:
        return subprocess.run([git, *_flags(cfg, sid), *args], input=data, cwd=str(ws) if ws.is_dir() else None,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(cfg), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def init(cfg, sid: str) -> Path | None:
    """Make the session's repository if it has none. None: no git."""
    git, r = which(), repo(cfg, sid)
    if not git:
        return None
    folder = _empty(cfg)
    if not (r / "HEAD").exists():
        try:
            out = subprocess.run([git, "init", "--bare", "-q", f"--template={folder / 'empty'}", str(r)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(cfg), timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode:
            return None
    try:
        _write_attributes(r)
        (r / "info" / "exclude").write_text("\n".join(sorted(SKIP)) + "\n", encoding="utf-8")
    except OSError:
        return None
    return r


def head(cfg, sid: str) -> str | None:
    if not (repo(cfg, sid) / "HEAD").exists():
        return None
    r = _run(cfg, sid, ["rev-parse", "--verify", "-q", "HEAD"])
    return r.stdout.decode("ascii", "ignore").strip() if r is not None and r.returncode == 0 else None


def walk(cfg, sid: str, limit: int | None = None) -> list[tuple[str, int]]:
    """(relative path, size) of the regular files that may go into the history: no symlinks, no SKIP folders, no file over MAX_FILE,
    and at most `limit` bytes in all (MAX_TOTAL by default)."""
    ws, out, used = cfg.workspace(sid), [], 0
    limit = MAX_TOTAL if limit is None else limit
    if not ws.is_dir():
        return out
    for root, dirs, names in os.walk(ws):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not os.path.islink(os.path.join(root, d)))
        for name in sorted(names):
            if name == ".git":
                continue
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_FILE and used + st.st_size <= limit and os.access(p, os.R_OK):
                out.append((os.path.relpath(p, ws).replace(os.sep, "/"), st.st_size))
                used += st.st_size
    return out


def repo_bytes(cfg, sid: str) -> int:
    """Bytes of the session's history (loose and packed objects), from git itself."""
    r = _run(cfg, sid, ["count-objects", "-v"])
    if r is None or r.returncode:
        return 0
    num = {}
    for line in r.stdout.decode("ascii", "ignore").splitlines():
        k, _, v = line.partition(":")
        if v.strip().isdigit():
            num[k.strip()] = int(v.strip())
    return (num.get("size", 0) + num.get("size-pack", 0)) * 1024


def _stage(cfg, sid: str, paths: list[bytes]) -> list[bytes]:
    """Put these files into the index; returns the paths that could not be staged (unreadable, vanished)."""
    if not paths:
        return []
    data = b"".join(x + b"\0" for x in sorted(paths))
    r = _run(cfg, sid, ["update-index", "--add", "-z", "--stdin"], data)
    if r is not None and r.returncode == 0:
        return []
    failed = []                                 # one bad file stops a batch: go one by one, so the rest gets its version
    for x in sorted(paths):
        r = _run(cfg, sid, ["update-index", "--add", "-z", "--stdin"], x + b"\0")
        if r is None or r.returncode:
            failed.append(x)
    return failed


def commit(cfg, sid: str, message: str = "") -> str | None:
    """Add the workspace as it is now to the session's history.
    Returns the commit whose tree is the workspace as it is now, or None when git is missing or the history could
    not be brought up to date (full, a git error, no file could be staged): a link is pinned only to a returned commit.
    A file that cannot be read is left out of this commit (an earlier blob of the same name is never kept in it)."""
    if which() is None or init(cfg, sid) is None:
        return None
    message = " ".join((message or "snapshot").split())[:200] or "snapshot"
    try:
        old = head(cfg, sid)
        if old and repo_bytes(cfg, sid) >= MAX_TOTAL:
            return None                  # the history is full: the old versions stay, the new state is not kept
        wanted = walk(cfg, sid)
        keep = {os.fsencode(rel) for rel, _ in wanted}
        listed = _run(cfg, sid, ["ls-files", "-z"])
        if listed is None or listed.returncode:
            return None
        # what is gone (or became a folder, or was a folder) goes first: git cannot hold both n and n/q in one index
        gone = b"".join(x + b"\0" for x in listed.stdout.split(b"\0") if x and x not in keep)
        if gone:
            r = _run(cfg, sid, ["update-index", "--force-remove", "-z", "--stdin"], gone)
            if r is None or r.returncode:
                return None
        failed = _stage(cfg, sid, list(keep))
        if failed:
            if len(failed) == len(keep):
                return None              # nothing of the workspace could be staged: no commit
            # these may still be in the index with an old blob: a link to this commit must not open an old version
            r = _run(cfg, sid, ["update-index", "--force-remove", "-z", "--stdin"], b"".join(x + b"\0" for x in sorted(failed)))
            if r is None or r.returncode:
                return None
        tree = _run(cfg, sid, ["write-tree"])
        if tree is None or tree.returncode:
            return None
        tree = tree.stdout.decode("ascii", "ignore").strip()
        if old:
            was = _run(cfg, sid, ["rev-parse", old + "^{tree}"])
            if was is None or was.returncode:
                return None
            if was.stdout.decode("ascii", "ignore").strip() == tree:
                return old                      # the history already has exactly this state
        args = ["commit-tree", tree, "-m", message or "snapshot"]
        if old:
            args[2:2] = ["-p", old]
        made = _run(cfg, sid, args)
        if made is None or made.returncode:
            return None
        sha = made.stdout.decode("ascii", "ignore").strip()
        put = _run(cfg, sid, ["update-ref", "HEAD", sha])
        return sha if put is not None and put.returncode == 0 else None
    except OSError:
        return None


def changed(cfg, sid: str, old: str | None, new: str | None) -> list[tuple[str, str]]:
    """(status, relative path) of the files that differ between two commits: A added, M modified, D deleted, T type changed."""
    if not old or not new or old == new:
        return []
    r = _run(cfg, sid, ["diff", "--name-status", "-z", "--no-renames", old, new])
    if r is None or r.returncode:
        return []
    parts, out = r.stdout.split(b"\0"), []
    for i in range(0, len(parts) - 1, 2):
        st, path = parts[i].decode("ascii", "ignore").strip(), os.fsdecode(parts[i + 1])
        if st and path:
            out.append((st[:1], path))
    return out


def diff(cfg, sid: str, old: str | None, new: str | None, limit: int = 200_000) -> str:
    """Unified diff between two commits of the session's history, bounded by `limit` characters."""
    if not old or not new or old == new or not REV.fullmatch(old) or not REV.fullmatch(new):
        return ""
    r = _run(cfg, sid, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--unified=3", old, new])
    if r is None or r.returncode:
        return ""
    return r.stdout.decode("utf-8", "replace")[:limit]


def files(cfg, sid: str, rev: str | None) -> set[str]:
    """The paths of the files in the tree of a commit."""
    if not rev:
        return set()
    r = _run(cfg, sid, ["ls-tree", "-r", "-z", "--name-only", rev])
    if r is None or r.returncode:
        return set()
    return {os.fsdecode(x) for x in r.stdout.split(b"\0") if x}


def show(cfg, sid: str, rev: str | None, path: str) -> bytes | None:
    """The bytes of a file at a commit, or None."""
    if not rev or not REV.fullmatch(rev) or not path or not (repo(cfg, sid) / "HEAD").exists():
        return None
    r = _run(cfg, sid, ["cat-file", "blob", f"{rev}:{path}"])
    return r.stdout if r is not None and r.returncode == 0 else None


def has_commit(cfg, sid: str, rev: str | None) -> bool:
    """Whether a revision is a commit of this session's history."""
    if not rev or not REV.fullmatch(rev) or not (repo(cfg, sid) / "HEAD").exists():
        return False
    r = _run(cfg, sid, ["rev-parse", "--verify", "-q", rev + "^{commit}"])
    return r is not None and r.returncode == 0


def show_many(cfg, sid: str, rev: str | None, paths: list[str]) -> dict[str, bytes]:
    """The bytes of several files at one commit: path -> bytes; missing ones are left out."""
    if not rev or not REV.fullmatch(rev) or not paths or not (repo(cfg, sid) / "HEAD").exists():
        return {}
    plain = [p for p in paths if "\n" not in p]
    odd = [p for p in paths if "\n" in p]
    out = {p: b for p in odd if (b := show(cfg, sid, rev, p)) is not None}
    if not plain:
        return out
    data = b"".join(os.fsencode(f"{rev}:{p}") + b"\n" for p in plain)
    r = _run(cfg, sid, ["cat-file", "--batch"], data)
    if r is None or r.returncode:
        return out
    buf, pos = r.stdout, 0
    for p in plain:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header, pos = buf[pos:nl].split(b" "), nl + 1
        if len(header) < 3 or header[1] == b"missing":
            continue
        try:
            size = int(header[2])
        except ValueError:
            break
        out[p] = buf[pos:pos + size]
        pos += size + 1
    return out


def fork_history(cfg, old_sid: str, new_sid: str, rev: str | None) -> str | None:
    """Copy the history up to `rev` from the old session's bare repository into the new session's own one.
    The new repository shares no files with the old one; commits after `rev` are not kept."""
    if not rev or which() is None or init(cfg, new_sid) is None or not has_commit(cfg, old_sid, rev):
        return None
    old = repo(cfg, old_sid)
    r = _run(cfg, new_sid, ["-c", "protocol.file.allow=always", "fetch", "--no-tags", "--no-write-fetch-head", str(old), "HEAD"])
    if r is None or r.returncode:
        return None
    r = _run(cfg, new_sid, ["update-ref", "HEAD", rev])
    if r is None or r.returncode:
        return None
    _run(cfg, new_sid, ["reflog", "expire", "--expire=now", "--all"])
    _run(cfg, new_sid, ["gc", "--prune=now", "--quiet"])
    return rev if head(cfg, new_sid) == rev else None


def history(cfg, sid: str, path: str, limit: int = 100) -> list[dict]:
    """Commits that touched a path, newest first: rev, time, subject."""
    if not path or not (repo(cfg, sid) / "HEAD").exists():
        return []
    r = _run(cfg, sid, ["log", f"-n{max(1, int(limit))}", "--format=%H%x1f%ct%x1f%s", "--", path])
    if r is None or r.returncode:
        return []
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        sha, when, subject = (line.split("\x1f", 2) + ["", ""])[:3]
        if sha:
            out.append({"rev": sha, "time": int(when) if when.isdigit() else 0, "subject": subject})
    return out


def names(cfg, sid: str, limit: int = 5000) -> list[str]:
    """Every file path that has ever been in a commit, newest first, bounded."""
    if not (repo(cfg, sid) / "HEAD").exists():
        return []
    r = _run(cfg, sid, ["log", "--all", "--name-only", "-z", "--format="])
    if r is None or r.returncode:
        return []
    out, seen = [], set()
    for raw in r.stdout.split(b"\0"):
        if not raw:
            continue
        path = os.fsdecode(raw)
        if path not in seen:
            seen.add(path)
            out.append(path)
            if len(out) >= limit:
                break
    return out


def drop(cfg, sid: str) -> None:
    """Forget a session's history with it."""
    shutil.rmtree(repo(cfg, sid), ignore_errors=True)
