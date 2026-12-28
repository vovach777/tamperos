"""Fork of a session at the border of a cycle.

A new session gets the rows of the old one up to that border and a copy of its workspace and file history.
The original session is only read: its rows, files, repository and HEAD are not touched, by the fork or by
anything done in the fork later. The fork has its own HX_HOME/versions/<new>.git (no alternates, no shared files).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

from . import files, rollback, versions
from .store import now, sha

FOLDER = "forks"
NO_LOSS = frozenset((".tmp", ".root", "__pycache__", ".mypy_cache", ".pytest_cache", ".ipynb_checkpoints"))  # made by the harness or made again


class ForkError(RuntimeError):
    pass


def _cols(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _insert(conn, table: str, values: dict) -> int:
    cols = [c for c in values if c in _cols(conn, table)]
    cur = conn.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [values[c] for c in cols])
    return int(cur.lastrowid)


def _name_taken(cfg, store, name: str) -> bool:
    if store.session(name) is not None or cfg.workspace(name).exists() or versions.repo(cfg, name).exists():
        return True
    deleted = cfg.home / "deleted"
    if deleted.is_dir():
        for p in deleted.glob("*.zip"):
            if p.stem.endswith("_" + name) or ("_" + name + "_") in p.stem:
                return True
    return False


def _new_name(cfg, store, old_sid: str) -> str:
    """A fresh name with a random part; never the parent's or any existing/deleted chat's name."""
    web_base = re.match(r"^(web-\d{4}-[0-9a-f]{6})", old_sid or "")
    while True:
        if web_base:
            cand = web_base.group(1) + "-" + secrets.token_hex(4)
        elif (old_sid or "").startswith("web-"):
            cand = f"web-{time.strftime('%m%d')}-{secrets.token_hex(3)}"
        else:
            tail = "-fork-" + secrets.token_hex(4)
            cand = (old_sid or "session")[:64 - len(tail)] + tail
        if cand != old_sid and not _name_taken(cfg, store, cand):
            return cand


def _rewrite(text: str | None, old_sid: str, new_sid: str, old_path: str, new_path: str) -> str | None:
    """Inherited answers keep their words and their ?rev=, but their mark and file links name the fork."""
    if not text:
        return text
    if old_path and new_path:
        text = text.replace(old_path, new_path)
    return re.sub(r"^`" + re.escape(old_sid) + r"( · \d+`)", lambda m: "`" + new_sid + m.group(1), text, count=1, flags=re.M)


def _human_turn(store, sid: str, after: int, before: int | None = None):
    sql, args = "SELECT id, content FROM turns WHERE session_id=? AND id>? AND role IN ('goal','goal_edit','user')", [sid, after]
    if before is not None:
        sql += " AND id<=?"; args.append(before)
    return store.conn.execute(sql + " ORDER BY id LIMIT 1", args).fetchone()


def _plan_state(store, old_sid: str, rows: list, target: int, boundary: int):
    if target == 0:
        return None
    row = next(x for x in rows if x["num"] == target)
    try:
        return json.loads(row["state_out"] or "{}")
    except ValueError:
        return {}


def plan(cfg, store, old_sid: str, cycle: int | None = None) -> dict:
    """What a fork at the end of `cycle` would copy; None or "last" is the whole chat at its last finished cycle."""
    sess = store.session(old_sid)
    if sess is None:
        raise ForkError(f"no session {old_sid!r}")
    rows = store.cycles(old_sid)
    finished = [x for x in rows if x["status"] != "open"]
    whole = cycle is None
    if whole:
        if not finished:
            raise ForkError("this chat has no finished answer to fork yet")
        target = finished[-1]["num"]
    else:
        try:
            target = int(cycle)
        except (TypeError, ValueError):
            raise ForkError("cycle must be a number")
        if target < 0:
            raise ForkError("cycle must be 0 or a positive number")
        if target > 0:
            row = next((x for x in rows if x["num"] == target), None)
            if row is None:
                raise ForkError(f"no cycle {target} in session {old_sid!r}")
            if row["status"] == "open" or not row["snapshot_out"]:
                raise ForkError(f"cycle {target} is still being written or has no snapshot; wait for the answer")
    if not rows:
        raise ForkError("this session has no cycles to fork")
    open_cycle = store.open_cycle(old_sid)
    last_finished = finished[-1]["num"] if finished else 0
    if target == 0:
        first = rows[0]
        rev = first["snapshot_in"]
        boundary = (first["in_turn_id"] or 1) - 1
        inherited = 0
        state = None
    else:
        row = next(x for x in rows if x["num"] == target)
        rev = row["snapshot_out"]
        boundary = row["out_turn_id"] if row["out_turn_id"] is not None else (row["in_turn_id"] or 0)
        state = _plan_state(store, old_sid, rows, target, boundary)
        inherited = sum(1 for x in rows if x["num"] <= target)
    if not rev or not versions.has_commit(cfg, old_sid, rev):
        raise ForkError(f"the snapshot at the end of cycle {target} is not in the history; nothing is forked")
    target_paths = versions.files(cfg, old_sid, rev)
    target_bytes = versions.show_many(cfg, old_sid, rev, sorted(target_paths))
    if set(target_bytes) != target_paths:
        missing = sorted(target_paths - set(target_bytes))
        raise ForkError(f"cannot read files at the snapshot of cycle {target}: {', '.join(missing[:10])}; nothing is forked")
    normal, unheld, dirs = rollback.scan(cfg, old_sid)
    ws = cfg.workspace(old_sid)
    same = set(normal) == set(target_bytes)
    if same:
        for rel, data in target_bytes.items():
            try:
                if (ws.joinpath(*rel.split("/")).read_bytes()) != data:
                    same = False; break
            except OSError:
                same = False; break
    uncopyable = [u for u in unheld if u[1] in ("unreadable", "not a regular file")]
    copy_unheld = (target == last_finished) and (open_cycle is None) and same
    if copy_unheld:
        not_brought = _warning_unheld(uncopyable)
    else:
        not_brought = _warning_unheld(unheld)
    # the first user's message after the target border: the page puts its text into the input field
    first = None if whole else _human_turn(store, old_sid, boundary)
    first_cut = {"turn_id": first["id"], "text": first["content"]} if first is not None else None
    name = _new_name(cfg, store, old_sid)
    return {"parent": old_sid, "target": target, "whole": whole, "rev": rev, "boundary": boundary,
            "inherited": inherited, "state": state, "target_paths": sorted(target_paths), "target_bytes": target_bytes,
            "normal": normal, "unheld": unheld, "dirs": dirs, "copy_unheld": copy_unheld,
            "not_brought": not_brought, "first_cut": first_cut, "name": name,
            "workspace": str(cfg.workspace(name))}


def _warning_unheld(items) -> list[list]:
    """What was not brought, with a plain Russian reason (all unheld kinds, service folders too)."""
    out = []
    for rel, why in items:
        if why == "excluded folder":
            name = rel.rstrip("/").rsplit("/", 1)[-1]
            if name in NO_LOSS:
                continue
            label = "репозиторий" if name == ".git" else "папка не перенесена"
        else:
            label = {"over 20 MiB": "больше 20 МБ", "symlink": "ссылка", "unreadable": "файл не читается",
                      "not a regular file": "не обычный файл"}.get(why, why)
        out.append([rel, label])
    return out


def _lines_ru(plan: dict) -> list[str]:
    out = []
    fc = plan.get("first_cut")
    out.append(("Сообщение: «" + " ".join(fc["text"].split())[:160] + "».") if fc and not plan.get("whole") else "Весь чат до последнего ответа.")
    if plan["not_brought"]:
        out.append("Не перенесено: " + "; ".join(f"{r} ({why})" for r, why in plan["not_brought"]) +
                   ". Эти файлы не входят в снимки, и на этом рубеже неизвестно, что было тогда.")
    return out


def public(p: dict, dry_run: bool, created: dict | None = None) -> dict:
    d = created or p
    return {"ok": True, "dry_run": dry_run, "session": d.get("session") or p["name"], "parent": p["parent"],
            "cycle": p["target"], "whole": p["whole"], "inherited_cycles": p["inherited"], "copy_unheld": p["copy_unheld"],
            "not_brought": p["not_brought"], "first_cut": p.get("first_cut"), "lines": _lines_ru(p),
            "workspace": str(d.get("workspace") or p["workspace"]), "rev": p["rev"]}


def error_ru(text: str) -> str:
    t = str(text)
    if "no finished answer" in t:
        return "ответ ещё пишется: у чата пока нет законченного ответа для ветки"
    if "still being written" in t:
        return "ответ ещё пишется: дождитесь конца ответа"
    if "no session" in t:
        return "нет такой сессии"
    if "no cycle" in t:
        return "такого сообщения нет в истории чата"
    if "snapshot at the end" in t or "not in the history" in t:
        return "снимок этого рубежа не сохранён в истории: ветку сделать нельзя"
    if "not_brought" in t or "cannot be brought" in t:
        return "не всё можно перенести: эти файлы не входят в снимки"
    if "no cycles" in t:
        return "в этом чате ещё нет сообщений для ветки"
    return t


def _rewrite_of(cfg, old_sid: str, new_sid: str):
    tok = cfg.bridge_token()
    old_path = f"/{files.key(tok, old_sid)}/{quote(old_sid)}/"
    new_path = f"/{files.key(tok, new_sid)}/{quote(new_sid)}/"
    return lambda text: _rewrite(text, old_sid, new_sid, old_path, new_path)


def _copy_db(cfg, conn, p: dict, new_sid: str) -> dict:
    old_sid, boundary, target = p["parent"], p["boundary"], p["target"]
    rewrite = _rewrite_of(cfg, old_sid, new_sid)
    map_turns, map_tasks, map_steps = {}, {}, {}
    sess = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (old_sid,)).fetchone())
    state = p.get("state") or {}
    ses_state = state.get("session") if state else None
    goal, status = (ses_state.get("goal", ""), ses_state.get("status", "active")) if ses_state else ("", "active")
    _insert(conn, "sessions", {"id": new_sid, "goal": goal, "status": status, "contract": sess.get("contract", ""),
                                 "created_at": now(), "updated_at": now(), "parent_id": old_sid,
                                 "fork_cycle": target})
    turn_rows = conn.execute("SELECT * FROM turns WHERE session_id=? AND id<=? ORDER BY id", (old_sid, boundary)).fetchall()
    for t in turn_rows:
        d = dict(t); d.pop("id", None)
        d["session_id"] = new_sid
        content = rewrite(d["content"]) or ""
        if d.get("role") == "notice" and content.startswith('<runtime_event kind="message_ref">'):
            content = content.replace(old_sid, new_sid)       # the message it names is in the fork now
        d["content"] = content
        d["content_sha"] = sha(d["content"])
        map_turns[t["id"]] = _insert(conn, "turns", d)
    task_rows = conn.execute("SELECT * FROM tasks WHERE session_id=? AND goal_turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall()
    state_task = state.get("task") if state else None
    for t in task_rows:
        d = dict(t); d.pop("id", None)
        if state_task and t["id"] == state_task.get("id"):
            for k, v in state_task.items():
                if k != "id" and k in d:
                    d[k] = v
        d["session_id"] = new_sid
        d["goal_turn_id"] = map_turns.get(t["goal_turn_id"], t["goal_turn_id"])
        map_tasks[t["id"]] = _insert(conn, "tasks", d)
    step_rows = conn.execute("SELECT * FROM steps WHERE session_id=? AND assistant_turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall()
    for st in step_rows:
        d = dict(st); d.pop("id", None)
        d["session_id"] = new_sid
        d["assistant_turn_id"] = map_turns.get(st["assistant_turn_id"], st["assistant_turn_id"])
        d["observation_turn_id"] = map_turns.get(st["observation_turn_id"]) if st["observation_turn_id"] is not None else None
        map_steps[st["id"]] = _insert(conn, "steps", d)
    ctx_rows = conn.execute("SELECT * FROM contexts WHERE assistant_turn_id IN (SELECT id FROM turns WHERE session_id=? AND id<=?)", (old_sid, boundary)).fetchall()
    for x in ctx_rows:
        d = dict(x); d["assistant_turn_id"] = map_turns.get(x["assistant_turn_id"], x["assistant_turn_id"])
        _insert(conn, "contexts", d)
    cycle_rows = conn.execute("SELECT * FROM cycles WHERE session_id=? AND num<=? ORDER BY num", (old_sid, target)).fetchall() if target > 0 else []
    for cy in cycle_rows:
        d = dict(cy); d.pop("id", None)
        d["session_id"] = new_sid
        d["in_turn_id"] = map_turns.get(cy["in_turn_id"]) if cy["in_turn_id"] is not None else None
        d["out_turn_id"] = map_turns.get(cy["out_turn_id"]) if cy["out_turn_id"] is not None else None
        d["task_id"] = map_tasks.get(cy["task_id"]) if cy["task_id"] is not None else None
        d["owner"] = "fork"
        try:
            st = json.loads(d.get("state_out") or "{}")
        except ValueError:
            st = {}
        if cy["num"] == target and state:
            st = json.loads(json.dumps(state))
        if isinstance(st.get("task"), dict):
            st["task"]["id"] = map_tasks.get(st["task"].get("id"), st["task"].get("id"))
            st["task"]["goal_turn_id"] = map_turns.get(st["task"].get("goal_turn_id"), st["task"].get("goal_turn_id"))
        d["state_out"] = json.dumps(st, ensure_ascii=False)
        _insert(conn, "cycles", d)
    point_ids: dict[int, int] = {}
    for x in conn.execute("SELECT * FROM restore_points WHERE session_id=? AND turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall():
        d = dict(x); old_id = d.pop("id", None)
        if d.get("turn_id") not in map_turns:
            continue
        d["session_id"] = new_sid
        d["turn_id"] = map_turns[d["turn_id"]]
        new_id = _insert(conn, "restore_points", d)
        if old_id is not None:
            point_ids[int(old_id)] = new_id
    for x in conn.execute("SELECT * FROM digest_cuts WHERE session_id=? AND turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("turn_id") not in map_turns:
            continue
        d["session_id"] = new_sid
        d["turn_id"] = map_turns[d["turn_id"]]
        pu = d.get("points_upto", -1)
        if pu is not None and int(pu) >= 0:        # keep the border with the same set of points, under new ids
            mapped = [point_ids[oid] for oid in point_ids if oid <= int(pu)]
            d["points_upto"] = max(mapped) if mapped else 0
        _insert(conn, "digest_cuts", d)
    for x in conn.execute("SELECT * FROM volumes WHERE session_id=? AND last_turn_id<=? ORDER BY num, id", (old_sid, boundary)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("first_turn_id") not in map_turns or d.get("last_turn_id") not in map_turns:
            continue
        d["session_id"] = new_sid
        d["first_turn_id"] = map_turns[d["first_turn_id"]]
        d["last_turn_id"] = map_turns[d["last_turn_id"]]
        for k in ("text", "diff", "learned"):
            if d.get(k):
                d[k] = rewrite(d[k])
        _insert(conn, "volumes", d)
    for x in conn.execute("SELECT * FROM volume_preps WHERE session_id=? AND upto_turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("human_turn_id") not in map_turns or d.get("upto_turn_id") not in map_turns:
            continue
        d["session_id"] = new_sid
        d["human_turn_id"] = map_turns[d["human_turn_id"]]
        d["upto_turn_id"] = map_turns[d["upto_turn_id"]]
        if d.get("text"):
            d["text"] = rewrite(d["text"])
        _insert(conn, "volume_preps", d)
    for x in conn.execute("SELECT * FROM answer_images WHERE session_id=? AND turn_id<=? ORDER BY id", (old_sid, boundary)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("turn_id") not in map_turns:
            continue
        d["session_id"] = new_sid
        d["turn_id"] = map_turns[d["turn_id"]]
        _insert(conn, "answer_images", d)
    for x in conn.execute("SELECT * FROM nodes WHERE task_id IN (SELECT id FROM tasks WHERE session_id=? AND goal_turn_id<=?)", (old_sid, boundary)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("task_id") not in map_tasks:
            continue
        d["task_id"] = map_tasks[d["task_id"]]
        if d.get("checked_at_step") is not None:
            d["checked_at_step"] = map_steps.get(d["checked_at_step"])
        _insert(conn, "nodes", d)
    for x in conn.execute("SELECT * FROM reports WHERE task_id IN (SELECT id FROM tasks WHERE session_id=? AND goal_turn_id<=?)", (old_sid, boundary)).fetchall():
        if x["task_id"] not in map_tasks:
            continue
        task_old = next((t for t in task_rows if t["id"] == x["task_id"]), None)
        if state_task and task_old is not None and task_old["id"] == state_task.get("id") and state_task.get("status") != "closed":
            continue
        content = rewrite(x["content"]) or ""
        name = Path(x["path"]).name
        path = cfg.home / "logs" / f"{new_sid}_{name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _insert(conn, "reports", {"task_id": map_tasks[x["task_id"]], "path": str(path), "sha": sha(content),
                                   "content": content, "created_at": x["created_at"]})
    for x in conn.execute("SELECT * FROM knowledge WHERE session_id=?", (old_sid,)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("task_id") not in map_tasks or d.get("step_id") not in map_steps:
            continue
        d.update(session_id=new_sid, task_id=map_tasks[d["task_id"]], step_id=map_steps[d["step_id"]])
        _insert(conn, "knowledge", d)
    for x in conn.execute("SELECT * FROM milestones WHERE session_id=?", (old_sid,)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("task_id") not in map_tasks or d.get("step_id") not in map_steps:
            continue
        d.update(session_id=new_sid, task_id=map_tasks[d["task_id"]], step_id=map_steps[d["step_id"]])
        _insert(conn, "milestones", d)
    for x in conn.execute("SELECT * FROM file_snapshots WHERE session_id=?", (old_sid,)).fetchall():
        d = dict(x); d.pop("id", None)
        if d.get("step_id") not in map_steps:
            continue
        d.update(session_id=new_sid, step_id=map_steps[d["step_id"]])
        _insert(conn, "file_snapshots", d)
    for x in conn.execute("SELECT * FROM artifacts WHERE session_id=?", (old_sid,)).fetchall():
        d = dict(x)
        if d.get("last_step_id") not in map_steps:
            continue
        d.update(session_id=new_sid, last_step_id=map_steps[d["last_step_id"]])
        _insert(conn, "artifacts", d)
    # the new Python is empty and the workspace has another path: say it in the history
    notice = ('<runtime_event kind="fork">\n'
              f'This is a fork of session {old_sid}, taken at the end of cycle {target}.\n'
              'Your Python kernel is new and empty: nothing from the old kernel (variables, jobs, imports) is here.\n'
              f'Your workspace has another path: {cfg.workspace(new_sid)}. The inherited history and files are here.\n'
              '</runtime_event>')
    _insert(conn, "turns", {"session_id": new_sid, "role": "notice", "content": notice, "source": "harness",
                             "content_sha": sha(notice), "created_at": now()})
    return {"turns": len(map_turns), "tasks": len(map_tasks), "steps": len(map_steps)}


def _marker(cfg, token: str) -> Path:
    folder = cfg.home / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{token}.json"


def _drop_marker(cfg, store, mp: Path) -> str:
    """Clean up one marker: keep a committed fork, remove an uncommitted one. Only the paths of this marker."""
    try:
        m = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mp.unlink(missing_ok=True)
        return "removed ?"
    sid = m.get("session")
    if sid and store.session(sid) is not None:
        mp.unlink(missing_ok=True)                     # committed: the fork is whole
        return f"kept {sid}"
    home = str(cfg.home.resolve())
    for key in ("tmp_ws", "final_ws", "repo"):
        path = m.get(key)
        if not path:
            continue
        try:
            if not str(Path(path).resolve()).startswith(home):
                continue
        except OSError:
            continue
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    mp.unlink(missing_ok=True)
    return f"removed {sid}"


def recover(cfg, store) -> list[str]:
    """Clean up or finish markers left by a killed fork. A fork is a chat only once its DB row is committed."""
    done, folder = [], cfg.home / FOLDER
    if not folder.is_dir():
        return done
    for mp in sorted(folder.glob("*.json")):
        done.append(_drop_marker(cfg, store, mp))
    return done


def create(cfg, store, old_sid: str, cycle: int | None = None, allow_warnings: bool = False, out=print, planned: dict | None = None) -> dict:
    """Make the fork. Raises ForkError before anything is changed when it cannot be made as asked."""
    p = planned or plan(cfg, store, old_sid, cycle)
    if p["not_brought"] and not allow_warnings:
        raise ForkError("some files cannot be brought along: " + "; ".join(f"{r} ({why})" for r, why in p["not_brought"]))
    name = p["name"]
    if store.session(name) is not None or cfg.workspace(name).exists() or versions.repo(cfg, name).exists():
        name = _new_name(cfg, store, old_sid)
    token = secrets.token_hex(8)
    tmp_ws = cfg.workspaces / f".fork-{token}"
    final_ws = cfg.workspace(name)
    repo = versions.repo(cfg, name)
    mp = _marker(cfg, token)
    mp.write_text(json.dumps({"session": name, "tmp_ws": str(tmp_ws), "final_ws": str(final_ws), "repo": str(repo), "parent": old_sid, "cycle": p["target"]}, ensure_ascii=False), encoding="utf-8")
    try:
        tmp_ws.mkdir(parents=True, exist_ok=True)
        for rel, data in p["target_bytes"].items():
            dst = tmp_ws.joinpath(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        if p["copy_unheld"]:
            old_ws = cfg.workspace(old_sid)
            for rel, why in p["unheld"]:
                src = old_ws.joinpath(*rel.rstrip("/").split("/"))
                dst = tmp_ws.joinpath(*rel.rstrip("/").split("/"))
                if not os.path.lexists(src):
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                if why == "excluded folder":
                    if src.is_dir() and not src.is_symlink():
                        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
                    elif src.is_file() and not src.is_symlink():
                        shutil.copy2(src, dst)
                elif why == "symlink":
                    if os.path.lexists(dst):
                        os.unlink(dst)
                    os.symlink(os.readlink(src), dst)
                elif sys_regular(src):
                    shutil.copy2(src, dst)
            for rel in p["dirs"]:
                tmp_ws.joinpath(*rel.split("/")).mkdir(parents=True, exist_ok=True)
        rev = versions.fork_history(cfg, old_sid, name, p["rev"])
        if rev is None:
            raise ForkError("could not copy the file history; nothing is forked")
        with store.tx() as c:
            # re-check the name inside the write transaction
            if c.execute("SELECT 1 FROM sessions WHERE id=?", (name,)).fetchone() is not None:
                raise ForkError(f"session {name} already exists")
            _copy_db(cfg, c, p, name)
            if final_ws.exists():
                raise ForkError(f"workspace {final_ws} already exists")
            tmp_ws.rename(final_ws)
        mp.unlink(missing_ok=True)
        p["name"] = name
        return {"session": name, "parent": old_sid, "cycle": p["target"], "workspace": str(final_ws),
                "not_brought": p["not_brought"], "first_cut": p.get("first_cut"), "rev": p["rev"],
                "inherited_cycles": p["inherited"]}
    except BaseException as e:
        if mp.exists():
            _drop_marker(cfg, store, mp)              # only this fork's own files, never another request's
        if isinstance(e, ForkError):
            raise
        raise ForkError(f"could not make the fork: {e}") from e


def sys_regular(p: Path) -> bool:
    try:
        return p.stat().st_mode and p.is_file() and not p.is_symlink()
    except OSError:
        return False
