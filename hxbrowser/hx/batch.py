"""Batch mode for collecting a dataset: one session per goal, no human in the loop, every closed task
checked by the goal's own verifier before the trajectory can count as training data.

goals file: JSONL, one object per line: {"id": "...", "goal": "...", "check": "<python code>"}
The check runs in the same sandbox, cwd = the session workspace, and must print a line "OK".
Session status after a run: verified | check_failed | done (no check given) | active (stopped
without closing its task: talk, step limit, truncation loop). Re-running the batch skips finished sessions.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from . import api_loop, engine
from .config import Config, check_session_name
from .sandbox import run_step
from .store import Store

FINISHED = {"verified", "check_failed", "done", "stopped"}


def load_goals(path: Path) -> list[dict]:
    goals = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        g = json.loads(line)
        if not isinstance(g.get("id"), str) or not isinstance(g.get("goal"), str):
            raise ValueError(f"{path}:{n}: id and goal are required strings")
        goals.append(g)
    return goals


def verify(cfg: Config, sid: str, check: str) -> tuple[bool, str]:
    res = run_step(check, cfg.workspace(sid), cfg.home, cfg.step_python(sid), 9000,
                   timeout_s=120, allow_pip=False, deny_ctypes=cfg.deny_ctypes)
    ok = res.exit_code == 0 and any(l.strip() == "OK" for l in res.stdout.splitlines())
    return ok, res.observation(600)


def run_batch(cfg: Config, store: Store, goals_path: Path, prefix: str, *, provider: str | None = None,
              say: Callable[[str], None] = print, transport=api_loop.http_transport,
              pause_s: float = 2.0) -> list[dict]:
    report = []
    for g in load_goals(goals_path):
        sid = check_session_name(f"{prefix}_{g['id']}")
        needs = set(g.get("needs", []))
        missing = [n for n, ok in (("browser", cfg.allow_browser), ("vision", cfg.vision(provider))) if n in needs and not ok]
        if missing:
            say(f"[batch] {sid}: needs {', '.join(missing)}, skip (stage 2)")
            report.append({"id": g["id"], "session": sid, "status": "skipped_needs_" + "_".join(missing)})
            continue
        row = store.session(sid)
        if row is not None and row["status"] in FINISHED:
            say(f"[batch] {sid}: already {row['status']}, skip")
            report.append({"id": g["id"], "session": sid, "status": row["status"], "skipped": True})
            continue
        engine.open_session(cfg, store, sid, g["goal"])
        say(f"[batch] {sid}: start")
        try:
            api_loop.run(cfg, store, sid, provider=provider, ask_human=lambda p: "exit",
                         say=lambda s: None, transport=transport)
        except api_loop.BudgetExceeded as e:
            say(f"[batch] {sid}: {e}; batch stops")
            report.append({"id": g["id"], "session": sid, "status": "budget_exceeded", "error": str(e)})
            break
        except api_loop.SessionStopped as e:
            say(f"[batch] {sid}: stopped by harness ({e}), next goal")
        except api_loop.ProviderError as e:
            say(f"[batch] {sid}: provider error, batch stops: {e}")
            report.append({"id": g["id"], "session": sid, "status": "provider_error", "error": str(e)[:300]})
            break
        status = store.session(sid)["status"]
        detail = ""
        if status == "done" and g.get("check"):
            ok, detail = verify(cfg, sid, g["check"])
            status = "verified" if ok else "check_failed"
            store.set_status(sid, status)
        elif status != "done":
            status = "stopped"
            store.set_status(sid, status)
        entry = {"id": g["id"], "session": sid, "status": status, "steps": store.step_count(sid),
                 "usd": round(sum(r[0] for r in store.conn.execute("SELECT usd FROM usage WHERE session_id=?", (sid,))), 5)}
        if detail and status == "check_failed":
            entry["check_output"] = detail
        report.append(entry)
        say(f"[batch] {sid}: {status}, {entry['steps']} steps")
        time.sleep(pause_s)
    return report
