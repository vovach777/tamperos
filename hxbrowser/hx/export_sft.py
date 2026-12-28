"""Export logged trajectories as chat SFT samples (JSONL, {"messages": [...]}) for Tinker LoRA.

Each sample is the context the harness builds for an assistant turn (same builder, same 64K budget,
the workspace snapshot saved at that moment) plus the reply the model actually gave. Training on
these teaches the model the exact DB-rebuilt context it will see later, digests and all.
Filters (default): sessions with a closed task (or that passed their goal check), and only the turns of
closed tasks; replies that ran with exit 0 (the report step included). --verified keeps only sessions whose
goal check passed (batch/check). Every sample carries its task number in meta.
The reply's `source` is kept in meta: "api" = Inkling itself, "api:<model>" = another model run as the
policy through the API (e.g. a paid teacher), "teacher" = a model driving hx context/step by hand.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import context
from .config import Config
from .protocol import parse_reply
from .store import Store


def samples(cfg: Config, store: Store, sid: str, *, include_failed: bool = False, vision: bool | None = None,
            closed_only: bool = True):
    budget = cfg.context_tokens - cfg.reserve_output_tokens
    ws = cfg.workspace(sid)
    vision = cfg.vision() if vision is None else vision   # blind target: no images, blind prompt
    for t in store.turns(sid):
        if t["role"] != "assistant":
            continue
        ctx = store.context(t["id"])
        if ctx is None:
            continue
        task = store.task_at(sid, t["id"])
        p = parse_reply(t["content"])
        greeting = task is None and p.kind == "talk"      # asking for the goal is a behaviour to learn too
        if closed_only and not greeting and (task is None or task["status"] != "closed"):
            continue
        step = store.step_for_assistant(t["id"])
        if p.kind in ("error", "done"):      # 0.1.8: <DONE> is not an action any more
            continue
        if p.kind == "code":
            if step is None or step["exit_code"] is None:
                continue
            if step["exit_code"] != 0 and not include_failed:
                continue
        built = context.build(store, sid, ws, budget, upto=t["id"], snapshot=ctx["snapshot"], vision=vision,
                              max_code_lines=ctx["max_code_lines"], browser=bool(ctx["browser"]))
        yield {"messages": built.messages + [{"role": "assistant", "content": t["content"]}],
               "meta": {"session": sid, "task": task["num"] if task else None, "turn": t["id"], "kind": p.kind, "source": t["source"],
                        "exit_code": step["exit_code"] if step else None, "ctx_tokens": built.used_tokens}}


def export(cfg: Config, store: Store, out: Path, *, sessions: list[str] | None = None, prefix: str | None = None,
           only_done: bool = True, include_failed: bool = False, verified_only: bool = False,
           vision: bool | None = None) -> int:
    if sessions is None:
        where = ""
        if verified_only:
            where = " WHERE status='verified'"
        elif only_done:   # sessions live on after a closed task, so look at the tasks, not the session status
            where = (" WHERE status IN ('done','verified') OR id IN "
                     "(SELECT session_id FROM tasks WHERE status='closed')")
        q = "SELECT id FROM sessions" + where + " ORDER BY created_at"
        sessions = [r[0] for r in store.conn.execute(q)]
        if prefix:
            sessions = [s for s in sessions if s.startswith(prefix + "_")]
    n = 0
    with Path(out).open("w", encoding="utf-8") as f:
        for sid in sessions:
            for s in samples(cfg, store, sid, include_failed=include_failed, vision=vision, closed_only=only_done):
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
                n += 1
    return n
