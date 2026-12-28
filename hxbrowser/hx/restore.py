"""The restore point of a finished message (rlm_digest).

After the final answer of a message the harness makes one more request in the same conversation (the same prefix and
tools, so the cache stays warm) and asks for a short JSON: the clean want and the material the user has. The answer
is a technical mark of the harness in `restore_points`, not a turn of the chat. Material is never retyped by the
model: it is a reference to exact words of the stored message or to a file, read through `history`.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

RESTORE_PROMPT = """Users write in haste, with typos and wrong terms; you know now what was really meant. Say it clean and short, for one who will continue without seeing this talk.
Answer with JSON only: {"want": "what the user wants, precise, with every ban and wish, also those said in passing; name the thing itself and its file paths, not 'the second one', 'it' or 'that'; a ban or wish only for this message is written as 'only in this turn: ...'", "have": [{"what": "short name of the material", "where": "..."}]}
- have: only material the user pasted or attached, never the task itself; [] if there is none. "where" is "file: relative/path", or "message: <first words> ... <last words>" with exact words of the pasted piece. Never write line numbers or "all".
Write in the language of the user. Invent nothing."""

MAX_HAVE = 20
MAX_MATERIAL = 100_000                 # chars read from a file when the cycle snapshot does not hold it

_FILE_PREFIX = re.compile(r"^(?:file|path|файл)\s*:\s*(.*)$", re.I | re.S)
_MSG_PREFIX = re.compile(r"^(?:message|msg|сообщение)\s*:\s*(.*)$", re.I | re.S)
_LINES = re.compile(r"\blines?\s+(\d+)(?:\s*[-–]\s*(\d+))?", re.I)
_CHARS = re.compile(r"\bchars?\s+(\d+)\s*[-–]\s*(\d+)", re.I)
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*")
_EMPTY_SPECS = {"all", "*", "whole", "entire", "everything", "все", "всё", "весь", "вся", "целиком"}
_pending: set[threading.Thread] = set()
_pending_lock = threading.Lock()


def _clean_spec(s: str) -> str:
    s = (s or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'«»":
        s = s[1:-1].strip()
    return s


def _find_span(text: str, first: str, last: str | None) -> tuple[int, int] | None:
    def find(words: str, start: int = 0):
        if not words:
            return None
        i = text.find(words, start)
        if i >= 0:
            return i, i + len(words)
        parts = words.split()
        if not parts:
            return None
        m = re.compile(r"\s+".join(re.escape(x) for x in parts), re.I).search(text, start)
        return (m.start(), m.end()) if m else None
    a = find(first)
    if a is None:
        return None
    if last is None:
        return a
    b = find(last, a[1])
    if b is None or b[1] <= a[0]:
        return None
    return a[0], b[1]


def _line_span(text: str, a: int, b: int) -> tuple[int, int] | None:
    rows = text.splitlines(keepends=True)
    if not rows or a < 1 or b < a:
        return None
    b = min(b, len(rows))
    if a > b:
        return None
    start = sum(len(x) for x in rows[:a - 1])
    end = start + sum(len(x) for x in rows[a - 1:b])
    return start, end


def message_span(text: str, where: str, allow_lines: bool = True) -> tuple[int, int] | None:
    """Exact character span of the material named by a stored `where`, in the stored message text."""
    m = _MSG_PREFIX.match(where or "")
    spec = _clean_spec(m.group(1) if m else (where or ""))
    if not spec or spec.lower() in _EMPTY_SPECS:
        return None
    ch = _CHARS.search(spec)
    if ch:
        a, b = max(0, int(ch.group(1))), int(ch.group(2))
        return (a, b) if b > a and a < len(text) else None
    ln = _LINES.search(spec)
    if ln:
        if not allow_lines:
            return None
        return _line_span(text, int(ln.group(1)), int(ln.group(2) or ln.group(1)))
    parts = _ELLIPSIS.split(spec, maxsplit=1) if _ELLIPSIS.search(spec) else [spec]
    first = _clean_spec(parts[0])
    last = _clean_spec(parts[1]) if len(parts) > 1 else None
    if first.lower() in _EMPTY_SPECS or (last is not None and (not last or last.lower() in _EMPTY_SPECS)):
        return None
    return _find_span(text, first, last)


def _message_where(text: str, start: int, end: int) -> str:
    if start < 0 or end <= start or start >= len(text):
        return ""
    end = min(end, len(text))
    la = text.count("\n", 0, start) + 1
    lb = text.count("\n", 0, max(start, end - 1)) + 1
    base = f"message: line {la}" if la == lb else f"message: lines {la}-{lb}"
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    return base if line_start == start and line_end == end else f"{base} chars {start}-{end}"


def file_path(where: str) -> str:
    m = _FILE_PREFIX.match(where or "")
    return _clean_spec(m.group(1)) if m else ""


def _safe_file(ws: Path, raw: str) -> Path | None:
    if not raw or "\0" in raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return None
    try:
        root = ws.resolve()
        full = (ws / p).resolve()
        if full != root and root not in full.parents:
            return None
        return full if full.is_file() else None
    except (OSError, ValueError):
        return None


def snapshot_for(store, sid: str, turn_id: int) -> str:
    """The exit snapshot of the cycle of this human message, or the latest before it."""
    row = store.conn.execute("SELECT snapshot_out, snapshot_in FROM cycles WHERE session_id=? AND in_turn_id<=? "
                              "ORDER BY num DESC LIMIT 1", (sid, int(turn_id))).fetchone()
    if row is None:
        return ""
    return row["snapshot_out"] or row["snapshot_in"] or ""


def _snapshot_files(cfg, sid: str, rev: str) -> set[str]:
    if not cfg or not rev or not sid:
        return set()
    from . import versions
    try:
        return versions.files(cfg, sid, rev)
    except Exception:
        return set()


def resolve_have(items, text: str, ws: Path, cfg=None, sid: str = "", snapshot: str = "") -> list[dict]:
    """Resolve the model's `have` list to found references. A piece that is not found is dropped."""
    out: list[dict] = []
    if not isinstance(items, list):
        return out
    snap_files = _snapshot_files(cfg, sid, snapshot)
    for item in items[:MAX_HAVE]:
        if not isinstance(item, dict):
            continue
        what = str(item.get("what") or "").strip()
        where = str(item.get("where") or "").strip()
        if not what or not where:
            continue
        fm = _FILE_PREFIX.match(where)
        if fm or ("\n" not in where and " " not in where and "/" in where and not _ELLIPSIS.search(where)):
            raw = _clean_spec(fm.group(1) if fm else where)
            full = _safe_file(ws, raw)
            rel = ""
            if full is not None:
                try:
                    rel = full.relative_to(ws.resolve()).as_posix()
                except ValueError:
                    rel = ""
            elif raw and Path(raw).as_posix() in snap_files:
                rel = Path(raw).as_posix()
            if rel:
                out.append({"what": what, "where": f"file: {rel}"})
            continue
        span = message_span(text, where, allow_lines=False)
        if span is None:
            continue
        if span[0] <= len(text) - len(text.lstrip()) and span[1] >= len(text.rstrip()):
            continue                                    # the whole message is the task, not material
        norm = _message_where(text, span[0], span[1])
        if norm:
            out.append({"what": what, "where": norm})
    return out


def material_text(store, sid: str, point: dict, where: str, cfg=None) -> str | None:
    """The exact material of a stored reference: from the stored message or from the cycle snapshot/file."""
    rel = file_path(where)
    if rel:
        snap = snapshot_for(store, sid, int(point.get("turn_id") or 0))
        if cfg is not None and snap:
            from . import versions
            try:
                data = versions.show(cfg, sid, snap, rel)
            except Exception:
                data = None
            if data is not None:
                return data.decode("utf-8", errors="replace")
        if cfg is not None:
            full = _safe_file(cfg.workspace(sid), rel)
            if full is not None:
                try:
                    text = full.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return None
                if len(text) > MAX_MATERIAL:
                    return text[:MAX_MATERIAL] + f"\n[hx] material cut at {MAX_MATERIAL} chars: the cycle snapshot does not hold this file"
                return text
        return None
    row = store.conn.execute("SELECT content FROM turns WHERE id=? AND session_id=?",
                              (int(point.get("turn_id") or 0), sid)).fetchone()
    if row is None:
        return None
    text = row["content"] or ""
    span = message_span(text, where, allow_lines=True)
    return text[span[0]:span[1]] if span else None


def material_size(store, sid: str, point: dict, where: str, cfg=None) -> int:
    text = material_text(store, sid, point, where, cfg)
    return len(text) if text is not None else 0


def parse(text: str) -> dict | None:
    """The model's answer as a point: {"want", "have"}; None when it is not valid JSON with a want."""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        data = json.loads(s)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    want = data.get("want") if isinstance(data.get("want"), str) else ""
    if not want.strip():
        return None
    have = data.get("have")
    if isinstance(have, str):
        have = [{"what": have.strip()[:80], "where": have.strip()}] if have.strip() else []
    elif not isinstance(have, list):
        have = []
    return {"want": want.strip(), "have": have[:MAX_HAVE]}


def _message_no(store, sid: str, turn_id: int) -> int:
    try:
        return int(store.conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=? AND id<=? "
                                       "AND role IN ('goal','goal_edit','user')", (sid, int(turn_id))).fetchone()[0])
    except Exception:
        return 0


def make(cfg, store, sid: str, prov, key: str, messages: list[dict], answer: str,
         transport=None, human_turn_id: int | None = None) -> dict | None:
    """Make and store one point for the human message after its final answer.
    Never raises and never adds a turn: a failed or invalid point leaves the message whole."""
    from .api_loop import chat, http_transport
    if human_turn_id is None:
        row = store.conn.execute("SELECT * FROM turns WHERE session_id=? AND role IN ('goal','goal_edit','user') "
                                  "ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
    else:
        row = store.conn.execute("SELECT * FROM turns WHERE session_id=? AND id=?", (sid, int(human_turn_id))).fetchone()
    if row is None or store.restore_point(sid, row["id"]) is not None:
        return None
    if not (answer or "").strip():
        return None
    n = _message_no(store, sid, row["id"])
    msg = list(messages)
    msg.append({"role": "assistant", "content": answer or ""})
    first = next((x.strip() for x in (row["content"] or "").splitlines() if x.strip()), "")
    if len(first) > 160:
        first = first[:159] + "…"
    lead = f"[hx] Make a restore point for message #{n} of the user (the message you have just answered"
    if first:
        lead += f", it starts with: {first!r}"
    msg.append({"role": "user", "content": lead + ").\n" + RESTORE_PROMPT})
    usage: dict = {}
    try:
        text, finish = chat(prov, key, msg, transport=transport if transport is not None else http_transport,
                            max_retries=0, usage_out=usage, doubt=())
    except Exception:
        return None
    if usage.get("prompt") or usage.get("completion"):
        p_tok = int(usage.get("prompt") or 0)
        c_tok = int(usage.get("completion") or 0)
        hit = min(int(usage.get("cached") or 0), p_tok)
        usd = ((p_tok - hit) * prov.price_prefill + hit * (prov.price_cached if prov.price_cached >= 0 else prov.price_prefill) + c_tok * prov.price_sample) / 1e6
        store.add_usage(sid, prov.model, p_tok, c_tok, usd, hit)
    if finish == "length" or usage.get("calls"):
        return None
    point = parse(text)
    if point is None:
        return None
    snap = snapshot_for(store, sid, row["id"])
    have = resolve_have(point["have"], row["content"] or "", cfg.workspace(sid), cfg=cfg, sid=sid, snapshot=snap)
    store.add_restore_point(sid, row["id"], n, point["want"], have, model=prov.model)
    return {"want": point["want"], "have": have}


def schedule(cfg, store, sid: str, prov, key: str, messages: list[dict], answer: str,
             transport=None, human_turn_id: int | None = None):
    """Make the restore point in a background thread, after the answer is shown.
    The user's next message, Stop and a new chat never wait for it."""
    if human_turn_id is None:
        row = store.conn.execute("SELECT id FROM turns WHERE session_id=? AND role IN ('goal','goal_edit','user') "
                                  "ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        human_turn_id = row["id"] if row is not None else None
    if human_turn_id is None or not (answer or "").strip() or store.restore_point(sid, int(human_turn_id)) is not None:
        return None
    from .store import Store
    msgs = list(messages)

    def work():
        s = None
        try:
            s = Store(cfg.db_path)
            make(cfg, s, sid, prov, key, msgs, answer, transport=transport, human_turn_id=int(human_turn_id))
        except Exception:
            pass
        finally:
            if s is not None:
                s.close()
            with _pending_lock:
                _pending.discard(t)

    t = threading.Thread(target=work, name=f"hx-restore-{sid}", daemon=True)
    with _pending_lock:
        _pending.add(t)
    t.start()
    return t


def wait(timeout: float | None = 30.0) -> bool:
    """Wait for background restore points (tests and orderly shutdown). True when none is left."""
    end = None if timeout is None else time.monotonic() + timeout
    while True:
        with _pending_lock:
            ts = list(_pending)
        if not ts:
            return True
        left = None if end is None else end - time.monotonic()
        if left is not None and left <= 0:
            return False
        for t in ts:
            t.join(0.05 if left is None else min(0.05, left))
