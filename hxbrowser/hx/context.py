"""Builds the model's context from the session store under a fixed token budget (64K by default).

Layout of every request:
  system  = contract + [WORKSPACE SNAPSHOT] + [HISTORY DIGEST of evicted steps]
  user    = current goal (always pinned)
  user    = [HISTORY]: older steps as harness records (status, size, exit code, clipped output)
  ...     = the newest KEEP_FULL_ASSISTANT replies verbatim, with their outputs
An assistant message is always a reply the model really gave, in full: a model copies the form of its own
messages, so nothing the harness wrote may appear in that role (0.1.11, REQ-009).
The same function rebuilds the context of any past assistant turn (upto=turn id), which is what
export_sft uses, so training samples look exactly like what the model sees at inference time.
"""
from __future__ import annotations

import ast
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .prompt import NO_GOAL, system_prompt
from .protocol import clip_output, parse_reply
from .store import Store

HIDDEN = {".venv", ".hx", ".tmp", ".appdata", ".pip-cache", "__pycache__"}
SNAPSHOT_TOKENS = 3000
DIGEST_TOKENS = 1500
KEEP_FULL_ASSISTANT = 2      # newest assistant turns keep their code
KEEP_FULL_OBSERVATION = 2    # newest observations keep full (already clipped) output
OLD_OBS_CHARS = 600


IMAGE_TOKENS = 1500


def est_tokens(content) -> int:
    """Conservative estimate: ~3 UTF-8 bytes per token (Cyrillic and code are denser than English);
    an attached image counts IMAGE_TOKENS."""
    if isinstance(content, list):
        return sum(est_tokens(p["text"]) if p.get("type") == "text" else IMAGE_TOKENS for p in content)
    return len(content.encode("utf-8")) // 3 + 4


def _image_part(home: Path, name: str) -> dict | None:
    import base64
    p = home / "images" / name
    if not p.is_file():
        return None
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}.get(p.suffix, "image/png")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"}}


def _merge(a, b):
    if isinstance(a, str) and isinstance(b, str):
        return a + "\n\n" + b
    pa = a if isinstance(a, list) else [{"type": "text", "text": a}]
    pb = b if isinstance(b, list) else [{"type": "text", "text": b}]
    return pa + [{"type": "text", "text": "\n\n"}] + pb


def _clip_tokens(text: str, tokens: int) -> str:
    if est_tokens(text) <= tokens:
        return text
    lines, out, used = text.splitlines(), [], 0
    for line in lines:
        t = est_tokens(line)
        if used + t > tokens:
            out.append("... [snapshot clipped]")
            break
        out.append(line)
        used += t
    return "\n".join(out)


def _module_summary(py: Path, max_items: int = 10, public: bool = False) -> list[str]:
    tree = ast.parse(py.read_text(encoding="utf-8-sig", errors="replace"))
    items = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            args = ""
            if not isinstance(node, ast.ClassDef):
                args = "(" + ", ".join(a.arg for a in node.args.args) + ")"
            if public and node.name.startswith("_"):
                continue
            items.append(f"  {node.name}{args}" + (f" — {doc[0][:90]}" if doc else ""))
        if len(items) >= max_items:
            break
    return items


def _agent_memory(db: Path) -> list[str]:
    """Read the model's own DB read-only; it is model-written data, shown as such."""
    out = []
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro&immutable=1", uri=True, timeout=1)
    except sqlite3.Error:
        return out
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "state" in tables:
            rows = conn.execute("SELECT key, value FROM state LIMIT 12").fetchall()
            if rows:
                out.append("state: " + "; ".join(f"{str(k)[:40]}={str(v)[:80]}" for k, v in rows))
        if "tasks" in tables:
            rows = conn.execute("SELECT id, status, title FROM tasks WHERE status != 'done' LIMIT 12").fetchall()
            if rows:
                out.append("open tasks: " + "; ".join(f"#{a} [{b}] {str(c)[:60]}" for a, b, c in rows))
        if "primitives" in tables:
            rows = conn.execute("SELECT name, description FROM primitives LIMIT 15").fetchall()
            if rows:
                out.append("primitives: " + "; ".join(f"{a} ({str(b or '')[:45]})" for a, b in rows))
    except sqlite3.Error as e:
        out.append(f"agent_memory.db unreadable: {e}")
    finally:
        conn.close()
    return out


def library_summary(home: Path, max_tokens: int = 1200) -> str:
    """Shared read-only library (hxtools + human-promoted helpers), as `import name` lines."""
    from .sandbox import library_dirs
    out = []
    for d in library_dirs(home):
        for py in sorted(d.glob("*.py")):
            if py.name.startswith("_"):
                continue
            try:
                items = _module_summary(py, max_items=20, public=True)
            except (SyntaxError, ValueError, OSError):
                continue
            out.append(f"{py.stem}:" + ("\n" + "\n".join(items) if items else ""))
    return _clip_tokens("\n".join(out), max_tokens) if out else ""


def workspace_snapshot(ws: Path) -> str:
    parts = []
    lib = library_summary(ws.parent.parent)
    if lib:
        parts.append("shared library (read-only, importable):\n" + lib)
    if ws.exists():
        files = sorted(p.name + ("/" if p.is_dir() else "") for p in ws.iterdir() if p.name not in HIDDEN)
        parts.append("files: " + (", ".join(files[:40]) if files else "(empty)"))
        mods = []
        for py in sorted(ws.glob("*.py"))[:8]:
            try:
                items = _module_summary(py)
            except (SyntaxError, ValueError, OSError):
                items = ["  (does not parse)"]
            if items:
                mods.append(f"{py.name}:\n" + "\n".join(items))
        if mods:
            parts.append("your modules:\n" + "\n".join(mods))
        db = ws / "agent_memory.db"
        if db.exists():
            parts.extend(_agent_memory(db))
        elif not files:
            parts.append("agent_memory.db not created yet")
    return _clip_tokens("\n".join(parts), SNAPSHOT_TOKENS)


def full_snapshot(store: Store, sid: str, ws: Path, task=None) -> str:
    """Workspace snapshot + the task graph: saved with every assistant turn, so SFT sees the graph too."""
    from .tasks import graph_view
    if task is None:
        task = store.task_at(sid)
    g = graph_view(store, sid, task) if task is not None else ""
    return workspace_snapshot(ws) + ("\n" + g if g else "")


HISTORY_HEAD = "[HISTORY — harness records of your older steps, oldest first]"


def _record(num: int | None, content: str, parsed, step) -> str:
    """One older assistant turn as a harness record: no code fence, nothing that looks like a reply."""
    status = " ".join((parsed.status_line or "").split())[:200] or "(no status sentence)"
    if parsed.kind == "error":
        return f"- refused reply: {status[:120]}"
    if step is None:
        return "- your message: " + clip_output(content.strip(), OLD_OBS_CHARS)
    n = len(step["code"].splitlines())
    return f"- step {num}: {status} (code: {n} lines, exit {step['exit_code']})"


@dataclass
class Built:
    messages: list[dict]
    used_tokens: int
    snapshot: str
    evicted_steps: int


def build(store: Store, sid: str, ws: Path, budget_tokens: int, *, upto: int | None = None,
          snapshot: str | None = None, vision: bool = False, max_code_lines: int = 200, browser: bool = False) -> Built:
    """upto: build the context that preceded assistant turn `upto` (exclusive)."""
    turns = store.turns(sid, None if upto is None else upto - 1)
    # 0.1.8: the trajectory of a goal lives under its task number; earlier tasks are one line each
    # in the graph section (with their report), not their history
    task = store.task_at(sid, None if upto is None else upto - 1)
    if task is not None:
        turns = [t for t in turns if t["id"] >= task["goal_turn_id"]]
    snap = snapshot if snapshot is not None else full_snapshot(store, sid, ws, task)
    goals = [t for t in turns if t["role"] == "goal"]
    edits = [t for t in turns if t["role"] == "goal_edit"]
    goal = (edits or goals)[-1]["content"] if goals else ""
    body = [t for t in turns if t is not (goals[-1] if goals else None)]

    steps = {s["assistant_turn_id"]: s for s in store.steps(sid)}
    first = body[0]["id"] if body else 0      # steps are numbered within the task, not across the whole DB
    nums = {a: i for i, a in enumerate(sorted(a for a in steps if a >= first), 1)}
    sys_base = system_prompt(vision, max_code_lines, browser) + "\n[WORKSPACE SNAPSHOT]\n" + snap
    head = f"ЦЕЛЬ (task-{task['num']:04d}):" if task is not None else "ЦЕЛЬ СЕССИИ:"
    goal_msg = {"role": "user", "content": f"{head}\n{goal}" if goals else NO_GOAL}
    fixed = est_tokens(sys_base) + est_tokens(goal_msg["content"]) + DIGEST_TOKENS + est_tokens(HISTORY_HEAD)
    room = budget_tokens - fixed

    # walk newest -> oldest, keep what fits
    kept: list[dict] = []
    n_asst = n_obs = 0
    home = ws.parent.parent
    image_used = False   # only the newest preview is shown, like v8: one image per request
    cut_at = -1
    oldest_record = None   # index in `kept` of the oldest record, which gets the [HISTORY] heading
    for i in range(len(body) - 1, -1, -1):
        t = body[i]
        role, content = t["role"], t["content"]
        record = False
        if role == "assistant":
            step_ok = steps.get(t["id"]) is not None
            # an executed step was fine under the limit of its day; only an unexecuted reply is judged by the limit
            parsed = parse_reply(content, 10 ** 9 if step_ok else max_code_lines)
            # sessions logged before 0.1.11 hold empty "steps" (a copied placeholder): never show them as replies
            empty = parsed.kind == "error" and step_ok
            # a refused sheet is not shown back either: it invites the model to continue it
            empty = empty or parsed.bulky
            if not empty:
                n_asst += 1
            if empty or n_asst > KEEP_FULL_ASSISTANT:
                msg = {"role": "user", "content": _record(nums.get(t["id"]), content, parsed, steps.get(t["id"]))}
                record = True
            else:
                msg = {"role": "assistant", "content": content}
        elif role == "observation":
            n_obs += 1
            if n_obs > KEEP_FULL_OBSERVATION:
                content = clip_output(content, OLD_OBS_CHARS)
            msg = {"role": "user", "content": content}
            img = t["image"] if "image" in t.keys() else None
            if vision and img and not image_used and n_obs == 1:
                part = _image_part(home, img)
                if part is not None:
                    msg = {"role": "user", "content": [{"type": "text", "text": content}, part]}
            if img:
                image_used = True
        elif role == "notice":
            msg = {"role": "user", "content": f"[HARNESS NOTICE] {content}"}
        elif role == "goal_edit":
            msg = {"role": "user", "content": "[HARNESS] The user changed the goal here. The goal at the top is its current text."}
        elif role == "goal":
            msg = {"role": "user", "content": f"[ранее цель была]: {content[:300]}"}
        else:
            msg = {"role": "user", "content": content}
        cost = est_tokens(msg["content"])
        if cost > room:
            cut_at = i
            break
        room -= cost
        kept.append(msg)
        if record:
            oldest_record = len(kept) - 1
    if oldest_record is not None:
        m = kept[oldest_record]
        kept[oldest_record] = {"role": "user", "content": f"{HISTORY_HEAD}\n{m['content']}"}
    kept.reverse()

    # digest of what fell out
    digest_lines = []
    if cut_at >= 0:
        for t in body[: cut_at + 1]:
            s = steps.get(t["id"]) if t["role"] == "assistant" else None
            if s is not None:
                digest_lines.append(f"step {nums.get(t['id'])} exit={s['exit_code']}: {s['status_line'][:120]}")
            elif t["role"] in ("user", "goal", "goal_edit"):
                digest_lines.append(f"user: {t['content'].splitlines()[0][:120] if t['content'] else ''}")
    digest = ""
    if digest_lines:
        lines, used = [], 0
        for line in reversed(digest_lines):
            c = est_tokens(line)
            if used + c > DIGEST_TOKENS - 20:
                lines.append(f"... {len(digest_lines) - len(lines)} older entries omitted")
                break
            lines.append(line)
            used += c
        digest = "\n[HISTORY DIGEST — older steps, newest last]\n" + "\n".join(reversed(lines))

    messages = [{"role": "system", "content": sys_base + digest}, goal_msg]
    for m in kept:  # merge same-role neighbours so roles alternate
        if messages[-1]["role"] == m["role"] and m["role"] != "system":
            messages[-1] = {"role": m["role"], "content": _merge(messages[-1]["content"], m["content"])}
        else:
            messages.append(m)
    used = sum(est_tokens(m["content"]) for m in messages)
    return Built(messages, used, snap, len(digest_lines))


def resume_pack(store: Store, sid: str, ws: Path, budget_tokens: int, vision: bool = False, max_code_lines: int = 200,
                browser: bool = False, out_chars: int = 4000) -> str:
    """One paste-able text for a fresh web chat: the whole rebuilt context, flattened."""
    from .prompt import RESUME_HEADER
    if store.is_blocks(sid):
        from . import blocks_mode, v3
        return (v3 if store.session(sid)["contract"] == "v3" else blocks_mode).pack(store, sid, ws, budget_tokens, browser, out_chars)
    b = build(store, sid, ws, budget_tokens, vision=vision, max_code_lines=max_code_lines, browser=browser)
    parts = [RESUME_HEADER.format(sid=sid)]
    for m in b.messages:
        tag = {"system": "SYSTEM", "user": "USER/HARNESS", "assistant": "YOU (earlier)"}[m["role"]]
        c = m["content"]
        if isinstance(c, list):
            c = "".join(x["text"] if x.get("type") == "text" else "[картинка: preview из последнего шага]" for x in c)
        parts.append(f"===== {tag} =====\n{c}")
    parts.append("===== NOW =====\n" + ("Continue with the next step." if store.task_at(sid) is not None
                                          else "Greet the user and ask for the goal, as said above."))
    return "\n\n".join(parts)
