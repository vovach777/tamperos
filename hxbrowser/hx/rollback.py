"""Rolling a session back to the border of a cycle: the files and the database together, with an archive and an undo.

Every change is first copied aside (the session's rows in `session.db` and every normal file of the workspace in
`files/`), then staged and applied under `journal.json`. A journal left by a killed process is completed by
`recover` before anything else of hx touches the session. A rollback never rewrites git history: cut cycles stay in
the archive and in HX_HOME/versions, and undoing a rollback is another journaled change.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
import stat
import time
from pathlib import Path

from . import cycles, forget, versions
from .store import now

FOLDER = "rollbacks"


class RollbackError(RuntimeError):
    pass


# ---- what is in the workspace

def _rel(root: Path, p: str) -> str:
    return os.path.relpath(p, root).replace(os.sep, "/")


def scan(cfg, sid: str) -> tuple[dict[str, int], list[tuple[str, str]], list[str]]:
    """(normal files -> size, things the snapshots do not hold -> reason, directories).
    Normal: regular, readable, at most 20 MiB, not in an excluded folder and not `.git`."""
    ws, normal, unheld, dirs = cfg.workspace(sid), {}, [], []
    if not ws.is_dir():
        return normal, unheld, dirs
    for root, names, files in os.walk(ws):
        keep = []
        for d in sorted(names):
            p = os.path.join(root, d)
            rel = _rel(ws, p)
            if d in versions.SKIP or d == ".git":
                unheld.append((rel + "/", "excluded folder")); continue
            if os.path.islink(p):
                unheld.append((rel, "symlink")); continue
            keep.append(d); dirs.append(rel)
        names[:] = keep
        for name in sorted(files):
            p = os.path.join(root, name)
            rel = _rel(ws, p)
            if name == ".git":
                unheld.append((rel, "excluded folder")); continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                unheld.append((rel, "symlink"))
            elif not stat.S_ISREG(st.st_mode):
                unheld.append((rel, "not a regular file"))
            elif st.st_size > versions.MAX_FILE:
                unheld.append((rel, "over 20 MiB"))
            elif not os.access(p, os.R_OK):
                unheld.append((rel, "unreadable"))
            else:
                normal[rel] = st.st_size
    return normal, unheld, dirs


def _dirs_of(paths) -> list[str]:
    out = set()
    for rel in paths:
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return sorted(out)


def _file_plan(cfg, sid: str, target_bytes: dict[str, bytes]) -> dict:
    """What has to be written and removed to make the normal files of the workspace equal target_bytes.
    Raises RollbackError when a target path cannot be put there without touching files the snapshots do not hold."""
    ws = cfg.workspace(sid)
    normal, unheld, dirs = scan(cfg, sid)
    normal_set, target_set = set(normal), set(target_bytes)
    unheld_files = {r: why for r, why in unheld if not r.endswith("/")}
    unheld_dirs = [r.rstrip("/") for r, why in unheld if r.endswith("/")]
    restore, remove, blocked = [], sorted(normal_set - target_set), []
    for rel in sorted(target_set):
        p = ws.joinpath(*rel.split("/"))
        if rel in normal:
            try:
                if p.read_bytes() != target_bytes[rel]:
                    restore.append(rel)
            except OSError as e:
                blocked.append((rel, str(e)))
            continue
        if os.path.lexists(p):
            if p.is_dir() and not p.is_symlink():
                if any(u == rel or u.startswith(rel + "/") for u in unheld_files) or any(d == rel or d.startswith(rel + "/") for d in unheld_dirs):
                    blocked.append((rel, "a folder with files not in the snapshots is there"))
                else:
                    restore.append(rel)                  # the folder holds only normal files to remove; then this file is made
            else:
                blocked.append((rel, unheld_files.get(rel, "there is a file not in the snapshots")))
        else:
            parts, bad = rel.split("/"), False
            for i in range(1, len(parts)):
                ap, prefix = ws.joinpath(*parts[:i]), "/".join(parts[:i])
                if not os.path.lexists(ap):
                    break
                if ap.is_symlink():
                    blocked.append((rel, f"parent {prefix} is a symlink")); bad = True; break
                if not ap.is_dir() and prefix not in normal_set:
                    blocked.append((rel, f"parent {prefix} is not in the snapshots")); bad = True; break
            if not bad:
                restore.append(rel)
    if blocked:
        raise RollbackError("cannot put the workspace there without touching files not in the snapshots: "
                             + "; ".join(f"{r}: {why}" for r, why in blocked) + "; nothing changed")
    return {"normal": normal, "unheld": unheld, "dirs": dirs, "restore": restore, "remove": remove,
            "target_dirs": _dirs_of(target_set)}


# ---- the database


def _columns(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _archive_db(cfg, sid: str, to: Path) -> None:
    src = sqlite3.connect(cfg.db_path, timeout=30)
    try:
        forget._copy_db(src, sid, to)
    finally:
        src.close()


def _put_row(conn, table: str, row: dict) -> None:
    cols = [c for c in row if c in set(_columns(conn, table))]
    if not cols:
        return
    conn.execute(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])


def _apply_rollback_db(conn, sid: str, journal: dict) -> None:
    db = journal["db"]
    boundary, target, state = int(db["boundary"]), int(db["target"]), db.get("state") or {}
    with conn:
        conn.execute("DELETE FROM contexts WHERE assistant_turn_id IN (SELECT id FROM turns WHERE session_id=? AND id>?)", (sid, boundary))
        for t in ("nodes", "reports", "knowledge", "milestones"):
            conn.execute(f"DELETE FROM {t} WHERE task_id IN (SELECT id FROM tasks WHERE session_id=? AND goal_turn_id>?)", (sid, boundary))
        for t in ("knowledge", "milestones"):
            conn.execute(f"DELETE FROM {t} WHERE session_id=? AND step_id IN (SELECT id FROM steps WHERE session_id=? AND (assistant_turn_id>? OR observation_turn_id>?))",
                         (sid, sid, boundary, boundary))
        conn.execute("DELETE FROM steps WHERE session_id=? AND (assistant_turn_id>? OR observation_turn_id>?)", (sid, boundary, boundary))
        conn.execute("DELETE FROM tasks WHERE session_id=? AND goal_turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM turns WHERE session_id=? AND id>?", (sid, boundary))
        conn.execute("DELETE FROM cycles WHERE session_id=? AND num>?", (sid, target))
        conn.execute("DELETE FROM digest_cuts WHERE session_id=? AND turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM restore_points WHERE session_id=? AND turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM volumes WHERE session_id=? AND last_turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM volume_preps WHERE session_id=? AND upto_turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM answer_images WHERE session_id=? AND turn_id>?", (sid, boundary))
        conn.execute("DELETE FROM kernel_state WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM trajectory WHERE session_id=?", (sid,))
        ses = state.get("session")
        if ses:
            conn.execute("UPDATE sessions SET goal=?, status=?, updated_at=? WHERE id=?", (ses.get("goal", ""), ses.get("status", "active"), now(), sid))
        else:                                                    # before the first cycle: the goal of whatever turns are left, if any
            row = conn.execute("SELECT content FROM turns WHERE session_id=? AND role IN ('goal','goal_edit') ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
            conn.execute("UPDATE sessions SET goal=?, status='active', updated_at=? WHERE id=?", (row["content"] if row else "", now(), sid))
        task = state.get("task")
        if task:
            _put_row(conn, "tasks", task)
            if task.get("status") != "closed":
                conn.execute("DELETE FROM reports WHERE task_id=?", (task["id"],))
        elif target == 0:
            conn.execute("DELETE FROM reports WHERE task_id IN (SELECT id FROM tasks WHERE session_id=?)", (sid,))


def _restore_db(conn, sid: str, src_db: Path) -> None:
    """Put the rows of one session back as they are in an archive DB. usage is never touched."""
    arc = sqlite3.connect(src_db)
    try:
        live, src = _tables(conn), _tables(arc)
        with conn:
            conn.execute("DELETE FROM contexts WHERE assistant_turn_id IN (SELECT id FROM turns WHERE session_id=?)", (sid,))
            conn.execute("DELETE FROM nodes WHERE task_id IN (SELECT id FROM tasks WHERE session_id=?)", (sid,))
            conn.execute("DELETE FROM reports WHERE task_id IN (SELECT id FROM tasks WHERE session_id=?)", (sid,))
            for t in src & live:
                if t in ("usage", "blobs", "sessions", "nodes", "reports", "contexts"):
                    continue
                if "session_id" in _columns(conn, t):
                    conn.execute(f"DELETE FROM {t} WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
            def copy(table: str) -> None:
                if table not in src or table not in live:
                    return
                cols = [c for c in _columns(arc, table) if c in set(_columns(conn, table))]
                rows = arc.execute(f"SELECT {','.join(cols)} FROM {table}").fetchall()
                if rows:
                    conn.executemany(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows)
            for t in ("sessions", "turns", "tasks", "steps"):
                copy(t)
            for t in sorted(src & live):
                if t in ("sessions", "turns", "tasks", "steps", "usage", "blobs", "nodes", "reports", "contexts"):
                    continue
                copy(t)
            for t in ("nodes", "reports", "contexts"):
                copy(t)
    finally:
        arc.close()


def _apply_journal_db(conn, sid: str, folder: Path, journal: dict) -> None:
    if journal["db"]["kind"] == "undo":
        src = Path(journal["db"]["src"])
        _restore_db(conn, sid, src if src.is_absolute() else folder / src)
    else:
        _apply_rollback_db(conn, sid, journal)


# ---- files, journal, archive


def _copy_into(src: Path, dst: Path, token: str | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + f".hx-tmp-{token or os.getpid()}")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _rm_empty_dir(p: Path) -> bool:
    if p.is_symlink() or not p.is_dir():
        return False
    for x in list(p.iterdir()):
        if not (x.is_dir() and not x.is_symlink() and _rm_empty_dir(x)):
            return False
    try:
        p.rmdir()
        return True
    except OSError:
        return False


def _clean_temps(ws: Path, token: str, rels) -> None:
    for rel in set(rels):
        p = ws.joinpath(*rel.split("/"))
        try:
            p.with_name(p.name + f".hx-tmp-{token}").unlink(missing_ok=True)
        except OSError:
            pass


def _put_files(cfg, sid: str, folder: Path, journal: dict) -> None:
    ws = cfg.workspace(sid)
    token = journal.get("token") or str(os.getpid())
    all_rels = set(journal.get("restore", [])) | set(journal.get("normal", [])) | set(journal.get("remove", []))
    _clean_temps(ws, token, all_rels)                     # before anything is removed or written
    for rel in journal.get("remove", []):
        p = ws.joinpath(*rel.split("/"))
        if p.is_symlink() or not p.is_file():
            continue
        p.unlink()
        parent = p.parent
        while parent != ws and parent.is_dir():
            try:
                parent.rmdir(); parent = parent.parent
            except OSError:
                break
    for rel in journal.get("dirs", []):
        ws.joinpath(*rel.split("/")).mkdir(parents=True, exist_ok=True)
    for rel in journal.get("restore", []):
        p = ws.joinpath(*rel.split("/"))
        for i in range(1, len(rel.split("/"))):
            ap = ws.joinpath(*rel.split("/")[:i])
            if ap.is_symlink():
                raise RollbackError(f"cannot write {rel}: {ap} is a symlink")
        if p.is_dir() and not p.is_symlink():
            _rm_empty_dir(p)
            if p.exists():
                raise RollbackError(f"cannot write {rel}: a folder that is not empty is in the way")
        src = folder / journal.get("stage", "stage") / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".hx-tmp-{token}")
        try:
            tmp.write_bytes(src.read_bytes())
            os.replace(tmp, p)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    _clean_temps(ws, token, all_rels)                     # nothing of ours is left in the workspace


def _revert_files(cfg, sid: str, folder: Path, meta: dict, journal: dict) -> None:
    """On a failed apply: put the workspace back to the copies taken before it."""
    ws = cfg.workspace(sid)
    normal = set(meta.get("normal", []))
    for rel in journal.get("restore", []):
        if rel not in normal:
            p = ws.joinpath(*rel.split("/"))
            if p.is_file() and not p.is_symlink():
                p.unlink()
    for rel in meta.get("normal", []):
        src = folder / "files" / Path(*rel.split("/"))
        if src.is_file():
            _copy_into(src, ws.joinpath(*rel.split("/")), journal.get("token"))


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _new_archive(cfg, sid: str) -> Path:
    root = cfg.home / FOLDER / sid
    root.mkdir(parents=True, exist_ok=True)
    stamp, n = time.strftime("%Y%m%d-%H%M%S"), 0
    while True:
        p = root / f"{stamp}_{n:02d}"
        if not p.exists():
            p.mkdir(parents=True)
            try:
                p.chmod(0o700)
            except OSError:
                pass
            return p
        n += 1


def _fill_archive(cfg, sid: str, folder: Path, meta: dict, stage: dict[str, bytes], normal: list[str]) -> None:
    ws = cfg.workspace(sid)
    for rel in normal:
        _copy_into(ws.joinpath(*rel.split("/")), folder / "files" / Path(*rel.split("/")))
    _archive_db(cfg, sid, folder / "session.db")
    for rel, data in stage.items():
        dst = folder / "stage" / Path(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    _write_json(folder / "meta.json", meta)


def _apply(cfg, store, sid: str, folder: Path, meta: dict, journal: dict) -> None:
    _write_json(folder / "journal.json", journal)
    try:
        _put_files(cfg, sid, folder, journal)
        _apply_journal_db(store.conn, sid, folder, journal)
    except BaseException as e:
        put_back = False
        try:
            _revert_files(cfg, sid, folder, meta, journal); put_back = True
        except OSError:
            pass                                                    # the journal stays for recover()
        if put_back:
            journal["state"] = "aborted"
            _write_json(folder / "journal.json", journal)
        raise RollbackError(f"the rollback failed and was put back where it could: {e}") from e
    journal["state"] = "done"
    _write_json(folder / "journal.json", journal)


# ---- public


def live_owner(cfg, sid: str) -> int | None:
    """The pid of the process that has a kernel of this session now, if it is alive."""
    p = cfg.home / "kernels" / f"{sid}.owner"
    try:
        pid = int(p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        try:
            p.unlink()
        except OSError:
            pass
        return None
    return pid


def plan(cfg, store, sid: str, cycle: int) -> dict:
    """Everything a rollback to the end of `cycle` would do; nothing is changed."""
    if store.session(sid) is None:
        raise RollbackError(f"no session {sid!r}")
    rows = store.cycles(sid)
    if not rows:
        raise RollbackError(f"session {sid}: there are no cycles yet; nothing changed")
    nums = [x["num"] for x in rows]
    if cycle < 0 or (cycle > 0 and cycle not in nums):
        raise RollbackError(f"no cycle {cycle} in session {sid} (there are {nums[0]}..{nums[-1]}); nothing changed")
    if cycle == 0:
        first = rows[0]
        target_rev, boundary, state = first["snapshot_in"], (first["in_turn_id"] or 1) - 1, None
        cut = nums[:]
    else:
        row = next(x for x in rows if x["num"] == cycle)
        target_rev = row["snapshot_out"]
        boundary = row["out_turn_id"] if row["out_turn_id"] is not None else (row["in_turn_id"] or 0)
        try:
            state = json.loads(row["state_out"] or "{}")
        except ValueError:
            state = {}
        cut = [x["num"] for x in rows if x["num"] > cycle]
    if versions.which() is None:
        raise RollbackError("git is not installed: the files cannot be brought back; nothing changed")
    if not target_rev or not versions.has_commit(cfg, sid, target_rev):
        raise RollbackError(f"the snapshot at the exit of cycle {cycle} is not in the history (it was not saved: no git, the history was full or the commit failed); nothing changed")
    target_paths = versions.files(cfg, sid, target_rev)
    target_bytes = versions.show_many(cfg, sid, target_rev, sorted(target_paths))
    if set(target_bytes) != target_paths:
        missing = sorted(target_paths - set(target_bytes))
        raise RollbackError(f"cannot read these files at the snapshot of cycle {cycle}: {', '.join(missing[:10])}; nothing changed")
    fp = _file_plan(cfg, sid, target_bytes)
    turns = store.conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=? AND id>?", (sid, boundary)).fetchone()[0]
    steps = store.conn.execute("SELECT COUNT(*) FROM steps WHERE session_id=? AND (assistant_turn_id>? OR observation_turn_id>?)", (sid, boundary, boundary)).fetchone()[0]
    first = store.conn.execute("SELECT id, content FROM turns WHERE session_id=? AND id>? AND role IN ('goal','goal_edit','user') ORDER BY id LIMIT 1", (sid, boundary)).fetchone()
    if first is not None:
        first_cut = {"turn_id": first["id"], "text": first["content"]}
    elif cut:
        row = next(x for x in rows if x["num"] == cut[0])
        first_cut = {"turn_id": row["in_turn_id"], "text": cycles.asked(store, row)}
    else:
        first_cut = None
    return {"sid": sid, "cycle": cycle, "rev": target_rev, "boundary": boundary, "cut": cut, "state": state,
            "target_paths": sorted(target_paths), "target_bytes": target_bytes, "fp": fp,
            "turns": turns, "steps": steps, "first_cut": first_cut}


WHY_RU = {"over 20 MiB": "больше 20 МБ", "excluded folder": "папка не хранится в истории", "symlink": "ссылка",
           "unreadable": "файл не читается", "not a regular file": "не обычный файл"}


def _names(xs, limit: int = 12) -> str:
    xs = list(xs)
    return ", ".join(xs[:limit]) + (f" и ещё {len(xs) - limit}" if len(xs) > limit else "")


def _unheld_for_page(items) -> list[tuple[str, str]]:
    """Only what a person cares about: large files, repositories, links, unreadable files.
    Service folders (.tmp, __pycache__, caches, venvs, node_modules) are not named in the dialog."""
    out = []
    for rel, why in items:
        if why == "excluded folder":
            if rel.rstrip("/").rsplit("/", 1)[-1] == ".git":
                out.append((rel, "репозиторий"))
            continue
        out.append((rel, WHY_RU.get(why, why)))
    return out


def _file_lines(fp: dict) -> list[str]:
    lines = []
    if fp["restore"]:
        lines.append(f"Вернутся файлы: {_names(fp['restore'])}.")
    if fp["remove"]:
        lines.append(f"Пропадут файлы: {_names(fp['remove'])}.")
    if not fp["restore"] and not fp["remove"]:
        lines.append("Файлы не изменятся.")
    unheld = _unheld_for_page(fp["unheld"])
    if unheld:
        lines.append("Нельзя вернуть: " + "; ".join(f"{r} ({why})" for r, why in unheld) + ".")
    return lines


def _message(text: str | None, lead: str) -> str:
    one = " ".join((text or "").split())
    return lead + "«" + (one[:160] + ("…" if len(one) > 160 else "")) + "»."


def describe_ru(p: dict) -> list[str]:
    """The plan in plain Russian for the page dialog: warning first, then the message, the files, and undo."""
    fc = p.get("first_cut")
    lines = ["Сообщения ниже будут потеряны."]
    if fc and fc.get("text"):
        lines.append(_message(fc.get("text"), "Сообщение вернётся в поле ввода: "))
    lines.extend(_file_lines(p["fp"]))
    lines.append("Этот возврат можно отменить.")
    return lines


def describe_undo_ru(p: dict) -> list[str]:
    """The undo plan in plain Russian for the page dialog."""
    fc = p.get("first_cut")
    lines = []
    if fc and fc.get("text"):
        lines.append(_message(fc.get("text"), "Сообщение вернётся в чат: "))
    else:
        lines.append("Вырезанная история вернётся в чат.")
    lines.extend(_file_lines(p["fp"]))
    if p.get("new_turns"):
        lines.append("Новые сообщения после возврата будут убраны.")
    return lines


def public(p: dict, dry_run: bool) -> dict:
    """The plan as JSON for the page, without bytes."""
    return {"ok": True, "dry_run": dry_run, "session": p["sid"], "cycle": p["cycle"], "archive": p.get("archive"),
            "cut": p["cut"], "turns": p["turns"], "steps": p["steps"], "restore": p["fp"]["restore"],
            "remove": p["fp"]["remove"], "unheld": p["fp"]["unheld"], "first_cut": p.get("first_cut"), "lines": describe_ru(p)}


def error_ru(text: str) -> str:
    """A refusal of rollback in plain Russian for the page."""
    t = str(text)
    if t.startswith("no session") or t.startswith("session ") and "no cycles yet" in t:
        return "нет такой сессии или в ней ещё нет циклов"
    if t.startswith("no cycle "):
        return "такого цикла нет в сессии"
    if "git is not installed" in t:
        return "git не установлен: вернуть файлы нельзя"
    if t.startswith("cannot put the workspace there without touching files not in the snapshots:"):
        why = t.split(":", 1)[1].split("; nothing changed")[0].strip()
        return "нельзя вернуть файлы, не затронув файлы вне сохранённой истории: " + why
    if "is not in the history" in t or t.startswith("the snapshot"):
        return "снимок этого цикла не сохранён в истории, вернуть файлы нельзя"
    if t.startswith("cannot read these files at the snapshot"):
        return "не удалось прочитать файлы в сохранённом снимке"
    if "there is no rollback to undo" in t:
        return "нет возврата, который можно отменить"
    if "the rollback failed" in t:
        return "возврат не удался, файлы оставлены как были"
    return t


def public_undo(p: dict, dry_run: bool) -> dict:
    return {"ok": True, "dry_run": dry_run, "cycle": p["cycle"], "restore": p["fp"]["restore"],
            "remove": p["fp"]["remove"], "unheld": p["fp"]["unheld"], "lines": describe_undo_ru(p)}


def undo_info(cfg, sid: str) -> dict | None:
    """The newest rollback that can still be undone, if any."""
    for p in archives(cfg, sid):
        try:
            meta = json.loads((p / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("kind") == "rollback" and not meta.get("undone_by"):
            return {"id": p.name, "target": meta.get("target"), "created_at": meta.get("created_at")}
    return None


def describe(p: dict, lines: list[str] | None = None, folder: Path | None = None) -> list[str]:
    fp, out = p["fp"], lines if lines is not None else []
    out.append(f"Rollback of session {p['sid']} to " + ("before cycle 1" if p["cycle"] == 0 else f"the end of cycle {p['cycle']}"))
    out.append(f"  snapshot: {p['rev'][:12]}, files at the target: {len(p['target_paths'])}")
    out.append(f"  cut cycles: {', '.join(map(str, p['cut'])) or 'none'}; turns to cut: {p['turns']}; steps to cut: {p['steps']}")
    out.append(f"  files to restore ({len(fp['restore'])}): {', '.join(fp['restore'][:20]) or 'none'}" + (" …" if len(fp["restore"]) > 20 else ""))
    out.append(f"  files to remove ({len(fp['remove'])}): {', '.join(fp['remove'][:20]) or 'none'}" + (" …" if len(fp["remove"]) > 20 else ""))
    if fp["unheld"]:
        shown = fp["unheld"][:20]
        out.append(f"  left untouched, not in the snapshots ({len(fp['unheld'])}): " + "; ".join(f"{r} ({why})" for r, why in shown) + (" …" if len(fp["unheld"]) > 20 else ""))
    out.append("  usage and money spent are kept; a task (goal) survives if it began before the cut, else it is rolled back with its turns")
    if folder is not None:
        out.append(f"  archive: {folder}")
    return out


def rollback(cfg, store, sid: str, cycle: int, dry_run: bool = False, out=print) -> dict:
    """Roll the session back to the exit of `cycle` (0: before cycle 1). Dry run: only say what will happen."""
    if not dry_run:
        from . import rlm
        rlm.close_live(cfg, sid)                            # a kernel in this process holds variables of the future
    p = plan(cfg, store, sid, cycle)
    if dry_run:
        for line in describe(p, folder=cfg.home / FOLDER / sid / "(not made in a dry run)"):
            out(line)
        out("dry run: nothing changed")
        return p
    fp = p["fp"]
    folder = _new_archive(cfg, sid)
    p["archive"] = folder.name
    meta = {"kind": "rollback", "session": sid, "target": cycle, "target_rev": p["rev"], "boundary": p["boundary"],
            "first_cut": p.get("first_cut"), "cut_cycles": p["cut"], "restore": fp["restore"], "remove": fp["remove"], "target_dirs": fp["target_dirs"],
            "normal": sorted(fp["normal"]), "dirs": fp["dirs"], "unheld": fp["unheld"], "created_at": now(),
            "status": "done", "undone_by": None}
    for line in describe(p, folder=folder):
        out(line)
    _fill_archive(cfg, sid, folder, meta, {r: p["target_bytes"][r] for r in fp["restore"]}, sorted(fp["normal"]))
    journal = {"kind": "rollback", "session": sid, "target": cycle, "state": "prepared", "token": secrets.token_hex(8),
               "restore": fp["restore"], "remove": fp["remove"], "normal": sorted(fp["normal"]), "dirs": fp["target_dirs"], "stage": "stage",
               "db": {"kind": "rollback", "boundary": p["boundary"], "target": cycle, "state": p["state"]}}
    _apply(cfg, store, sid, folder, meta, journal)
    out(f"rolled back: session {sid} is at the end of cycle {cycle}; its archive is {folder}")
    return p


def archives(cfg, sid: str) -> list[Path]:
    root = cfg.home / FOLDER / sid
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir() and (p / "meta.json").is_file()), key=lambda p: p.name, reverse=True)


def undo(cfg, store, sid: str, archive_id: str | None = None, dry_run: bool = False, out=print) -> dict:
    """Undo the newest rollback (or the one named): restore what was cut. Another archive keeps this state too."""
    found = archives(cfg, sid)
    if archive_id:
        found = [p for p in found if p.name == archive_id]
    found = [p for p in found if (lambda m: m.get("kind") == "rollback" and not m.get("undone_by"))(json.loads((p / "meta.json").read_text(encoding="utf-8")))]
    if not found:
        raise RollbackError(f"session {sid}: there is no rollback to undo; nothing changed")
    folder = found[0]
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    if not dry_run:
        from . import rlm
        rlm.close_live(cfg, sid)
    src_files = folder / "files"
    target_bytes = {rel: (src_files / Path(*rel.split("/"))).read_bytes()
                     for rel in sorted(p.relative_to(src_files).as_posix() for p in src_files.rglob("*") if p.is_file())}
    fp = _file_plan(cfg, sid, target_bytes)
    calls = meta.get("target", "?")
    boundary = meta.get("boundary")
    new_turns = store.conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=? AND id>?", (sid, boundary)).fetchone()[0] if boundary is not None else 0
    p = {"sid": sid, "cycle": calls, "rev": meta.get("target_rev", ""), "boundary": boundary,
         "first_cut": meta.get("first_cut"), "new_turns": new_turns, "state": None,
         "target_paths": sorted(target_bytes), "target_bytes": target_bytes, "fp": fp,
         "turns": 0, "steps": 0, "undo_of": folder.name, "undo_dirs": meta.get("dirs", [])}
    out(f"Undo of rollback {folder.name}: put session {sid} back as it was after cycle {calls}")
    out(f"  files to restore ({len(fp['restore'])}): {', '.join(fp['restore'][:20]) or 'none'}")
    out(f"  files to remove ({len(fp['remove'])}): {', '.join(fp['remove'][:20]) or 'none'}")
    if fp["unheld"]:
        out(f"  left untouched, not in the snapshots: " + "; ".join(f"{r} ({why})" for r, why in fp["unheld"][:20]))
    if dry_run:
        out("dry run: nothing changed")
        return p
    new = _new_archive(cfg, sid)
    new_meta = {"kind": "undo", "session": sid, "target": f"undo {folder.name}", "undo_of": folder.name,
                 "target_rev": "", "boundary": None, "cut_cycles": [], "restore": fp["restore"], "remove": fp["remove"],
                 "target_dirs": meta.get("dirs", []), "normal": sorted(fp["normal"]), "dirs": fp["dirs"],
                 "unheld": fp["unheld"], "created_at": now(), "status": "done", "undone_by": None}
    _fill_archive(cfg, sid, new, new_meta, {r: target_bytes[r] for r in fp["restore"]}, sorted(fp["normal"]))
    journal = {"kind": "undo", "session": sid, "state": "prepared", "token": secrets.token_hex(8), "restore": fp["restore"], "remove": fp["remove"],
               "normal": sorted(fp["normal"]), "dirs": meta.get("dirs", []), "stage": "stage", "db": {"kind": "undo", "src": str(folder / "session.db")}}
    _apply(cfg, store, sid, new, new_meta, journal)
    meta["undone_by"] = new.name
    _write_json(folder / "meta.json", meta)
    out(f"undone: session {sid} is back as it was before rollback {folder.name}; the archive of this undo is {new}")
    return p


def recover(cfg, store=None) -> list[str]:
    """Complete any rollback/undo whose process died in the middle. Returns what was completed."""
    done = []
    root = cfg.home / FOLDER
    if not root.is_dir():
        return done
    own = None
    for journal_path in sorted(root.glob("*/*/journal.json")):
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if journal.get("state") == "done" or journal.get("state") == "aborted":
            continue
        folder, sid = journal_path.parent, journal.get("session")
        if not sid:
            continue
        if store is None:
            from .store import Store
            own = Store(cfg.db_path)
            store = own
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8")) if (folder / "meta.json").is_file() else {}
            _put_files(cfg, sid, folder, journal)
            _apply_journal_db(store.conn, sid, folder, journal)
            journal["state"] = "done"
            _write_json(journal_path, journal)
            done.append(str(folder))
        except Exception:
            continue
    if own is not None:
        own.close()
    return done
