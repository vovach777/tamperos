"""Cycles of a session: one word of the user and everything until the answer, with a snapshot of the workspace at
each border.

The database is the index of the history: a cycle names its message turn, its answer turn and the commits of
hx/versions at its entry and exit. The exit against the entry is the artifacts of the answer. Nothing in git is
looked up by a name other than a snapshot stored here.
"""
from __future__ import annotations

import base64
import json
import re

from . import versions

MESSAGE_ROLES = ("goal", "goal_edit", "user")


def message_id(sid: str, number: int) -> str:
    """The one name of a user's message everywhere: page (#N), marks, task and the fork command."""
    return f"{sid} · {int(number)}"


def parse_message_id(value) -> tuple[str, int] | None:
    """(session, number) from '<session> · <N>', '<session> #<N>', '#<N>' or '<N>'; None if it is not one.
    A bare number has session ''. A session with spaces is not accepted (session names have none)."""
    t = str(value or "").strip().strip("`")
    m = re.fullmatch(r"([A-Za-z0-9_-]{1,64})\s*(?:·|#)\s*#?(\d+)", t)
    if m:
        return m.group(1), int(m.group(2))
    m = re.fullmatch(r"#?(\d+)", t)
    return ("", int(m.group(1))) if m else None


def message_refs(store, sid: str, text: str) -> list[tuple[str, int]]:
    """The message ids in the text that surely exist: a full '<session> · <N>' only when that session is
    really in the database, and a short '#N' only when this chat has message N.
    Everything else (file sizes, colours, issue numbers) is plain text and gives nothing."""
    humans = [t["content"] for t in store.turns(sid) if t["role"] in MESSAGE_ROLES]
    found, seen, spans = [], set(), []
    for m in re.finditer(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_-]{1,64})\s*·\s*#?(\d+)", text or ""):
        spans.append(m.span())
        rsid, num = m.group(1), int(m.group(2))
        if rsid != sid:
            continue                                  # an id of another chat is plain text in the context
        if not (1 <= num <= len(humans)):
            continue
        key = (rsid, num)
        if key not in seen:
            seen.add(key); found.append(key)
    for m in re.finditer(r"(?<![A-Za-z0-9_-])#(\d+)\b", text or ""):
        if any(a <= m.start() < b for a, b in spans):
            continue
        num = int(m.group(1)); key = ("", num)
        if 1 <= num <= len(humans) and key not in seen:
            seen.add(key); found.append(key)
    return found


def reference_notice(store, sid: str, text: str) -> str:
    """A short, neutral runtime event for the model when the user's message surely names a message of this chat:
    '#3' or '<session> · 3'. '' otherwise (other chats' ids are plain text), with no refusal."""
    refs = message_refs(store, sid, text)
    if not refs:
        return ""
    humans = [t["content"] for t in store.turns(sid) if t["role"] in MESSAGE_ROLES]
    lines = []
    for rsid, num in refs:
        changes = sorted({p for c in store.cycles(sid) if message_no(store, c) == num for p in changed(c)})
        short = " ".join(humans[num - 1].split())
        if len(short) > 300:
            short = short[:300] + "…"
        line = f"Message #{num} ({message_id(sid, num)}): {short}"
        if changes:
            names = changes[:10]
            line += "\nFiles after it: " + ", ".join(names) + (f" and {len(changes) - 10} more" if len(changes) > 10 else "")
        lines.append(line)
    return '<runtime_event kind="message_ref">\n' + "\n".join(lines) + "\n</runtime_event>"


def before_message(store, sid: str, number: int) -> int:
    """The cycle number of the border just before the user's message `number` (0 before the first message)."""
    for c in store.cycles(sid):
        if message_no(store, c) == int(number):
            return int(store.conn.execute("SELECT COALESCE(MAX(num),0) FROM cycles WHERE session_id=? AND num<?",
                                           (sid, c["num"])).fetchone()[0])
    raise ValueError(f"no message {number} in session {sid!r}")


def message_turn(store, sid: str):
    """The latest turn that is a word of the user: a goal, a goal edit, a message or GO ON."""
    for t in reversed(store.turns(sid)):
        if t["role"] in MESSAGE_ROLES or (t["role"] == "notice" and t["content"].startswith("GO ON:")):
            return t
    return None


def asked(store, row) -> str:
    """What the user asked in this cycle: the content of its message turn."""
    if row is None or row["in_turn_id"] is None:
        return ""
    t = store.conn.execute("SELECT content FROM turns WHERE id=?", (row["in_turn_id"],)).fetchone()
    return t["content"] if t else ""


def changed(row) -> set[str]:
    """The paths new, changed or deleted between the entry and the exit of a cycle."""
    try:
        return set(json.loads(row["changed"] or "[]"))
    except (TypeError, ValueError):
        return set()


def state(store, sid: str) -> str:
    """The session and its latest task as they are now, to put the DB back at a cycle's exit."""
    s, t = store.session(sid), store.task_at(sid)
    return json.dumps({"session": {"goal": s["goal"], "status": s["status"]} if s else None,
                        "task": dict(t) if t is not None else None}, ensure_ascii=False)


def start(cfg, store, sid: str, owner: str = ""):
    """The open cycle of this message, started at the workspace as it is now if there is none.
    None: no word of the user is waiting (an empty greeting is not a cycle)."""
    row = store.open_cycle(sid)
    if row is not None:
        return row
    turn = message_turn(store, sid)
    if turn is None:
        return None
    task = store.task_at(sid)
    last = store.conn.execute("SELECT * FROM cycles WHERE session_id=? ORDER BY num DESC LIMIT 1", (sid,)).fetchone()
    if last is not None and last["in_turn_id"] == turn["id"] and last["status"] in ("error", "stopped", "killed"):
        # the same message tried again (provider refused, stopped, killed): one message is one cycle
        store.reopen_cycle(last["id"], owner, task["id"] if task is not None else None)
        return store.cycle(last["id"])
    num = store.next_cycle_num(sid)
    rev = versions.commit(cfg, sid, f"cycle {num} in") or ""
    cid = store.add_cycle(sid, task["id"] if task is not None else None, turn["id"], rev, owner)
    return store.cycle(cid)


def finish(cfg, store, sid: str, status: str = "done", out_turn_id=None):
    """Close the open cycle: take the exit snapshot, compare it with the entry and save the difference.
    None when no cycle was open."""
    row = store.open_cycle(sid)
    if row is None:
        return None
    rev = versions.commit(cfg, sid, f"cycle {row['num']} out") or ""
    diff = sorted({p for _, p in versions.changed(cfg, sid, row["snapshot_in"] or None, rev or None)})
    if out_turn_id is None:
        last = store.last_assistant(sid)
        out_turn_id = last["id"] if last is not None and last["id"] > (row["in_turn_id"] or 0) else None
    store.finish_cycle(row["id"], status, out_turn_id, rev, json.dumps(diff, ensure_ascii=False), state(store, sid))
    return store.cycle(row["id"])


def reconcile(cfg, store, sid: str, owner: str = "") -> list:
    """Close cycles left open by a dead run (one whose owner is not this run) as killed, with an exit snapshot."""
    out = []
    for row in store.open_cycles(sid):
        if owner and row["owner"] == owner:
            continue
        done = finish(cfg, store, sid, "killed")
        if done is not None:
            out.append(done)
    return out


def latest_closed(store, sid: str, after_num: int = 0):
    """The latest closed cycle of a session (by number), None if none."""
    return store.latest_closed_cycle(sid, after_num)


def _safe_rel(path: str) -> bool:
    parts = path.split("/")
    return bool(path) and not path.startswith("/") and all(p not in ("", ".", "..", ".git") for p in parts) and "\0" not in path


def message_no(store, row) -> int:
    """The number of the user's message this cycle belongs to: the count of human turns up to its message turn.
    Cycles added for GO ON or a step limit have the same number as the message they continue."""
    if row["in_turn_id"] is None:
        return 0
    return int(store.conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=? AND id<=? AND role IN ('goal','goal_edit','user')",
                                   (row["session_id"], row["in_turn_id"])).fetchone()[0])


def for_page(store, sid: str) -> list[dict]:
    """Cycles of a session for the page: number, the message, its page message number, status and changed paths."""
    return [{"num": r["num"], "id": message_id(sid, message_no(store, r)), "asked": asked(store, r),
             "message_no": message_no(store, r), "status": r["status"],
             "changed": sorted(changed(r))} for r in store.cycles(sid)]


def _cycle_json(store, row, current: bool = False) -> dict:
    m = message_no(store, row)
    return {"num": row["num"], "id": message_id(row["session_id"], m), "session": row["session_id"],
            "number": m, "asked": asked(store, row), "changed": sorted(changed(row)), "status": row["status"],
            "snapshot_in": row["snapshot_in"], "snapshot_out": row["snapshot_out"], "current": current, "task_id": row["task_id"]}


def answer(cfg, store, sid: str, ask: dict) -> dict:
    """Answer a request of the kernel about the cycles (the `task` object). All history access goes through the DB."""
    what = ask.get("task")
    if what == "history":
        from . import digest
        return digest.answer(store, sid, ask, cfg=cfg)
    if what == "volume":
        from . import volumes
        return volumes.close_from_model(cfg, store, sid, str(ask.get("learned") or ""))
    if what == "cycles":
        return {"session": sid, "cycles": [_cycle_json(store, r) for r in store.cycles(sid) if r["status"] != "open"]}
    if what == "current":
        row = store.open_cycle(sid)
        return {"cycle": _cycle_json(store, row, current=True) if row is not None else None}
    try:
        num = int(ask.get("cycle"))
    except (TypeError, ValueError):
        return {"error": "cycle must be a number"}
    row = store.conn.execute("SELECT * FROM cycles WHERE session_id=? AND num=?", (sid, num)).fetchone()
    if row is None:
        return {"error": f"no cycle {num} in session {sid}"}
    rev = row["snapshot_in"] if ask.get("ref") == "in" else row["snapshot_out"]
    if not rev:
        return {"error": f"cycle {num} has no snapshot (no git, the history was full, or the commit failed)"}
    if what == "tree":
        return {"paths": sorted(versions.files(cfg, sid, rev))}
    if what == "file":
        path = str(ask.get("path") or "")
        if not _safe_rel(path):
            return {"error": f"not a file of the workspace: {path!r}"}
        data = versions.show(cfg, sid, rev, path)
        if data is None:
            return {"error": f"no file {path!r} in cycle {num}"}
        return {"data": base64.b64encode(data).decode("ascii")}
    return {"error": f"unknown request {what!r}"}


def last_num(cfg, sid: str) -> int:
    """The number of the last cycle of a session, 0 if there is none."""
    if not cfg.db_path.exists():
        return 0
    from .store import Store
    s = Store(cfg.db_path)
    try:
        return int(s.conn.execute("SELECT COALESCE(MAX(num),0) FROM cycles WHERE session_id=?", (sid,)).fetchone()[0])
    finally:
        s.close()
