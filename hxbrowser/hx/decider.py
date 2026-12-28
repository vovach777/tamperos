"""The optional decider for a new subject at a new message of the user.

When the cache is warm and the context is between the cold and the warm sizes, the decider is asked whether
the new message begins a new task on another subject. A yes cuts the history at that message; a no (or an
error, a timeout, or no key) leaves the sizes to decide. Its choice and the border are stored in `digest_cuts`,
keyed by the turn of the message, so every later request (and a later process) makes the same cut.
"""
from __future__ import annotations

import json
import math
import urllib.request
from datetime import datetime

from .config import Decider, NoKey, Provider

HUMAN = ("goal", "goal_edit", "user")
QUESTION = {
    "new": {
        "type": "noul",
        "instructions": "Does the new message begin a new task on another subject, so that the details of the previous work are no longer needed to do it?",
        "criteria": {
            "true": "A different task or subject; the previous one is finished or dropped",
            "false": "It continues, corrects, checks or asks about the previous work",
        },
    }
}


def _key(cfg, d: Decider) -> str:
    """The key of the chosen decider's key provider, never a hard-coded secret."""
    raw = (cfg.providers or {}).get(d.key_provider)
    if raw is None:
        return ""
    p = raw if isinstance(raw, Provider) else Provider(**raw)
    try:
        return cfg.api_key(p)
    except (NoKey, KeyError):
        return ""


def decider_cfg(cfg, name: str | None = None) -> Decider | None:
    """The named decider (default cfg.decider) with its defaults filled in."""
    name = cfg.decider if name is None else name
    if not name:
        return None
    raw = (cfg.deciders or {}).get(name)
    if raw is None:
        return None
    if isinstance(raw, Decider):
        return raw
    d = Decider()
    for k, v in dict(raw).items():
        if hasattr(d, k):
            setattr(d, k, v)
    return d


# A pair of consecutive calls of one session and model counts when the prompt did not shrink and no cut
# lies between them. The prefix survived if the provider took more than half of the previous prompt from
# its cache. Two lost pauses longer than every survived one give the time after which the cache is surely gone.
CACHE_SURVIVE_SHARE = 0.5
MIN_LOST_AFTER_SURVIVAL = 2
UNKNOWN_TTL = 0


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _cut_times(store) -> dict:
    """Times of the stored cuts by session; a cut means the next prompt is not the previous prefix."""
    try:
        rows = store.conn.execute("SELECT session_id, created_at FROM digest_cuts WHERE cut=1").fetchall()
    except Exception:
        return {}
    out = {}
    for row in rows:
        t = _when(row["created_at"])
        if t is not None:
            out.setdefault(row["session_id"], []).append(t)
    return out


def cache_evidence(store, model: str) -> tuple[bool, list[float], list[float]]:
    """(reported, survived pauses, lost pauses) over all sessions of this home for one model.
    Only consecutive calls of one session and model, with no cut between them and a prompt that did not
    shrink, are evidence. A provider that never reports cached tokens has no evidence at all."""
    rows = store.usage_rows(model) if hasattr(store, "usage_rows") else store.conn.execute(
        "SELECT session_id, model, prompt_tokens, cached_tokens, created_at FROM usage WHERE model=? "
        "ORDER BY session_id, id", (model,)).fetchall()
    if not rows:
        return False, [], []
    reported = any(int(r["cached_tokens"] or 0) > 0 for r in rows)
    cuts = _cut_times(store)
    survived, lost = [], []
    prev = None
    for row in rows:
        if prev is not None and prev["session_id"] == row["session_id"]:
            a, b = _when(prev["created_at"]), _when(row["created_at"])
            before, after = int(prev["prompt_tokens"] or 0), int(row["prompt_tokens"] or 0)
            if a is not None and b is not None and before > 0 and after >= before:
                pause = (b - a).total_seconds()
                between = any(a <= t <= b for t in cuts.get(row["session_id"], ()))
                if pause > 0 and not between:
                    cached = int(row["cached_tokens"] or 0)
                    if cached > before * CACHE_SURVIVE_SHARE:
                        survived.append(pause)
                    else:
                        lost.append(pause)
        prev = row
    return reported, survived, lost


def _learned_ttl(reported: bool, survived: list[float], lost: list[float]) -> int:
    if not reported or not survived:
        return UNKNOWN_TTL
    longest = max(survived)
    after = [x for x in lost if x > longest]
    if len(after) < MIN_LOST_AFTER_SURVIVAL:
        return UNKNOWN_TTL
    return max(1, int(math.ceil(min(after))))


def learned_cache_ttl(store, model: str) -> int:
    """The cache lifetime learned from `usage`, or 0 (unknown).
    The shortest lost pause longer than every survived one, once at least two such losses were seen.
    Losses at pauses shorter than a survived one teach nothing."""
    return _learned_ttl(*cache_evidence(store, model))


def sure_cold_seconds(cfg, prov, store=None) -> int:
    """Seconds after which the provider's cache is surely cold, learned from usage when possible.
    Until the evidence is enough it is the provider's configured cache_ttl_s (0 = unknown).
    A survival past the configured value shows the constant to be wrong, so it becomes unknown too."""
    configured = max(0, int(getattr(prov, "cache_ttl_s", 0) or 0))
    if store is not None:
        reported, survived, lost = cache_evidence(store, prov.model)
        learned = _learned_ttl(reported, survived, lost)
        if learned:
            return learned
        if configured and survived and max(survived) >= configured:
            return UNKNOWN_TTL
    return configured


def surely_cold(store, sid: str, prov) -> bool:
    """Is the provider's prompt cache surely gone for this session and model?
    True when this model has never been called here, and after a pause at least as long as the provider keeps it.
    A process restart or a new kernel is not a reason: the cache lives at the provider and only the text counts."""
    last = store.last_usage(sid, prov.model)
    if last is None:
        return True
    ttl = sure_cold_seconds(None, prov, store)
    if ttl <= 0:
        return False
    when = _when(last["created_at"])
    if when is None:
        return False
    return (datetime.now() - when).total_seconds() >= ttl


def last_human(turns):
    """(index, turn) of the latest human message, or (None, None)."""
    for i in reversed(range(len(turns))):
        if turns[i]["role"] in HUMAN:
            return i, turns[i]
    return None, None


def message_no(turns, index: int) -> int:
    return sum(1 for t in turns[:index + 1] if t["role"] in HUMAN)


def ask_payload(previous_request: str, last_answer: str, new_message: str) -> dict:
    return {"state": {"previous_request": previous_request or "", "last_answer": last_answer or "",
                       "new_message": new_message or ""},
            "questions": QUESTION}


def http_transport(url: str, headers: dict, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _spend(store, sid: str, d: Decider, usage) -> None:
    if not isinstance(usage, dict):
        return
    try:
        inp, outp = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        return
    usd = (inp * d.price_input + outp * d.price_output) / 1_000_000
    store.add_usage(sid, d.model, inp, outp, usd, 0)


def consider(cfg, store, sid: str, transport=None) -> int | None:
    """Ask the configured decider about the latest human message, store its choice, and return the turn id
    to cut at when it says yes. Never raises: an error, a timeout or no key leaves the sizes to decide."""
    if not getattr(cfg, "rlm_digest", False):
        return None
    d = decider_cfg(cfg)
    if d is None:
        return None
    turns = store.turns(sid)
    index, new = last_human(turns)
    if new is None:
        return None
    kept = store.digest_cut(sid, new["id"])
    if kept is not None:
        return new["id"] if kept["cut"] else None
    prev_index = next((i for i in range(index - 1, -1, -1) if turns[i]["role"] in HUMAN), None)
    if prev_index is None:                                   # nothing before the first message to be a subject of
        return None
    prev = turns[prev_index]
    ans = next((t["content"] for t in reversed(turns[:index]) if t["role"] == "assistant" and not t["calls"] and (t["content"] or "").strip()), "")
    no = message_no(turns, index)
    key = _key(cfg, d)
    if not key:
        store.add_digest_cut(sid, new["id"], cut=False, reason="decider", message_no=no, model=d.model, outcome="no_key")
        return None
    body = {"model": d.model, **ask_payload(prev["content"], ans, new["content"])}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "hx-harness"}
    send = transport or http_transport
    try:
        data = send(d.base_url, headers, body, float(d.timeout_s))
    except Exception:
        store.add_digest_cut(sid, new["id"], cut=False, reason="decider", message_no=no, model=d.model, outcome="error")
        return None
    if isinstance(data, dict):
        _spend(store, sid, d, data.get("usage"))
    try:
        prob = float(data["answers"]["new"]["noul"])
    except (KeyError, TypeError, ValueError):
        store.add_digest_cut(sid, new["id"], cut=False, reason="decider", message_no=no, model=d.model, outcome="error")
        return None
    yes = prob >= d.threshold
    store.add_digest_cut(sid, new["id"], cut=yes, reason="decider", message_no=no, probability=prob,
                          model=d.model, outcome="yes" if yes else "no")
    return new["id"] if yes else None
