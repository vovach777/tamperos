"""`hx snap`: one plain file with a copy of the DB, taken while the runner works. The live DB (harness.db + -wal + -shm) can't just be copied:
the last steps are still in the -wal. Nothing is changed in it, not even the schema, so a newer hx may take a snapshot next to an older runner."""
from __future__ import annotations

import io
import json
import os
import platform
import sqlite3
import threading
import time
import zipfile
from pathlib import Path

ORDER = (("nodes", "task_id", "tasks"), ("reports", "task_id", "tasks"), ("contexts", "assistant_turn_id", "turns"))


MAX_FILE = 20 << 20


def take(cfg, session: str | None = None) -> tuple[bytes, list]:
    """(the DB as one file, [(session, turns, steps, time of the last turn)])"""
    if not cfg.db_path.exists():
        raise RuntimeError(f"нет базы {cfg.db_path}: раннер ещё не запускали или HX_HOME указывает не туда")
    tmp = cfg.home / f"snap.{os.getpid()}.{threading.get_ident()}.tmp"
    src = dst = None
    try:
        src, dst = sqlite3.connect(cfg.db_path, timeout=30), sqlite3.connect(tmp)
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        if session:
            if dst.execute("SELECT 1 FROM sessions WHERE id=?", (session,)).fetchone() is None:
                names = ", ".join(r[0] for r in dst.execute("SELECT id FROM sessions ORDER BY rowid"))
                raise RuntimeError(f"нет сессии {session!r}; есть: {names or 'ни одной'}")
            tables = [r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for t in tables:
                if "session_id" in {c[1] for c in dst.execute(f"PRAGMA table_info({t})")}:
                    dst.execute(f"DELETE FROM {t} WHERE session_id<>?", (session,))
            dst.execute("DELETE FROM sessions WHERE id<>?", (session,))
            for t, col, parent in ORDER:
                if t in tables:
                    dst.execute(f"DELETE FROM {t} WHERE {col} NOT IN (SELECT id FROM {parent})")
            dst.commit()
        if dst.execute("SELECT 1 FROM sqlite_master WHERE name='blobs'").fetchone():      # packed contents of files: no key could be seen in them, and the export has the files
            dst.execute("DELETE FROM blobs")
            dst.commit()
        dst.execute("VACUUM")
        rows = dst.execute("SELECT s.id, (SELECT COUNT(*) FROM turns WHERE session_id=s.id), (SELECT COUNT(*) FROM steps WHERE session_id=s.id), "
                           "(SELECT MAX(created_at) FROM turns WHERE session_id=s.id) FROM sessions s ORDER BY 4").fetchall()
        dst.close(); dst = None
        data = tmp.read_bytes()
    finally:
        for c in (src, dst):
            if c is not None:
                c.close()
        tmp.unlink(missing_ok=True)
    found = _key_in(cfg, data)
    if found:
        raise RuntimeError(f"внутри базы нашёлся ключ из {found}: снимок не записан")
    return data, rows


def _key_in(cfg, data: bytes) -> str:
    """The file is made to be handed over: the name of the key file whose key is in it, or ""."""
    for f in [cfg.token_path, *(p for p in cfg.keys_dir.glob("*") if p.is_file())]:
        key = f.read_text("utf-8", "ignore").strip() if f.exists() else ""
        if len(key) >= 16 and key.encode() in data:
            return f.name
    return ""


def bundle(cfg, session: str) -> tuple[bytes, list]:
    """One zip about one session: the DB, the readable log, the files made or changed since its first step, and a list of all the others
    (what the user had put there: the reader has it or can ask)."""
    from . import __version__
    data, rows = take(cfg, session)
    tmp = cfg.home / f"bundle.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_bytes(data)
        d = sqlite3.connect(tmp)
        first = d.execute("SELECT MIN(created_at) FROM turns WHERE role='assistant'").fetchone()[0]
        d.close()
    finally:
        tmp.unlink(missing_ok=True)
    since = time.mktime(time.strptime(first[:19], "%Y-%m-%dT%H:%M:%S")) if first else float("inf")
    ws, log, listed, buf = cfg.workspace(session), cfg.home / "logs" / f"{session}.md", [], io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("harness.db", data)
        if log.exists() and not _key_in(cfg, log.read_bytes()):
            z.write(log, "log.md")
        for p in sorted(ws.rglob("*")) if ws.exists() else []:
            rel = p.relative_to(ws)
            if not p.is_file() or p.is_symlink() or any(x.startswith(".") or x in ("__pycache__", "node_modules") for x in rel.parts):
                continue
            st = p.stat()
            why = "лежал до первого шага" if st.st_mtime < since else "больше 20 МБ" if st.st_size > MAX_FILE else ""
            if not why:
                body = p.read_bytes()
                why = "внутри ключ" if _key_in(cfg, body) else ""
                if not why:
                    z.writestr("files/" + rel.as_posix(), body)
            listed.append(f"{'НЕТ ' if why else 'есть'} {st.st_size:>10}  {rel.as_posix()}" + (f"  ({why})" if why else ""))
        z.writestr("files.txt", "Файлы рабочей папки: что вошло в files/ и чего здесь нет\n" + "\n".join(listed) + "\n")
        z.writestr("about.json", json.dumps({"hx": __version__, "platform": platform.platform(), "python": platform.python_version(), "session": session, "turns": rows[0][1], "steps": rows[0][2],
                                             "last": rows[0][3], "blocks_out_chars": cfg.blocks_out_chars, "max_steps": cfg.max_steps, "browser": cfg.allow_browser}, ensure_ascii=False, indent=1))
    return buf.getvalue(), rows


def snap(cfg, session: str | None = None, out: Path | None = None, whole: bool = False) -> Path:
    if whole and not session:
        raise RuntimeError("для --zip нужно имя сессии: hx snap ИМЯ --zip")
    name = (f"{session}_export.zip" if whole else f"snap_{session}.db") if session else "snap.db"
    out = Path(out) if out is not None else Path.cwd()
    if out.is_dir() or not out.suffix:
        if not out.is_dir():
            raise RuntimeError(f"нет папки {out}")
        out = out / name
    if out.resolve() == cfg.db_path.resolve():
        raise RuntimeError("это сама база: выбери другое имя")
    data, rows = bundle(cfg, session) if whole else take(cfg, session)
    part = out.with_name(out.name + ".part")                   # a synced folder gets the finished file at once
    part.write_bytes(data)
    os.replace(part, out)
    print(f"{out}  {len(data) / 1e6:.1f} МБ")
    for sid, turns, steps, last in rows:
        print(f"  {sid}: {steps} шагов, {turns} сообщений, последнее {last}")
    return out
