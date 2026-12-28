"""The programmatic digest of the older part of a conversation.

It is computed from the turns at every request and changes nothing in the database. References are positional,
so they survive a fork, a rollback and an undo:
    #N          the N-th human message (goal, goal edit or user message)
    #N.K        the K-th step (call) of that message
    #N.answer   the final answer of that message
    #N.mK       the K-th attached material of that message (by reference; read through `history`)

Older messages are shown as restore points (the harness's clean `want` and references to `have`), plus the last two
final answers and the step lines of the last message. The current message and any unpointed message stand word for
word. The kernel reads the exact code, output and input material through `history`.
"""
from __future__ import annotations

import json
import re

from .context import est_tokens

HUMAN = ("goal", "goal_edit", "user")
REF = re.compile(r"^#?(\d+)(?:\.(m\d+|\d+|answer))?$")
HEAD = ("Older part of the chat in short: restore points of finished messages, the last two final answers and the step "
        "lines of the last message. A restore point is never rewritten: if a later message corrects an earlier one, "
        "the later one wins. A ban or wish marked \"only in this turn\" was for that message only and is over now. "
        "A restore point is a retelling: when the user disputes what he said or meant, open "
        "history(\"#N\") and go by his exact words. Older answers and step lines are not shown. Search first, it is "
        "the only index now: await history(search=\"words\") searches the text; await history() lists messages; "
        "await history(\"#1\") gives the whole message #1; await history(\"#1.m1\") gives its input material; "
        "await history(\"#1.2\") gives the code and output of step 2.")
VOLUME_HEAD = ("Older messages may stand rolled up in volumes: a closed volume never changes, so the text before it "
                "stays in the cache. A folded volume is one line of the table of contents: await history(\"V1\") "
                "opens it in full and await history(\"V1.diff\") opens its full diff. Search covers volumes too.")
NO_SAY = "(no say)"
SAY_MAX = 300
CODE_MAX = 200
CLIP_BYTES = 40_000
MAX_RESULTS = 40
FOREIGN_ANSWER_MAX = 2000
FOREIGN_STEPS_MAX = 20


def model_label(author: str, current: str) -> str:
    """A label for the model that did a piece of work, or '' when it is the reader's own.
    With no reader model (older callers, tests) nothing is labelled."""
    if not current:
        return ""
    author = author or ""
    if author == current:
        return ""
    return author or "unknown model"


def work_authors(g: dict) -> list[str]:
    """Distinct assistant models of a group, in order; '' means unknown."""
    out = []
    for st in g.get("steps") or []:
        out.append(st.get("model") or "")
    for a in g.get("answers") or []:
        out.append(a.get("model") or "")
    return list(dict.fromkeys(out))


def author_labels(authors, current: str) -> list[str]:
    out = []
    for a in authors:
        label = model_label(a, current)
        if label and label not in out:
            out.append(label)
    return out


def foreign_answers_to_show(gs: list[dict], current: str, current_turn: int | None = None) -> set[int]:
    """Turn ids of foreign final answers that belong in the visible text.

    The last answer of each foreign model in a stretch before a message of the reader (or before
    the current message) is shown. Once shown it stays: a later foreign message does not hide it,
    because its own next message keeps it in place. That keeps the prefix of successive requests
    byte for byte."""
    if not current:
        return set()
    show: set[int] = set()
    pending: dict[str, int] = {}
    for g in gs:
        is_current = current_turn is not None and g["user"].get("turn_id") == current_turn
        own = is_current or current in work_authors(g)
        last_foreign: dict[str, int] = {}
        for a in g.get("answers") or []:
            author = a.get("model") or ""
            if model_label(author, current):
                last_foreign[author] = a["turn_id"]
        if own:
            show.update(pending.values())
            pending.clear()
            show.update(last_foreign.values())
        else:
            pending.update(last_foreign)
    show.update(pending.values())
    return show


def _call_parts(raw) -> tuple[str, str]:
    """(code, one-line say) of a tool call's arguments."""
    try:
        a = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return "", ""
    if not isinstance(a, dict):
        return "", ""
    code = a.get("code") if isinstance(a.get("code"), str) else ""
    say = " ".join(a["say"].split()) if isinstance(a.get("say"), str) else ""
    return code, say


def _one_line(text: str, limit: int) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _config(store):
    from .config import Config
    return Config(home=store.path.parent)


def groups(store, sid: str, start_id: int | None = None, upto_id: int | None = None, cfg=None) -> list[dict]:
    """All message groups of the session (or those from start_id up to upto_id), oldest first.
    Each group: number, user, steps, answers, answer, point (the stored restore point or None)."""
    points = store.restore_points(sid) if hasattr(store, "restore_points") else []
    return groups_of(store.turns(sid), start_id=start_id, upto_id=upto_id, points=points,
                      cfg=cfg or _config(store), store=store, sid=sid)


def point_of(row) -> dict | None:
    """A restore_points row as a dict: want and the list of have references with their #N.mK refs."""
    if row is None:
        return None
    try:
        have = json.loads(row["have"]) if row["have"] else []
    except (TypeError, ValueError, KeyError, IndexError):
        have = []
    if not isinstance(have, list):
        have = []
    n = int(row["message_no"] or 0)
    out_have = []
    for k, item in enumerate(have, 1):
        if isinstance(item, dict):
            what = str(item.get("what") or "").strip()
            where = str(item.get("where") or "").strip()
        else:
            what, where = "", str(item or "").strip()
        if what and where:
            out_have.append({"ref": f"#{n}.m{k}", "what": what, "where": where})
    try:
        model = row["model"] or ""
    except (KeyError, IndexError):
        model = ""
    return {"turn_id": row["turn_id"], "message_no": n, "want": row["want"] or "",
            "have": out_have, "model": model}


def groups_of(rows, start_id: int | None = None, upto_id: int | None = None, points: list | None = None,
               cfg=None, store=None, sid: str = "") -> list[dict]:
    """groups() over already loaded turns (so a caller can keep the rows it already read).
    With cfg and store the exact text and size of each material reference is attached to its point."""
    out: list[dict] = []
    n, cur, pending = 0, None, []
    by_turn = {}
    for p in points or []:
        item = point_of(p)
        if item is None:
            continue
        if cfg is not None and store is not None and sid:
            from . import restore
            for it in item["have"]:
                text = restore.material_text(store, sid, item, it["where"], cfg)
                it["text"] = text
                it["size"] = len(text) if text is not None else None
        by_turn[item["turn_id"]] = item

    def flush():
        for st in pending:
            if st["output"] is None:
                st["output"] = "[cell interrupted: no result was recorded]"
        pending.clear()

    for t in rows:
        if upto_id is not None and t["id"] > upto_id:
            break
        if t["role"] in HUMAN:
            flush()
            n += 1
            if start_id is not None and t["id"] < start_id:
                cur = None
                continue
            cur = {"number": n, "user": {"kind": "user", "ref": f"#{n}", "number": n,
                                         "turn_id": t["id"], "text": t["content"] or ""},
                   "steps": [], "answers": [], "answer": None, "point": by_turn.get(t["id"])}
            out.append(cur)
            continue
        if cur is None:
            continue
        if t["role"] == "assistant":
            calls = json.loads(t["calls"]) if t["calls"] else []
            if calls:
                flush()
                for c in calls:
                    code, say = _call_parts((c.get("function") or {}).get("arguments"))
                    k = len(cur["steps"]) + 1
                    st = {"kind": "step", "ref": f"#{n}.{k}", "number": n, "step": k, "turn_id": t["id"],
                          "code": code, "say": say, "output": None,
                          "model": (t["model"] or "") if "model" in t.keys() else ""}
                    cur["steps"].append(st)
                    pending.append(st)
            elif (t["content"] or "").strip():
                cur["answers"].append({"kind": "answer", "ref": f"#{n}.answer", "number": n,
                                        "turn_id": t["id"], "text": t["content"],
                                        "model": (t["model"] or "") if "model" in t.keys() else ""})
        elif t["role"] == "observation" and pending:
            pending.pop(0)["output"] = t["content"] or ""
    flush()
    for g in out:
        g["answer"] = g["answers"][-1] if g["answers"] else None
    return out


def step_line(st: dict) -> str:
    """One line for a step: its say, or the first non-empty code line when there is no say."""
    if st["say"]:
        return f"{st['ref']} say: {_one_line(st['say'], SAY_MAX)}"
    first = next((x.strip() for x in (st["code"] or "").splitlines() if x.strip()), "")
    if first:
        return f"{st['ref']} code: {_one_line(first, CODE_MAX)}"
    return f"{st['ref']} {NO_SAY}"


def budget_for(high: int) -> int:
    """The digest's share of the context threshold (9/16, so 72K at 128K), kept for cut records.
    The digest itself is not shortened to it; only fitting to a model's window may hide old parts."""
    return max(200, int(high) * 9 // 16)


def point_text(g: dict, model: str = "") -> str:
    """The digest block of one restore point. The point is never rewritten; a later one wins.
    With `model`, a point written by another model says whose it is and what "I" means in it."""
    p = g["point"]
    title = f"#{g['number']} restore point"
    who = model_label(p.get("model") or "", model)
    if who:
        title += f' (written by {who}, another model, not you; "I" or "before me" in it means that model)'
    out = [title, f"want: {p.get('want', '')}"]
    if p.get("have"):
        out.append("have:")
        for it in p["have"]:
            ref = it.get("ref", "")
            if it.get("text") is None and it.get("size") is None:
                out.append(f"- {ref} ({it.get('where', 'material')}: not readable now) await history(\"{ref}\")")
            else:
                out.append(f"- {ref} ({it.get('what', 'material')}; {it.get('where', '')}; "
                           f"{int(it.get('size') or 0)} chars) await history(\"{ref}\")")
    return "\n".join(out)


def answer_block(g: dict, model: str = "", bounded: bool = False) -> str:
    """A final answer; with `model` its foreign author is named; a long foreign answer is bounded."""
    a = g["answer"]
    text = a.get("text") or ""
    if bounded and len(text) > FOREIGN_ANSWER_MAX:
        left = len(text) - FOREIGN_ANSWER_MAX
        text = text[:FOREIGN_ANSWER_MAX] + f'\n[... {left} chars omitted; await history("{a["ref"]}")]'
    who = model_label(a.get("model") or "", model)
    title = a["ref"] + (f" (answer by {who}, another model, not you)" if who else "")
    return f"{title}\n{text}"


def work_result(store, sid: str, g: dict) -> str:
    """Machine facts about a finished/interrupted stretch from the workspace snapshots, never from the model."""
    if store is None:
        return "result: unknown (no database record)"
    start = int(g["user"]["turn_id"])
    end_row = store.conn.execute(
        "SELECT MIN(id) FROM turns WHERE session_id=? AND id>? AND role IN ('goal','goal_edit','user')",
        (sid, start)).fetchone()
    end = end_row[0] if end_row and end_row[0] is not None else None
    changed: set[str] = set()
    ins, outs = [], []
    for c in store.cycles(sid):
        it = c["in_turn_id"]
        if it is None or it < start or (end is not None and it >= end):
            continue
        try:
            ch = json.loads(c["changed"]) if c["changed"] else []
        except (TypeError, ValueError):
            ch = []
        if isinstance(ch, list):
            changed.update(str(x) for x in ch)
        if c["snapshot_in"]:
            ins.append(c["snapshot_in"])
        if c["snapshot_out"]:
            outs.append(c["snapshot_out"])
    snap = f"; snapshot out: {outs[-1][:12]}" if outs else ""
    if changed:
        return "result: changed files: " + ", ".join(sorted(changed)) + snap
    if outs:
        return "result: no changed files were recorded between the snapshots" + snap
    if ins:
        return "result: unknown (entry snapshot exists, no exit snapshot at the border)"
    return "result: unknown (no snapshot at the border)"


def unfinished_text(g: dict, store, sid: str, model: str) -> str:
    """An interrupted message: never hidden, always says whose work it was and what is known of the result."""
    if not model:
        return f"#{g['number']} is unfinished: no final answer is recorded."
    authors = work_authors(g)
    lines = [f"#{g['number']} is unfinished: no final answer is recorded."]
    if authors:
        names = []
        for a in authors:
            if a == model:
                names.append(f"{model} (you)")
            else:
                names.append(f"{a or 'unknown model'} (another model, not you)")
        lines.append(f"Worked by: {', '.join(names)}.")
    else:
        lines.append("Worked by: unknown model (not you).")
    lines.append(work_result(store, sid, g))
    return "\n".join(lines)


def limited_step_lines(steps: list[dict], model: str = "", number: int | None = None,
                        limit: int = FOREIGN_STEPS_MAX) -> list[str]:
    """Step lines, bounded for old interrupted work; names where the rest can be read."""
    if not limit or len(steps) <= limit:
        return step_lines(steps, model)
    out = step_lines(steps[:limit], model)
    left = len(steps) - limit
    where = f'await history("#{number}")' if number is not None else "await history()"
    out.append(f"[... {left} step lines omitted; {where} for all steps]")
    return out


def foreign_step_lines(steps: list[dict], number: int | None = None,
                        limit: int = FOREIGN_STEPS_MAX) -> list[str]:
    """Another model's step lines with their code and output, bounded for old interrupted work."""
    out: list[str] = []
    for st in steps[:limit] if limit else steps:
        code = next((x.strip() for x in (st.get("code") or "").splitlines() if x.strip()), "")
        line = st["ref"]
        if st.get("say"):
            line += f" say: {_one_line(st['say'], SAY_MAX)}"
        if code:
            line += f" | code: {_one_line(code, CODE_MAX)}"
        if st.get("output") is not None:
            line += f" | out: {_one_line(st['output'], CODE_MAX)}"
        out.append(line)
    if limit and len(steps) > limit:
        where = f'await history("#{number}")' if number is not None else "await history()"
        out.append(f"[... {len(steps) - limit} step lines omitted; {where} for all steps]")
    return out


def foreign_block(g: dict, store, sid: str, model: str, with_user: bool = False,
                   shown_foreign: set[int] | None = None, interrupted: bool = False) -> str:
    """Another model's finished or unfinished work as a synthetic block, never as the reader's own turns."""
    labels = author_labels(work_authors(g), model)
    who = ", ".join(labels) if labels else "unknown model"
    out = [f"[hx] #{g['number']} was worked on by {who}, another model, not you. "
           f"Its work, steps and words are not yours."]
    if with_user:
        out.append(f"{g['user']['ref']}\n{g['user']['text']}")
    if g.get("point") is not None:
        out.append(point_text(g, model))
    else:
        out.extend(foreign_step_lines(g.get("steps") or [], g["number"], FOREIGN_STEPS_MAX))
    if (g.get("answer") is not None
            and (g.get("point") is None or
                 (shown_foreign and g["answer"]["turn_id"] in shown_foreign))):
        out.append(answer_block(g, model, bounded=True))
    if interrupted:
        out.append(unfinished_text(g, store, sid, model))
    return "\n".join(out)


def step_lines(steps: list[dict], model: str = "") -> list[str]:
    """Step lines; when another model's steps appear, one machine banner per run of that model."""
    out: list[str] = []
    run = None
    for st in steps:
        who = model_label(st.get("model") or "", model)
        if who and who != run:
            out.append(f"[hx] steps by {who}, another model, not you:")
            run = who
        elif not who:
            run = None
        out.append(step_line(st))
    return out


def _volume_map(gs: list[dict], volumes: list[dict]) -> dict:
    """message number -> volumes that cover it."""
    by_num: dict[int, list[dict]] = {}
    for v in volumes:
        a, b = int(v.get("first_message") or 0), int(v.get("last_message") or 0)
        if a <= 0 or b < a:
            continue
        for n in range(a, b + 1):
            by_num.setdefault(n, []).append(v)
    return by_num


def volume_authors(v: dict, gs: list[dict]) -> list[str]:
    """Distinct assistant models of the stretch a volume covers, from the originals in the database."""
    a, b = int(v.get("first_message") or 0), int(v.get("last_message") or 0)
    covered = [g for g in gs if a <= g["number"] <= b] if a > 0 and b >= a else []
    if not covered:
        lo, hi = int(v.get("first_turn_id") or 0), int(v.get("last_turn_id") or 0)
        covered = [g for g in gs if lo <= int(g["user"]["turn_id"]) <= hi]
    out: list[str] = []
    for g in covered:
        for author in work_authors(g):
            if author not in out:
                out.append(author)
    if not out and v.get("model"):
        out.append(v.get("model") or "")
    return out


FIT_KEYS = ("steps", "volumes", "answers", "points", "users")


def fit_state(view: int = 0, stored: dict | None = None) -> dict:
    """How much of an old digest is hidden to fit the current model window.
    0 = all shown; a positive count hides that many of the oldest items; -1 hides all.
    The legacy `view` levels map to hiding whole categories at once."""
    state = {"steps": 1 if view >= 1 else 0,
             "volumes": -1 if view >= 2 else 0,
             "answers": -1 if view >= 3 else 0,
             "points": -1 if view >= 4 else 0,
             "users": -1 if view >= 5 else 0}
    if stored:
        for k in FIT_KEYS:
            if k in stored:
                state[k] = int(stored[k])
    return state


def fit_used(state: dict) -> bool:
    return any(int(state.get(k, 0)) for k in FIT_KEYS)


def render(gs: list[dict], budget: int = 2000, current: int | None = None,
           volumes: list | None = None, keep: int = 2, fold_at: int = 5, model: str = "",
           store=None, sid: str = "", finished: set[int] | None = None, view: int = 0,
           fit: dict | None = None) -> str:
    """The digest text of these groups: restore points of finished messages, the last two final answers and the
    step lines of the last message. Closed volumes replace the stretch of talk they cover, byte for byte. The
    budget itself does not shorten or drop anything: restore points and the words of the user stand whole unless
    `fit` (fitting to a smaller model window) hides the oldest parts. A message with no point, and the current
    message (`current`: its human turn id), stand word for word. Everything else is in the database for the
    kernel's `history`."""
    if not gs:
        return ""
    # fit: gradual hiding chosen for this border and window, in this order: step lines, old volumes,
    # old answers, old restore points, old user messages. The last message of the user and the
    # current message are never shortened. `view` is the older all-or-nothing form.
    fit_now = fit_state(view, fit)
    hide_steps = bool(fit_now["steps"])
    vols = [dict(v) for v in (volumes or [])]
    blocks: list[str] = []
    answered = [g for g in gs if g.get("answer")]
    last_two = {id(g) for g in answered[-2:]}
    last = gs[-1]
    shown_foreign = foreign_answers_to_show(gs, model, current) if model else set()

    def is_finished(g: dict) -> bool:
        if finished is not None:
            return g["user"].get("turn_id") in finished
        return g.get("answer") is not None

    def show_answer(g: dict) -> bool:
        if g.get("answer") is None:
            return False
        if g["answer"]["turn_id"] in shown_foreign:
            return True
        if id(g) not in last_two:
            return False
        return not model or not model_label(g["answer"].get("model") or "", model)

    def is_current(g: dict) -> bool:
        return current is not None and g["user"].get("turn_id") == current

    # What the gradual fit hides, oldest first inside each category. The current message is
    # never hidden and the last message of the user is never shortened.
    folded = vols[:-keep] if keep > 0 and len(vols) >= fold_at else []
    folded_nums = {int(v["num"]) for v in folded}
    hide_volumes = int(fit_now["volumes"])
    if hide_volumes:
        extra = [v for v in vols if int(v["num"]) not in folded_nums]
        extra = extra if hide_volumes < 0 else extra[:hide_volumes]
        folded_nums.update(int(v["num"]) for v in extra)
    point_ids = [id(g) for g in gs if g.get("point") and g.get("answer") is not None and not is_current(g)]
    hide_points = int(fit_now["points"])
    hidden_points = set(point_ids if hide_points < 0 else point_ids[:max(0, hide_points)])
    answer_ids = [id(g) for g in gs if show_answer(g) and g is not last]
    hide_answers = int(fit_now["answers"])
    hidden_answers = set(answer_ids if hide_answers < 0 else answer_ids[:max(0, hide_answers)])
    user_ids = [id(g) for g in gs if g is not last and not is_current(g)]
    hide_users = int(fit_now["users"])
    hidden_users = set(user_ids if hide_users < 0 else user_ids[:max(0, hide_users)])

    def user_text(g: dict) -> str:
        text = g["user"]["text"]
        if id(g) in hidden_users:
            n = 240
            if len(text) > 2 * n + 40:
                text = (text[:n] + "\n[... shortened to fit the model window; await history(\""
                        + g["user"]["ref"] + "\") for the whole message ...]\n" + text[-n:])
        return f"{g['user']['ref']}\n{text}"

    def point_omitted(g: dict) -> str:
        return (f"{g['user']['ref']} (restore point omitted to fit the model window; "
                f"await history(\"{g['user']['ref']}\") for the message)")

    def steps_omitted(g: dict) -> str:
        return (f"[hx] step lines of #{g['number']} hidden to fit the model window; "
                f"await history(\"{g['user']['ref']}\") for all steps")

    def answer_omitted(g: dict) -> str:
        return (f"[hx] final answer of #{g['number']} hidden to fit the model window; "
                f"await history(\"{g['answer']['ref']}\") for it")

    if not vols:
        for g in gs:
            p = g.get("point")
            cur = is_current(g)
            interrupted = model and not cur and not is_finished(g)
            if p and g.get("answer") is not None and not cur:
                if id(g) in hidden_points:
                    blocks.append(point_omitted(g))
                else:
                    labels = author_labels(work_authors(g), model) if model else []
                    if len(labels) > 1:
                        blocks.append(f"[hx] #{g['number']} was worked on by {', '.join(labels)}, "
                                      f"another model, not you.")
                    blocks.append(point_text(g, model))
            else:
                labels = author_labels(work_authors(g), model) if model else []
                if labels:
                    blocks.append(f"[hx] #{g['number']} was worked on by {', '.join(labels)}, "
                                  f"another model, not you.")
                blocks.append(user_text(g))
            if not hide_steps:
                if interrupted:
                    blocks.extend(limited_step_lines(g["steps"], model, g["number"]))
                elif g is last:
                    blocks.extend(step_lines(g["steps"], model))
            elif (interrupted or g is last) and g["steps"]:
                blocks.append(steps_omitted(g))
            if interrupted:
                blocks.append(unfinished_text(g, store, sid, model))
            if show_answer(g):
                if id(g) in hidden_answers:
                    blocks.append(answer_omitted(g))
                else:
                    blocks.append(answer_block(g, model,
                        bounded=bool(model_label(g["answer"].get("model") or "", model))))
        return HEAD + "\n\n" + "\n\n".join(blocks)

    vmap = _volume_map(gs, vols)
    shown: set[int] = set()
    toc: list[str] = []
    rules: list[str] = []

    def emit(v: dict) -> None:
        num = int(v["num"])
        shown.add(num)
        if num in folded_nums:
            a, b = int(v.get("first_message") or 0), int(v.get("last_message") or 0)
            toc.append(f"V{num}: messages #{a}-#{b} (closed by {v.get('closed_by') or 'unknown'}): "
                       f'await history("V{num}")')
        else:
            text = v.get("text") or ""
            authors = volume_authors(v, gs)
            labels = author_labels(authors, model)
            if labels:
                banner = (f"[hx] volume V{num} holds work by {', '.join(labels)}, another model, not you. "
                          f"Its text is not yours.")
                if any(a == model for a in authors):
                    banner += f" Work marked {model} in it is yours."
                text = banner + "\n" + text
            blocks.append(text)

    for g in gs:
        cand = vmap.get(g["number"], [])
        full = next((v for v in cand if (v.get("kind") or "messages") == "messages"), None)
        parts = [v for v in cand if v.get("kind") == "part"]
        cur = is_current(g)
        interrupted = model and not cur and not is_finished(g)
        if full is not None:
            num = int(full["num"])
            if num not in shown:
                emit(full)
            if num in folded_nums and g.get("point") and id(g) not in hidden_points:
                rules.append(point_text(g, model))
            if show_answer(g) and num in folded_nums:
                if id(g) in hidden_answers:
                    blocks.append(answer_omitted(g))
                else:
                    blocks.append(answer_block(g, model))
            if interrupted and f"#{g['number']} is unfinished" not in (full.get("text") or ""):
                blocks.append(user_text(g))
                blocks.append(unfinished_text(g, store, sid, model))
            continue
        p = g.get("point")
        if p and g.get("answer") is not None and not cur:
            if id(g) in hidden_points:
                blocks.append(point_omitted(g))
            else:
                blocks.append(point_text(g, model))
        else:
            labels = author_labels(work_authors(g), model) if model else []
            if labels:
                blocks.append(f"[hx] #{g['number']} was worked on by {', '.join(labels)}, "
                              f"another model, not you.")
            blocks.append(user_text(g))
        for v in parts:
            if int(v["num"]) not in shown:
                emit(v)
        covered = [(int(v["first_turn_id"]), int(v["last_turn_id"])) for v in parts]
        rest = [st for st in g["steps"]
                if not any(a <= int(st.get("turn_id") or 0) <= b for a, b in covered)]
        if not hide_steps:
            if interrupted:
                blocks.extend(limited_step_lines(rest, model, g["number"]))
            elif g is last:
                blocks.extend(step_lines(rest, model))
        elif (interrupted or g is last) and rest:
            blocks.append(steps_omitted(g))
        if interrupted:
            blocks.append(unfinished_text(g, store, sid, model))
        if show_answer(g):
            if id(g) in hidden_answers:
                blocks.append(answer_omitted(g))
            else:
                blocks.append(answer_block(g, model,
                    bounded=bool(model_label(g["answer"].get("model") or "", model))))
    head = [HEAD + (" To fit this model's window some parts were hidden or shortened; each place names its "
                     "reference for history()." if fit_used(fit_now) else ""), VOLUME_HEAD]
    if toc:
        head.append("Table of contents of old volumes (one line each; open in full with history()):\n" + "\n".join(toc))
    if rules:
        head.append("Rules and wants of the session from the old volumes (always in full):\n" + "\n\n".join(rules))
    return "\n".join(head) + "\n\n" + "\n\n".join(blocks)


def all_places(gs: list[dict], volumes: list | None = None):
    for g in gs:
        yield g["user"]
        yield from g["steps"]
        yield from g["answers"]
        for it in (g.get("point") or {}).get("have", []):
            if it.get("text") is not None:
                yield {"kind": "material", "ref": it.get("ref", ""), "text": it["text"],
                       "label": it.get("what", "material")}
    for v in volumes or []:
        d = dict(v)
        yield {"kind": "volume", "ref": f"V{d['num']}", "text": d.get("text") or "",
               "label": f"volume V{d['num']}"}
        if d.get("diff"):
            yield {"kind": "volume", "ref": f"V{d['num']}.diff", "text": d["diff"],
                   "label": f"volume V{d['num']} diff"}


def answer(store, sid: str, ask: dict, cfg=None) -> dict:
    """Answer a history request of the kernel: list, one message, one reference, or a search.
    Only this session's turns are read; nothing is written."""
    if store.session(sid) is None:
        return {"error": "no session"}
    gs = groups(store, sid, cfg=cfg)
    vols = list(store.volumes(sid)) if hasattr(store, "volumes") else []
    if "search" in ask:
        try:
            offset = int(ask.get("offset", 0))
        except (TypeError, ValueError):
            return {"error": "search offset must be an integer"}
        if isinstance(ask.get("offset", 0), bool) or offset < 0:
            return {"error": "search offset must be a non-negative integer"}
        return {"text": search_text(gs, str(ask.get("search") or ""), vols, offset=offset)}
    if "ref" in ask:
        return {"text": ref_text(gs, str(ask.get("ref") or ""), vols)}
    if "number" in ask:
        try:
            n = int(ask.get("number"))
        except (TypeError, ValueError):
            return {"error": "message number must be an integer"}
        return {"text": message_text(gs, n)}
    return {"text": list_text(gs, vols)}


def list_text(gs: list[dict], volumes: list | None = None) -> str:
    lines = []
    for g in gs:
        first = next((x.strip() for x in g["user"]["text"].splitlines() if x.strip()), "")
        lines.append(f"{g['user']['ref']}: {_one_line(first, 120)}")
    if volumes:
        lines.append("")
        lines.append("volumes:")
        for v in volumes:
            d = dict(v)
            lines.append(f"V{d['num']}: messages #{d.get('first_message')}-#{d.get('last_message')} "
                         f"({d.get('closed_by') or 'unknown'})")
    return "\n".join(lines) if lines else "there are no messages in this chat yet"


def message_text(gs: list[dict], n: int) -> str:
    g = next((x for x in gs if x["number"] == n), None)
    if g is None:
        raise LookupError(f"no message #{n} in this chat")
    parts = [f"{g['user']['ref']}\n{g['user']['text']}"]
    for st in g["steps"]:
        parts.append(place_text(st))
    for a in g["answers"]:
        parts.append(f"{a['ref']}\n{a['text']}")
    return _clip("\n\n".join(parts))


def place_text(p: dict) -> str:
    if p["kind"] == "user":
        return f"{p['ref']}\n{p['text']}"
    if p["kind"] == "answer":
        return f"{p['ref']}\n{p['text']}"
    return (f"{p['ref']}\n"
            f"say: {p['say'] or NO_SAY}\n"
            f"code:\n{p['code']}\n"
            f"output:\n{p['output'] or ''}")


def ref_text(gs: list[dict], ref: str, volumes: list | None = None) -> str:
    s = ref.strip()
    vm = re.fullmatch(r"(?:volume\s+)?[Vv](\d+)(?:\.diff)?", s, re.I)
    if vm and volumes is not None:
        num = int(vm.group(1))
        row = next((dict(v) for v in volumes if int(v["num"]) == num), None)
        if row is None:
            raise LookupError(f"no volume V{num} in this chat")
        if s.lower().endswith(".diff"):
            if not row.get("diff"):
                return f"Volume V{num} has no diff"
            return row["diff"]
        return row.get("text") or ""
    m = REF.fullmatch(s)
    if not m:
        raise LookupError(f"not a reference of this chat: {ref!r}")
    n, suffix = int(m.group(1)), m.group(2)
    if suffix is None:
        return message_text(gs, n)
    g = next((x for x in gs if x["number"] == n), None)
    if g is None:
        raise LookupError(f"no message #{n} in this chat")
    if suffix == "answer":
        if not g["answers"]:
            raise LookupError(f"message #{n} has no answer")
        return _clip("\n\n".join(f"{a['ref']}\n{a['text']}" for a in g["answers"]))
    if suffix.startswith("m"):
        it = next((x for x in (g.get("point") or {}).get("have", []) if x.get("ref") == f"#{n}.{suffix}"), None)
        if it is None:
            raise LookupError(f"message #{n} has no input material {suffix}")
        if it.get("text") is None:
            return f"{it.get('ref')} ({it.get('where', 'material')}: not readable now); the original message is history(\"#{n}\")"
        return _clip(f"{it.get('ref')} ({it.get('what', 'material')}; {it.get('where', '')}; {int(it.get('size') or 0)} chars)\n{it.get('text', '')}")
    k = int(suffix)
    st = next((x for x in g["steps"] if x["step"] == k), None)
    if st is None:
        raise LookupError(f"message #{n} has no step {k}")
    return _clip(place_text(st))


def _clip(text: str) -> str:
    data = text.encode("utf-8")
    if len(data) <= CLIP_BYTES:
        return text
    return data[:CLIP_BYTES].decode("utf-8", "ignore") + f"\n[... {len(data) - CLIP_BYTES} bytes omitted; use a narrower reference ...]"


def _norm(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


_RU = ("иями", "ями", "ами", "ыми", "ими", "ого", "его", "ому", "ему", "ая", "яя", "ое", "ее", "ые", "ие",
       "ую", "юю", "ой", "ей", "ий", "ый", "ом", "ем", "им", "ым", "ах", "ях", "ов", "ев", "а", "я", "о", "е",
       "ы", "и", "у", "ю", "ь", "й")
_EN = ("ing", "ers", "ion", "ed", "es", "er", "s")


def _variants(token: str) -> list[str]:
    """The word itself and its stem without a common Russian (or English) ending, so a part of a word is enough."""
    out = [token]
    if len(token) < 4:
        return out
    for e in _RU:
        if token.endswith(e) and len(token) - len(e) >= 3:
            out.append(token[:-len(e)])
            break
    if token.isascii() and token.isalpha():
        for e in _EN:
            if token.endswith(e) and len(token) - len(e) >= 3:
                out.append(token[:-len(e)])
                break
    return list(dict.fromkeys(out))


def _place_text(p: dict) -> str:
    if p["kind"] in ("user", "answer", "material", "volume"):
        return p["text"]
    return "\n".join(x for x in (p["say"], p["code"], p["output"]) if x)


def search_text(gs: list[dict], query: str, volumes: list | None = None, offset: int = 0) -> str:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("search offset must be a non-negative integer")
    words = re.findall(r"\w+", _norm(query))
    if not words:
        raise LookupError("the search text is empty")
    found = []
    for p in all_places(gs, volumes):
        text = _place_text(p)
        low = _norm(text)
        if all(any(v in low for v in _variants(w)) for w in words):
            at = min((low.find(v) for w in words for v in _variants(w) if v in low), default=0)
            start, end = max(0, at - 60), min(len(text), at + 140)
            snippet = " ".join(text[start:end].split())
            found.append(f"{p['ref']}: {snippet}")
    if not found:
        return f'no matches for "{query}"'
    page = found[offset:offset + MAX_RESULTS]
    head = f'search "{query}": {len(found)} place(s)'
    if not page:
        return head + f"\nno places at offset {offset}"
    out = head + "\n" + "\n".join(page)
    rest = len(found) - offset - len(page)
    if rest > 0:
        out += f"\n... and {rest} more; use offset={offset + len(page)} to continue"
    return out
