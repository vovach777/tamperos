"""Feedback from the page when a user's message named an id of another chat.

Kept in one plain local file, HX_HOME/feedback.jsonl, one JSON record per asked case:
time, session, id asked for, the user's message and the answer ("" when skipped).
Nothing is sent anywhere. `hx feedback` lists the records.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .store import now

FILE = "feedback.jsonl"
_lock = threading.Lock()


def path(cfg) -> Path:
    return cfg.home / FILE


def records(cfg) -> list[dict]:
    p = path(cfg)
    if not p.is_file():
        return []
    out = []
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            x = json.loads(line)
        except ValueError:
            continue
        if isinstance(x, dict):
            out.append(x)
    return out


def add(cfg, session: str, asked_id: str, message: str, answer: str = "") -> dict:
    rec = {"time": now(), "session": str(session or ""), "id": str(asked_id or ""),
           "message": str(message or ""), "answer": str(answer or "")}
    with _lock:
        p = path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return rec


def remove_session(cfg, sids) -> int:
    """Remove every record of these sessions; the file goes when nothing is left."""
    gone = set(sids)
    with _lock:
        p = path(cfg)
        if not p.is_file():
            return 0
        rows = records(cfg)
        keep = [x for x in rows if x.get("session") not in gone]
        removed = len(rows) - len(keep)
        if not removed:
            return 0
        if not keep:
            p.unlink(missing_ok=True)
            return removed
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            for x in keep:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        try:
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)
        return removed


def lines(cfg) -> list[str]:
    """The plain list shown by `hx feedback`."""
    out = []
    for x in records(cfg):
        out.append(f"{x.get('time', '')}  session {x.get('session', '') or '(new chat)'}  id {x.get('id', '')}")
        out.append(f"  message: {x.get('message', '')}")
        out.append(f"  answer: {x.get('answer', '') or '(no answer)'}")
    return out
