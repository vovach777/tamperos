"""Human-readable log of a session: the conversation verbatim, Python work one line per step.

Vladimir, 2026-12-22: "нужен полный лог общения: вопросы — ответы пользователя. Работа внутри питона нужна
только под целью питон-скрипта + результат ok/fail". So:
  * the goal, the model's questions/remarks (replies without code) and the user's answers: word for word;
  * a step: its status sentence (what the script is for) and ok / fail (exit N) / timeout, no code, no output;
  * a reply the harness refused: one line with the reason and the start of the reply;
  * per task: final graph and report path.
Built from the session DB only, so it can be regenerated at any time (`hx log <session>`); the API loop and
the bridge also keep HX_HOME/logs/<session>.md current after every reply.
"""
from __future__ import annotations

from pathlib import Path

from .store import Store

CLIP = 160


def _one_line(text: str, n: int = CLIP) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n] + "…"


def _notice_reason(text: str) -> str:
    t = text.strip()
    if t.startswith("REJECTED:"):
        t = t[len("REJECTED:"):].strip()
    return _one_line(t.split(" Nothing was run")[0], 200)


def render(store: Store, sid: str) -> str:
    s = store.session(sid)
    if s is None:
        raise KeyError(sid)
    turns = store.turns(sid)
    steps = {st["assistant_turn_id"]: st for st in store.steps(sid)}
    tasks = store.tasks(sid)
    by_goal = {t["goal_turn_id"]: t for t in tasks}
    out = [f"# Сессия {sid}", f"статус: {s['status']}, создана {s['created_at']}", ""]

    def task_footer(t):
        if t is None:
            return
        nodes = store.nodes(t["id"])
        if nodes:
            out.append("")
            out.append("граф: " + ", ".join(f"{n['key']}={n['status']}" for n in nodes))
        r = store.report(t["id"])
        out.append(f"итог задачи: {t['status']}" + (f", отчёт: {r['path']}" if r else ""))
        out.append("")

    cur = None
    for i, t in enumerate(turns):
        role, text = t["role"], t["content"]
        if role == "goal":
            task_footer(cur)
            cur = by_goal.get(t["id"])
            head = f"task-{cur['num']:04d} «{cur['title'][:80]}»" if cur else "цель"
            out += [f"## {head}", "", "ЦЕЛЬ:", text.strip(), ""]
        elif role == "goal_edit":
            out += ["ЦЕЛЬ ИЗМЕНЕНА:", text.strip(), ""]
        elif role == "user":
            out += ["ТЫ:", text.strip(), ""]
        elif role == "assistant":
            st = steps.get(t["id"])
            nxt = turns[i + 1] if i + 1 < len(turns) else None
            if st is not None:
                if st["exit_code"] is None:
                    res = "не завершён"
                elif st["exit_code"] == 0:
                    res = "ok"
                elif st["exit_code"] == -1:
                    res = "fail (timeout)"
                else:
                    res = f"fail (exit {st['exit_code']})"
                out.append(f"  ▸ шаг {st['id']}: {_one_line(st['status_line']) or '(без описания)'} — {res}")
            elif nxt is not None and nxt["role"] == "notice":
                out.append(f"  ✗ отклонено: {_notice_reason(nxt['content'])} | ответ: «{_one_line(text, 100)}»")
            else:
                out += ["МОДЕЛЬ:", text.strip(), ""]
        elif role == "notice":
            prev = turns[i - 1] if i else None
            if prev is not None and prev["role"] == "assistant" and steps.get(prev["id"]) is None:
                continue        # already shown as the reason of a refused reply
            out.append(f"  ⚠ харнесс: {_notice_reason(text)}")
        # observations are the step's output: the log keeps only ok/fail (on the step line)
    task_footer(cur)
    return "\n".join(out).rstrip() + "\n"


def save(home: Path, store: Store, sid: str) -> Path:
    d = Path(home) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.md"
    p.write_text(render(store, sid), encoding="utf-8")
    return p
