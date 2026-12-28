"""Deleting a chat: everything of it goes into a bundle, HOME/deleted/<time>_<session>.zip; it is read back and compared, and only then is anything deleted.
The bundle itself goes after HOLD, or at once when the user has it or has refused it.

chat.json            the chat as the page kept it
<session>/session.db its rows of the DB
<session>/files/     the whole workspace, hidden files too; links and what is not a file are named in about.json
<session>/trace/, logs/, reports/"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from pathlib import Path

NAME = re.compile(r"web-\d{4}-[0-9a-f]{6}(?:-[0-9a-f]+)*")
BUNDLE = re.compile(r"\d{4}-\d\d-\d\d_\d{6}_(web-\d{4}-[0-9a-f]{6}(?:-[0-9a-f]+)*|chat)(_\d+)?\.zip")
HOLD = 24 * 3600
# tables without session_id: how their rows are found
VIA = {"nodes": "task_id IN (SELECT id FROM tasks WHERE session_id=?)", "reports": "task_id IN (SELECT id FROM tasks WHERE session_id=?)",
       "contexts": "assistant_turn_id IN (SELECT id FROM turns WHERE session_id=?)", "sessions": "id=?",
       "blobs": "sha256 IN (SELECT sha256 FROM file_snapshots WHERE session_id=?)"}
KEEP = ("usage",)                                              # exported, and stays without the name of the session: the budget is counted by its numbers


def _tables(c) -> dict:
    """table -> the condition that finds the rows of a session"""
    out = {}
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        if t not in VIA and "session_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({t})")}:
            raise RuntimeError(f"таблица {t}: не знаю, чьи в ней строки")      # a new table must be thought of here, not lost
        out[t] = VIA.get(t, "session_id=?")
    return out


def _rows(c, sid: str) -> dict:
    return {t: sorted(map(repr, c.execute(f"SELECT * FROM {t} WHERE {how}", (sid,)))) for t, how in _tables(c).items()}


def _copy_db(src, sid: str, to: Path) -> None:
    dst = sqlite3.connect(to)
    try:
        for (sql,) in src.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type DESC").fetchall():
            dst.execute(sql)
        for t, how in _tables(src).items():
            rows = src.execute(f"SELECT * FROM {t} WHERE {how}", (sid,)).fetchall()
            if rows:
                dst.executemany(f"INSERT INTO {t} VALUES ({','.join('?' * len(rows[0]))})", rows)
        dst.commit()
    finally:
        dst.close()


def _places(cfg, sid: str) -> dict:
    """name in the archive -> what is on the disk"""
    out = {"files": cfg.workspaces / sid, "trace": cfg.home / "trace" / sid, "reports": cfg.home / "reports" / sid}
    logs = cfg.home / "logs"
    for p in [logs / f"{sid}.md", *logs.glob(f"{sid}_*")] if logs.is_dir() else []:
        out["logs/" + p.name] = p
    out = {k: p for k, p in out.items() if os.path.lexists(p)}
    for p in out.values():
        if p.is_symlink():
            raise RuntimeError(f"{p}: это ссылка, не трогаю")
    return out


def _walk(top: Path):
    """(path, kind) of everything under it, itself included; links are not followed; what can't be read is an error"""
    st = os.lstat(top)
    kind = "link" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else "other"
    yield top, kind
    if kind == "dir":
        for n in sorted(os.listdir(top)):
            yield from _walk(top / n)


def _sum(f) -> str:
    h = hashlib.sha256()
    while part := f.read(1 << 20):
        h.update(part)
    return h.hexdigest()


def _inside(place: str, top: Path, p: Path) -> str:
    rel = p.relative_to(top).as_posix()
    return place if rel == "." else f"{place}/{rel}"


def export(cfg, sids: list[str], chat) -> Path:
    """The archive, compared with what is on the disk and in the DB. Any doubt is an exception"""
    folder = cfg.home / "deleted"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y-%m-%d_%H%M%S')}_{sids[0] if sids else 'chat'}"
    out, n = folder / f"{name}.zip", 1
    while out.exists():
        n += 1
        out = folder / f"{name}_{n}.zip"
    part = out.with_name(out.name + ".part")
    db = sqlite3.connect(cfg.db_path, timeout=30)
    said = json.dumps(chat, ensure_ascii=False, indent=1)
    try:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            about = {}
            with zipfile.ZipFile(part, "x", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
                os.chmod(part, 0o600)
                z.writestr("chat.json", said)
                for sid in sids:
                    copy = Path(tmp) / f"{sid}.db"
                    _copy_db(db, sid, copy)
                    z.write(copy, f"{sid}/session.db")
                    about[sid] = {"links": {}, "not files": []}
                    for place, top in _places(cfg, sid).items():
                        for p, kind in _walk(top):
                            at = _inside(place, top, p)
                            if kind == "link":
                                about[sid]["links"][at] = os.readlink(p)
                            elif kind == "other":
                                about[sid]["not files"].append(at)
                            else:
                                z.write(p, f"{sid}/{at}")
                z.writestr("about.json", json.dumps(about, ensure_ascii=False, indent=1))
            with open(part, "rb+") as f:
                os.fsync(f.fileno())
            with zipfile.ZipFile(part) as z:                   # read back from the disk
                names = set(z.namelist())
                if z.read("chat.json").decode("utf-8") != said:
                    raise RuntimeError("переписка в архиве не совпала")
                for sid in sids:
                    back = Path(tmp) / f"{sid}.back.db"
                    back.write_bytes(z.read(f"{sid}/session.db"))
                    c = sqlite3.connect(back)
                    try:
                        if _rows(c, sid) != _rows(db, sid):
                            raise RuntimeError("строки базы в архиве не совпали")
                    finally:
                        c.close()
                    for place, top in _places(cfg, sid).items():
                        for p, kind in _walk(top):
                            at = _inside(place, top, p)
                            if kind == "file":
                                with open(p, "rb") as a, z.open(f"{sid}/{at}") as b:
                                    same = _sum(a) == _sum(b)
                            else:
                                same = f"{sid}/{at}/" in names if kind == "dir" else about[sid]["links"].get(at) == os.readlink(p) if kind == "link" else at in about[sid]["not files"]
                            if not same:
                                raise RuntimeError(f"в архиве не совпало: {at}")
        os.replace(part, out)
        return out
    finally:
        db.close()
        part.unlink(missing_ok=True)


def _writable(func, path, _why) -> None:
    os.chmod(os.path.dirname(path), 0o700)
    os.chmod(path, 0o700)
    func(path)


def _delete(cfg, sid: str) -> None:
    for p in _places(cfg, sid).values():
        shutil.rmtree(p, onexc=_writable) if p.is_dir() else p.unlink()
    db = sqlite3.connect(cfg.db_path, timeout=30)
    try:
        db.execute("PRAGMA secure_delete=ON")                  # the freed pages are filled with zeros
        db.execute("BEGIN IMMEDIATE")
        blobs = [r[0] for r in db.execute("SELECT DISTINCT sha256 FROM file_snapshots WHERE session_id=? AND sha256 IS NOT NULL", (sid,))]
        how = _tables(db)
        for t in [t for t in VIA if t not in ("sessions", "blobs")] + [t for t in how if t not in VIA and t not in (*KEEP, "turns", "tasks")] + ["tasks", "turns", "sessions"]:
            if t in how:
                db.execute(f"DELETE FROM {t} WHERE {how[t]}", (sid,))
        if "usage" in how:
            db.execute("UPDATE usage SET session_id='' WHERE session_id=?", (sid,))
        for b in blobs:                                        # another session may need the same contents
            db.execute("DELETE FROM blobs WHERE sha256=? AND sha256 NOT IN (SELECT sha256 FROM file_snapshots WHERE sha256 IS NOT NULL)", (b,))
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()
    from . import versions
    versions.drop(cfg, sid)                                # the history of the workspace goes with the chat
    shutil.rmtree(cfg.home / "rollbacks" / sid, ignore_errors=True)
    from . import feedback
    feedback.remove_session(cfg, {sid})                      # its feedback records go too


def forget(cfg, sids: list[str], chat) -> Path:
    if not all(isinstance(s, str) and NAME.fullmatch(s) for s in sids):
        raise ValueError("не те имена сессий")
    sids = list(dict.fromkeys(sids))
    out = export(cfg, sids, chat)
    for sid in sids:
        _delete(cfg, sid)
    return out


def bundle(cfg, name) -> Path | None:
    p = cfg.home / "deleted" / name if isinstance(name, str) and BUNDLE.fullmatch(name) else None
    return p if p is not None and p.is_file() and not p.is_symlink() else None


PART = 8 << 20


def digest(p: Path) -> str:
    """SHA-256 of the SHA-256 of every 8 MiB: a browser can't hash a stream, only a piece at a time"""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while part := f.read(PART):
            h.update(hashlib.sha256(part).digest())
    return h.hexdigest()


def mark(p: Path) -> Path:
    """An empty file next to the bundle: the page has all of it. It goes with the bundle: nothing may tell that there was one"""
    return p.with_name(p.name + ".got")


def remove(p: Path) -> None:
    p.unlink()
    mark(p).unlink(missing_ok=True)


def left(p: Path) -> int:
    """Seconds until the bundle goes"""
    return max(0, round(p.stat().st_mtime + HOLD - time.time()))


def expire(cfg, busy=()) -> None:
    folder = cfg.home / "deleted"
    for n in os.listdir(folder) if folder.is_dir() else []:
        p = bundle(cfg, n)
        try:
            if p is not None and n not in busy and not left(p):
                remove(p)
        except OSError:
            pass                                               # the next round will try again
