"""Closed volumes of older history (rlm_digest).

A volume is a stretch of the talk, closed once and never changed afterwards. It is made from the originals: the
restore points (or the user's message word for word, when there is no point), the answers, the names of changed
files and the git diff. A closed volume stands in the same place in every later request, so the text before it
stays in the provider's cache and only the new volume is paid for in full.

Volumes are closed by:
  model      - the model itself, by one call from Python: `await volume(learned="...")`;
  decider    - when the decider sees a new subject at a new message;
  size       - before a size/cold cut, for the unfinished message only: its completed steps, the diff so far and
               the text the model prepared ahead when there was time.
"""
from __future__ import annotations

import json
import threading
import time
from . import digest, versions
from .context import est_tokens

MAX_DIFF = 200_000                 # characters of a full diff kept in the database
MAX_DIFF_SHOWN = 12_000            # characters of a diff shown inside a volume
PREPARE_AT = 3                      # prepare a learned text when the request reaches 3/4 of the limit
PREPARE_OF = 4
LEARNED_TIMEOUT = 20.0             # seconds; one try, a cut waits for an in-flight one at most this long
_pending: set[threading.Thread] = set()
_scheduled: set[tuple] = set()
_marks: dict[tuple, threading.Thread] = {}
_pending_lock = threading.Lock()

LEARNED_PROMPT = """[hx] The work on the user's message #{n} is not finished. Write what you learned so far for one who will continue this work without seeing this talk.
Do not call a tool and do not ask a question; answer with plain text only.
Included: what is done; what was learned (file and line, names of functions, contracts between them, what was tried and failed); what comes next.
Use only the originals in the conversation above, not an earlier summary. Be exact and short."""


def _cfg(store):
    from .config import load_config
    try:
        return load_config(store.path.parent)
    except Exception:
        from .config import Config
        return Config(home=store.path.parent)


def _next_num(store, sid: str) -> int:
    return max([int(v["num"]) for v in store.volumes(sid)] or [0]) + 1


def _last_group_turn(store, sid: str, g: dict, gs: list[dict]) -> int:
    after = [x for x in gs if x["user"]["turn_id"] > g["user"]["turn_id"]]
    if after:
        return int(after[0]["user"]["turn_id"]) - 1
    row = store.conn.execute("SELECT COALESCE(MAX(id),0) FROM turns WHERE session_id=?", (sid,)).fetchone()
    return int(row[0] or g["user"]["turn_id"])


def _group_diff(cfg, store, sid: str, g: dict, gs: list[dict]) -> tuple[list[str], str]:
    """(changed paths, unified diff) of the cycles belonging to this human message."""
    after = [x for x in gs if x["user"]["turn_id"] > g["user"]["turn_id"]]
    hi = after[0]["user"]["turn_id"] if after else None
    rows = [c for c in store.cycles(sid)
            if (c["in_turn_id"] or 0) >= g["user"]["turn_id"] and (hi is None or (c["in_turn_id"] or 0) < hi)]
    changed: set[str] = set()
    for c in rows:
        try:
            changed.update(json.loads(c["changed"] or "[]"))
        except (TypeError, ValueError):
            pass
    ins = [c["snapshot_in"] for c in rows if c["snapshot_in"]]
    outs = [c["snapshot_out"] for c in rows if c["snapshot_out"]]
    diff = versions.diff(cfg, sid, ins[0], outs[-1], limit=MAX_DIFF) if ins and outs else ""
    return sorted(changed), diff


def _shown_diff(diff: str, num: int, limit: int = MAX_DIFF_SHOWN) -> str:
    limit = max(100, int(limit or MAX_DIFF_SHOWN))
    if len(diff) <= limit:
        return diff
    return diff[:limit] + (f"\n[... diff cut to {limit} of {len(diff)} chars; "
                            f'await history("V{num}.diff") for all ...]')


def _messages_text(num: int, gs: list[dict], cand: list[dict], cfg, store, sid: str, learned: str = ""):
    """(text, full diff, changed paths, first message, last message) of a volume of whole messages."""
    a, b = cand[0]["number"], cand[-1]["number"]
    title = f"Volume V{num}: " + (f"#{a}-#{b}" if a != b else f"#{a}")
    lines = [title, "From the originals of the chat; open #N through history(\"#N\") for every word."]
    all_diff: list[str] = []
    all_changed: set[str] = set()
    authors = set()
    stretch = [x for x in gs if a <= x["number"] <= b]
    for g in stretch:
        for author in digest.work_authors(g):
            authors.add(author)
    multi = len(authors) > 1
    for g in stretch:
        if multi:
            who = []
            for author in digest.work_authors(g):
                label = author or "unknown model"
                if label not in who:
                    who.append(label)
            if who:
                lines.append(f"[hx] #{g['number']} was worked on by {', '.join(who)}.")
        p = g.get("point")
        if p and g.get("answer") is not None:
            lines.append(digest.point_text(g))
        else:
            lines.append(f"{g['user']['ref']}\n{g['user']['text']}")
        if g.get("answer") is not None:
            lines.append(f"{g['answer']['ref']}\n{g['answer']['text']}")
        else:
            who = []
            for author in digest.work_authors(g):
                label = author or "unknown model"
                if label not in who:
                    who.append(label)
            lines.append(f"#{g['number']} is unfinished: no final answer is recorded.")
            if who:
                lines.append(f"Worked by: {', '.join(who)}.")
            lines.append(digest.work_result(store, sid, g))
        changed, diff = _group_diff(cfg, store, sid, g, gs)
        all_changed.update(changed)
        if changed:
            lines.append(f"changed at #{g['number']}: " + ", ".join(changed))
        if diff:
            all_diff.append(f"#{g['number']}\n{diff}")
    if learned:
        lines.append(f"learned: {learned}")
    return "\n\n".join(lines), "\n".join(all_diff)[:MAX_DIFF], sorted(all_changed), a, b


def close_before(cfg, store, sid: str, cutoff_turn_id: int, *, closed_by: str = "size", reason: str = "",
                  model: str = "", learned: str = "", min_tokens: int = 0) -> int | None:
    """Close one volume of finished messages before `cutoff_turn_id` that no volume covers yet.
    Returns its V number, or None (nothing to close, or the text is smaller than min_tokens)."""
    gs = digest.groups(store, sid, cfg=cfg)
    vols = list(store.volumes(sid))
    covered: set[int] = set()
    for v in vols:
        if (v["kind"] or "messages") == "messages":
            covered.update(range(int(v["first_message"] or 0), int(v["last_message"] or 0) + 1))
    cand = [g for g in gs if g["number"] not in covered and g.get("answer") is not None
            and _last_group_turn(store, sid, g, gs) < cutoff_turn_id]
    if not cand:
        return None
    num = _next_num(store, sid)
    text, full_diff, changed, a, b = _messages_text(num, gs, cand, cfg, store, sid, learned)
    if min_tokens and est_tokens(text) < min_tokens and not learned:
        return None
    last_id = _last_group_turn(store, sid, cand[-1], gs)
    store.add_volume(sid, "messages", cand[0]["user"]["turn_id"], last_id, text,
                      first_message=a, last_message=b, diff=full_diff, learned=learned,
                      changed=changed, closed_by=closed_by, reason=reason, model=model)
    return num


def close_part(cfg, store, sid: str, *, cutoff_turn_id: int | None = None, upto_turn_id: int | None = None,
                learned: str = "", model: str = "", min_tokens: int = 0,
                closed_by: str = "model") -> int | None:
    """Close a part of the current unfinished message: its completed steps, the diff so far and the
    learned text, if there is one. The user's message itself stays whole above the volume.
    Only steps before cutoff_turn_id / up to upto_turn_id are taken, so a call is never cut from its result."""
    gs = digest.groups(store, sid, cfg=cfg)
    if not gs:
        return None
    g = gs[-1]
    human_id = int(g["user"]["turn_id"])
    vols = list(store.volumes(sid))
    covered_turns = [(int(v["first_turn_id"]), int(v["last_turn_id"])) for v in vols
                      if (v["kind"] or "") == "part" and int(v["last_turn_id"]) >= human_id]
    covered_turn_ids = {int(st["turn_id"]) for st in g["steps"]
                         if any(a <= int(st["turn_id"]) <= b for a, b in covered_turns)}
    steps = [st for st in g["steps"] if st["turn_id"] not in covered_turn_ids]
    # only steps whose result is already in the database (a call is never cut from its result)
    step_rows = store.steps(sid)
    by_assistant: dict[int, list] = {}
    for r in step_rows:
        by_assistant.setdefault(int(r["assistant_turn_id"]), []).append(r)
    seen: dict[int, int] = {}
    done_steps = []
    for st in steps:
        a = int(st["turn_id"])
        k = seen.get(a, 0)
        seen[a] = k + 1
        rows_a = by_assistant.get(a, [])
        row = rows_a[k] if k < len(rows_a) else None
        if row is None or row["observation_turn_id"] is None:
            continue
        obs = int(row["observation_turn_id"])
        if cutoff_turn_id is not None and a >= int(cutoff_turn_id):
            continue
        if upto_turn_id is not None and obs > int(upto_turn_id):
            continue
        done_steps.append((st, obs))
    if not done_steps:
        return None
    first_turn = min(int(st["turn_id"]) for st, _ in done_steps)
    last_turn = max(obs for _, obs in done_steps)
    rows = [c for c in store.cycles(sid) if (c["in_turn_id"] or 0) >= human_id]
    prev = [c for c in store.cycles(sid) if (c["in_turn_id"] or 0) < human_id]
    snap_in = rows[0]["snapshot_in"] if rows else ((prev[-1]["snapshot_out"] or prev[-1]["snapshot_in"]) if prev else "")
    rev = versions.commit(cfg, sid, f"volume part of message #{g['number']}")
    changed = [p for _, p in versions.changed(cfg, sid, snap_in or None, rev)] if rev else []
    diff = versions.diff(cfg, sid, snap_in, rev, limit=MAX_DIFF) if snap_in and rev else ""
    num = _next_num(store, sid)
    first_k, last_k = done_steps[0][0]["step"], done_steps[-1][0]["step"]
    title = f"Volume V{num}: part of #{g['number']}, steps #{g['number']}.{first_k}-#{g['number']}.{last_k}"
    lines = [title, f"The user's message #{g['number']} stands above, whole."]
    if learned:
        lines.append("learned:\n" + learned)
    else:
        lines.append("steps of this part (code and output stay in the database; history(\"#N.K\") opens one):")
        step_models = {st.get("model") or "" for st, _ in done_steps}
        owner = None
        for st, _ in done_steps:
            if len(step_models) > 1:
                who = st.get("model") or "unknown model"
                if who != owner:
                    lines.append(f"[hx] steps by {who}:")
                    owner = who
            lines.append(digest.step_line(st))
        lines.append("learned: nothing was written before the cut; the step lines above stay in its place.")
    if changed:
        lines.append("changed files: " + ", ".join(sorted(set(changed))))
    if diff:
        lines.append("diff so far:\n" + _shown_diff(diff, num,
                                                        int(getattr(cfg, "rlm_volume_diff_chars", MAX_DIFF_SHOWN) or MAX_DIFF_SHOWN)))
    text = "\n\n".join(lines)
    if min_tokens and est_tokens(text) < min_tokens and not learned:
        return None
    store.add_volume(sid, "part", first_turn, last_turn, text,
                      first_message=g["number"], last_message=g["number"], diff=diff,
                      learned=learned, changed=sorted(set(changed)), closed_by=closed_by,
                      reason="part of a message", model=model)
    if learned and hasattr(store, "delete_volume_preps"):
        store.delete_volume_preps(sid, human_id)          # one learned text is used for one cut
    return num


def prepare_at(limit: int) -> int:
    return max(1, int(limit) * PREPARE_AT // PREPARE_OF)


def latest_prep(store, sid: str, human_turn_id: int, after_turn_id: int = 0):
    fn = getattr(store, "latest_volume_prep", None)
    return fn(sid, int(human_turn_id), int(after_turn_id or 0)) if fn is not None else None


def clear_preps(store, sid: str, human_turn_id: int | None = None) -> None:
    fn = getattr(store, "delete_volume_preps", None)
    if fn is not None:
        fn(sid, human_turn_id)


def last_part_turn(store, sid: str, human_turn_id: int) -> int:
    row = store.conn.execute("SELECT COALESCE(MAX(last_turn_id),0) FROM volumes WHERE session_id=? "
                              "AND kind='part' AND last_turn_id>=?", (sid, int(human_turn_id))).fetchone()
    return int(row[0] or human_turn_id)


def _still_open(store, sid: str, human_turn_id: int, upto_turn_id: int) -> bool:
    """False once the message had its final answer or a newer message began."""
    rows = store.conn.execute("SELECT role, content, calls FROM turns WHERE session_id=? AND id>? ORDER BY id",
                               (sid, int(upto_turn_id))).fetchall()
    for r in rows:
        if r["role"] in ("goal", "goal_edit", "user"):
            return False
        if r["role"] == "assistant" and (r["calls"] or "").strip() in ("", "[]", "null"):
            return False
    return True


def make_learned(cfg, store, sid: str, prov, key: str, messages: list[dict], human_turn_id: int,
                  upto_turn_id: int, human_number: int = 0, transport=None,
                  timeout: float | None = None) -> str:
    """Make and store one learned text in a volume_prep row (never raises). The prefix is the same as the
    next request of the model, so the provider's cache is warm. The learned request itself is not a turn."""
    from .api_loop import chat, http_transport
    if not (messages and human_turn_id and upto_turn_id):
        return ""
    n = int(human_number or 0)
    if not n:
        row = store.conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=? AND id<=? "
                                  "AND role IN ('goal','goal_edit','user')", (sid, int(human_turn_id))).fetchone()
        n = int(row[0] or 1)
    msg = list(messages)
    msg.append({"role": "user", "content": LEARNED_PROMPT.format(n=n)})
    usage: dict = {}
    try:
        text, finish = chat(prov, key, msg,
                             transport=transport if transport is not None else http_transport,
                             max_retries=0, usage_out=usage, doubt=(), timeout=timeout or LEARNED_TIMEOUT)
    except Exception:
        return ""
    if usage.get("prompt") or usage.get("completion"):
        p_tok = int(usage.get("prompt") or 0)
        c_tok = int(usage.get("completion") or 0)
        hit = min(int(usage.get("cached") or 0), p_tok)
        usd = ((p_tok - hit) * prov.price_prefill + hit * (prov.price_cached if prov.price_cached >= 0 else prov.price_prefill) + c_tok * prov.price_sample) / 1e6
        store.add_usage(sid, prov.model, p_tok, c_tok, usd, hit)
    if finish == "length" or usage.get("calls") or not (text or "").strip():
        return ""
    if not _still_open(store, sid, int(human_turn_id), int(upto_turn_id)):
        return ""
    store.add_volume_prep(sid, int(human_turn_id), int(upto_turn_id), text.strip(), model=prov.model)
    return text.strip()


def schedule_learned(cfg, store, sid: str, prov, key: str, messages: list[dict], human_turn_id: int,
                       upto_turn_id: int, human_number: int = 0, transport=None, timeout: float | None = None,
                       after_turn_id: int = 0):
    """Prepare the learned text in the background, after the step is shown.
    A cut waits for an in-flight request (bounded by wait_for_prep); if it still is not ready,
    the volume keeps the step lines instead."""
    if not (messages and human_turn_id and upto_turn_id):
        return None
    mark = (str(sid), int(human_turn_id), int(after_turn_id))
    with _pending_lock:
        if mark in _scheduled:
            return None
        if latest_prep(store, sid, int(human_turn_id), int(after_turn_id)) is not None:
            return None
        _scheduled.add(mark)
    msgs = [dict(m) for m in messages]

    def work():
        s = None
        try:
            from .store import Store
            s = Store(cfg.db_path)
            make_learned(cfg, s, sid, prov, key, msgs, int(human_turn_id), int(upto_turn_id),
                          human_number=human_number, transport=transport, timeout=timeout)
        except Exception:
            pass
        finally:
            if s is not None:
                s.close()
            with _pending_lock:
                _pending.discard(t)
                if _marks.get(mark) is t:
                    _marks.pop(mark, None)

    t = threading.Thread(target=work, name=f"hx-learned-{sid}", daemon=True)
    with _pending_lock:
        _pending.add(t)
        _marks[mark] = t
    t.start()
    return t


def wait_for_prep(sid: str, human_turn_id: int, after_turn_id: int = 0,
                   timeout: float | None = None) -> bool:
    """Wait, at most `timeout` seconds, for the learned text requested for this part of the message.
    True when the request has finished (the text may or may not have been stored)."""
    mark = (str(sid), int(human_turn_id), int(after_turn_id or 0))
    with _pending_lock:
        t = _marks.get(mark)
    if t is None:
        return False
    t.join(None if timeout is None else max(0.0, float(timeout)))
    return not t.is_alive()


def wait(timeout: float | None = 30.0) -> bool:
    """Wait for background learned texts (tests and orderly shutdown). True when none is left."""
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


def close_from_model(cfg, store, sid: str, learned: str = "") -> dict:
    """The model's `await volume(learned=...)`: close finished messages not yet in a volume, or else a part of
    the current unfinished message."""
    gs = digest.groups(store, sid, cfg=cfg)
    if not gs:
        return {"error": "no messages to close"}
    latest = gs[-1]
    made = close_before(cfg, store, sid, int(latest["user"]["turn_id"]), closed_by="model",
                         reason="model asked", learned=learned, min_tokens=0)
    if made is None and latest.get("answer") is not None:
        made = close_before(cfg, store, sid, 10**18, closed_by="model",
                             reason="model asked", learned=learned, min_tokens=0)
    if made is None:
        made = close_part(cfg, store, sid, learned=learned)
    if made is None:
        return {"error": "nothing finished to close yet (a call and its result are needed)"}
    return {"text": f"Volume V{made} is closed and will stand in place in every later request. "
                     f'Open it with history("V{made}"), its diff with history("V{made}.diff").'}


def maybe_close_for_cut(cfg, store, sid: str, cutoff_turn_id: int, *, reason: str, cold: bool,
                         model: str = "", limit: int = 0, closed_by: str = "size",
                         upto_turn_id: int | None = None, learned: str = "") -> int | None:
    """Before a size/cold/decider cut: close a part of the current unfinished message only.
    Finished messages keep their restore points and last answers, as the digest always shows them."""
    gs = digest.groups(store, sid, cfg=cfg)
    if not gs or gs[-1].get("answer") is not None:
        return None
    return close_part(cfg, store, sid, cutoff_turn_id=cutoff_turn_id, upto_turn_id=upto_turn_id,
                       learned=learned, model=model, min_tokens=0, closed_by=closed_by)
