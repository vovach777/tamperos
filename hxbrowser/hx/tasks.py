"""Numbered tasks, the task graph and the done-report.

"Done" is a fact in the harness DB, never the model's word:
  * every goal is a task (task-0001, task-0002, ...) with an ASCII slug;
  * the model declares the task as nodes with read-only checks (stdlib hxplan writes .hx/plan.jsonl);
  * after every step the harness ingests the plan and runs every check itself, in the sandbox,
    read-only, and writes pass/fail into its DB; the model has no way to set a status;
  * when every non-cancelled node passes, the task goes to `reporting`: the next step must write
    reports/task-NNNN-<slug>-done-report.md with code; the harness copies it out of the workspace
    (HX_HOME/reports/<session>/) and into the DB, and only then the task is `closed`;
  * a closed task is never reopened: later work is a new task.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .config import Config
from .protocol import clip_output
from .sandbox import run_step
from .store import Store, sha

KEY_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,31}$")
MAX_CHECK_CHARS = 3000
MAX_CHECK_LINES = 60
MAX_PLAN_BYTES = 256 * 1024
NODE_OUTPUT_CHARS = 400


def report_name(task) -> str:
    return f"task-{task['num']:04d}-{task['slug']}-done-report.md"


def report_rel(task) -> str:
    return f"reports/{report_name(task)}"


# ---------------------------------------------------------------- plan ingest
def ingest(cfg: Config, store: Store, task, ws: Path) -> list[str]:
    """Take the model's plan requests from .hx/plan.jsonl into the DB. Returns notes for the observation."""
    plan = ws / ".hx" / "plan.jsonl"
    if not plan.is_file() or plan.is_symlink():
        return []
    raw = plan.read_bytes()[:MAX_PLAN_BYTES]
    plan.unlink()
    notes: list[str] = []
    known = {n["key"] for n in store.nodes(task["id"])}
    for ln, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            op = rec["op"]
            key = str(rec["key"])
        except (ValueError, KeyError, TypeError):
            notes.append(f"plan line {ln}: not a plan record, ignored")
            continue
        if not KEY_RE.match(key):
            notes.append(f"node {key[:40]!r}: bad key (use [a-z0-9_-], up to 32 chars)")
            continue
        if op == "cancel":
            reason = str(rec.get("reason", "")).strip()
            if len(reason) < 3:
                notes.append(f"node {key}: cancel needs a reason")
            elif key not in known:
                notes.append(f"node {key}: no such node, nothing to cancel")
            else:
                store.cancel_node(task["id"], key, reason[:300])
                notes.append(f"node {key}: cancelled ({reason[:80]})")
            continue
        if op != "node":
            notes.append(f"plan line {ln}: unknown op {op!r}")
            continue
        title = str(rec.get("title", "")).strip()[:160]
        check = str(rec.get("check", ""))
        deps = [str(d) for d in rec.get("deps", []) if isinstance(d, (str, int))]
        if not title:
            notes.append(f"node {key}: needs a title")
            continue
        if not check.strip() or len(check) > MAX_CHECK_CHARS or len(check.splitlines()) > MAX_CHECK_LINES:
            notes.append(f"node {key}: check must be 1..{MAX_CHECK_LINES} lines / {MAX_CHECK_CHARS} chars")
            continue
        try:
            compile(check, f"check_{key}", "exec")
        except SyntaxError as e:
            notes.append(f"node {key}: check does not parse: {e.msg} (line {e.lineno})")
            continue
        missing = [d for d in deps if d not in known or d == key]
        if missing:
            notes.append(f"node {key}: unknown deps {missing} (declare them first)")
            continue
        if key not in known and len(known) >= cfg.max_nodes:
            notes.append(f"node {key}: a task has at most {cfg.max_nodes} nodes")
            continue
        store.upsert_node(task["id"], key, title, check, deps)
        known.add(key)
        notes.append(f"node {key}: declared")
    return notes


# ---------------------------------------------------------------- checks
def _order(nodes) -> list:
    """Dependencies first (deps can only name nodes declared earlier, so declaration order is enough)."""
    return list(nodes)


def run_checks(cfg: Config, store: Store, sid: str, task, step_id: int | None) -> None:
    ws = cfg.workspace(sid)
    status: dict[str, str] = {}
    # pages are opened anew for every round of checks, once per page: a report left by a step is not evidence
    shutil.rmtree(ws / ".tmp" / "hxpage", ignore_errors=True)
    for n in _order(store.nodes(task["id"])):
        if n["status"] == "cancelled":
            status[n["key"]] = "cancelled"
            continue
        deps = json.loads(n["deps"] or "[]")
        waiting = [d for d in deps if status.get(d) not in ("pass", "cancelled")]
        if waiting:
            store.set_node_result(n["id"], "blocked", "waiting for: " + ", ".join(waiting), step_id)
            status[n["key"]] = "blocked"
            continue
        page = cfg.allow_browser and "hxpage" in n["check_code"]
        limit = cfg.browser_check_timeout_s if page else cfg.check_timeout_s
        res = run_step(n["check_code"], ws, cfg.home, cfg.step_python(sid), 0,
                       timeout_s=limit, allow_pip=False, deny_ctypes=cfg.deny_ctypes,
                       allow_browser=page, browser=cfg.browser, script_name=f"check_{n['key']}.py", read_only=True)
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        ok = res.exit_code == 0 and not res.timed_out and bool(lines) and lines[-1] == "OK"
        if ok:
            out = clip_output(res.stdout.strip(), NODE_OUTPUT_CHARS)
        elif res.exit_code == 0 and lines and lines[-1] != "OK" and lines[-1].split()[0] == "OK":
            # seen live (REQ-008, net_fetch): print("OK", x) looks like success but is not the contract
            out = (f"the check printed {lines[-1][:80]!r}: a pass is a last line that is exactly OK, "
                   "nothing else on it; print details on earlier lines")
        else:   # the useful part of a failure is its end: last stdout lines + the exception line(s)
            err = [ln for ln in res.stderr.strip().splitlines() if ln.strip()][-3:]
            out = "\n".join(([lines[-1][-200:]] if lines else []) + err)
            if not out and res.exit_code == 0:
                out = "the check ran without an error but printed nothing: its last line must be OK"
        if res.timed_out:
            out = f"timed out after {limit}s"
        store.set_node_result(n["id"], "pass" if ok else "fail", out[-NODE_OUTPUT_CHARS:], step_id)
        status[n["key"]] = "pass" if ok else "fail"


def complete(nodes) -> bool:
    live = [n for n in nodes if n["status"] != "cancelled"]
    return bool(live) and all(n["status"] == "pass" for n in live)


# ---------------------------------------------------------------- views
def graph_view(store: Store, sid: str, task, *, with_closed: bool = True) -> str:
    """The graph the model sees in its context (and that SFT keeps with each reply)."""
    if task is None:
        return ""
    lines = [f"[TASK task-{task['num']:04d} «{task['title'][:100]}» — {task['status']}]"]
    nodes = store.nodes(task["id"])
    if not nodes:
        lines.append("no nodes yet: declare them with hxplan.node(key, title, check=...); "
                     "the harness closes the task only when every node's check passes.")
    for n in nodes:
        deps = json.loads(n["deps"] or "[]")
        dep = f" (after {', '.join(deps)})" if deps else ""
        extra = f" — cancelled: {n['reason']}" if n["status"] == "cancelled" else ""
        lines.append(f"- {n['key']}: {n['status']}{dep} — {n['title']}{extra}")
        if n["status"] in ("fail", "blocked") and n["last_output"]:
            lines.append("    " + n["last_output"][-240:].replace("\n", "\n    "))
    if task["replan"]:
        lines.append("THE GOAL WAS CHANGED by the user. Go over the graph: declare nodes for what is new, redeclare those whose check "
                     "no longer fits, cancel what is not needed. The task cannot close before that.")
    if task["status"] == "reporting":
        lines.append(f"ALL CHECKS PASS. Next step: write {report_rel(task)} with code (report step).")
    if with_closed:
        closed = [t for t in store.tasks(sid) if t["status"] == "closed" and t["id"] != task["id"]]
        if closed:
            lines.append("[CLOSED TASKS]")
            for t in closed[-12:]:
                lines.append(f"- task-{t['num']:04d} «{t['title'][:80]}» → {report_rel(t)}")
    return "\n".join(lines)


def write_state(store: Store, ws: Path, task) -> None:
    """Graph as the harness saw it, for hxplan.show() inside a step (read-only copy for the model)."""
    st = {"num": task["num"], "status": task["status"], "title": task["title"], "report": report_rel(task),
          "nodes": [{"key": n["key"], "title": n["title"], "status": n["status"],
                     "deps": json.loads(n["deps"] or "[]"), "last_output": n["last_output"]}
                    for n in store.nodes(task["id"])]}
    d = ws / ".hx"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plan_state.json").write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- report
def _file_sha(p: Path) -> str | None:
    if not p.is_file() or p.is_symlink():
        return None
    return sha(p.read_bytes().decode("utf-8", errors="replace"))


def collect_report(cfg: Config, store: Store, sid: str, task) -> tuple[bool, str]:
    ws = cfg.workspace(sid)
    p = ws / report_rel(task)
    if not p.is_file() or p.is_symlink():
        return False, f"report not found: write {report_rel(task)} with code (a markdown report: goal, what was done, files, how it was checked)."
    data = p.read_bytes()
    if not data.strip():
        return False, f"{report_rel(task)} is empty."
    if len(data) > cfg.report_max_bytes:
        return False, f"{report_rel(task)} is {len(data)} bytes; keep the report under {cfg.report_max_bytes}."
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False, f"{report_rel(task)} is not UTF-8 text."
    if task["report_base_sha"] and sha(text) == task["report_base_sha"]:
        return False, f"{report_rel(task)} was written before the checks passed; write it in the report step."
    out_dir = cfg.home / "reports" / sid
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / report_name(task)
    dst.write_bytes(data)
    store.save_report(task["id"], str(dst), text)
    return True, f"report saved: {report_rel(task)} (copy kept by the harness)"


# ---------------------------------------------------------------- one step's bookkeeping
def _stamp(p: Path):
    """Changes whenever the file is written, even with the same text."""
    if not p.is_file() or p.is_symlink():
        return None
    st = p.stat()
    return st.st_mtime_ns, st.st_size, st.st_ino


def before_step(cfg: Config, store: Store, sid: str):
    """Let the very first step know its report path; remember the report file as it is before the step."""
    task = store.task_at(sid)
    if task is None or task["status"] == "closed":
        return None
    ws = cfg.workspace(sid)
    write_state(store, ws, task)
    try:
        (ws / "reports").mkdir(exist_ok=True)
    except OSError:
        pass
    return _stamp(ws / report_rel(task))


def after_step(cfg: Config, store: Store, sid: str, step_id: int | None, report_before=None, clean: bool = False) -> tuple[str, bool]:
    """Run after every executed step. Returns (text appended to the observation, task_closed).
    One pass (0.1.19): a step that ended without an error (clean), made all checks pass and wrote the report itself closes the task."""
    task = store.task_at(sid)
    if task is None or task["status"] == "closed":
        return "", False
    ws = cfg.workspace(sid)
    was = task["status"]
    notes = ingest(cfg, store, task, ws)
    if store.nodes(task["id"]):
        run_checks(cfg, store, sid, task, step_id)
    nodes = store.nodes(task["id"])
    if task["replan"] and any(n.endswith(": declared") or ": cancelled (" in n for n in notes):
        store.clear_replan(task["id"])
        task = store.task(task["id"])
    done = complete(nodes) and not task["replan"]
    closed = False
    tail: list[str] = []
    if was == "open" and done:
        store.set_task_status(task["id"], "reporting")
        store.set_report_base(task["id"], _file_sha(ws / report_rel(task)))
        stamp = _stamp(ws / report_rel(task))
        if clean and stamp is not None and stamp != report_before:
            store.set_report_base(task["id"], None)          # written by this very step, not left from an earlier one
            was = "reporting"
    if was == "open" and done:
        try:                       # 60 of 230 sessions of REQ-009 lost a step on the missing folder
            (ws / "reports").mkdir(exist_ok=True)
        except OSError:            # e.g. the model has a file of that name: the report step will say so
            pass
        tail.append(f"All checks of task-{task['num']:04d} pass. The task is done; now the report step: "
                    f"in your next reply write {report_rel(task)} with code (markdown: goal, what was done, "
                    "files, how it was checked). Nothing else in that step.")
    elif was == "reporting" and not done:
        store.set_task_status(task["id"], "open")
        tail.append("a check fails again: the task is back to open, fix it before the report.")
    elif was == "reporting" and done:
        ok, msg = collect_report(cfg, store, sid, store.task(task["id"]))
        tail.append(msg)
        if ok:
            store.set_task_status(task["id"], "closed")
            store.set_status(sid, "done")
            closed = True
            tail.append(f"task-{task['num']:04d} is closed. Wait for the user's next goal.")
    task = store.task(task["id"])
    write_state(store, ws, task)
    parts = []
    if notes:
        parts.append("[hxplan] " + "; ".join(notes))
    parts.append(graph_view(store, sid, task, with_closed=False))
    parts.extend(tail)
    return "\n[HARNESS]\n" + "\n".join(parts), closed
