"""The block contract on top of the same sandbox, DB and bridge: one model reply in, one answer out.
The rules live in blocks.py (DeepSeek's executor) and contract_blocks.md; here is only the plumbing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import blocks, forecast, trajectory
from .protocol import clip_output
from .sandbox import run_step

HERE = Path(__file__).resolve().parent
OUT_CHARS = 4000
ASK_REPORT = ("Задача решена. Последний ответ: отчёт человеку, обычный markdown без блоков и без общей рамки ```. Коротко: что сделано, какие файлы, "
              "чем проверено (с числами) и чего check.py не проверяет.")


def contract(browser: bool = False, note: str = "", out_chars: int = OUT_CHARS, ahead: bool = False) -> str:
    """`ahead`: with a forecast of the way (contract_forecast.md) in place of TRACE."""
    if out_chars != OUT_CHARS:
        note = f"Программа отдаёт до {out_chars} знаков вывода одного RUN. Файл, который в них помещается, читай целиком за один раз: print(open(путь, encoding='utf-8').read())\n" + note
    render = (HERE / "contract_render.md").read_text(encoding="utf-8").rstrip() + "\n" if browser else ""
    text = (HERE / "contract_blocks.md").read_text(encoding="utf-8").strip()
    if ahead:
        a, b = text.index("ТРАЕКТОРИЯ. "), text.index("ГОТОВО. ")
        text = text[:a] + (HERE / "contract_forecast.md").read_text(encoding="utf-8").strip() + "\n\n" + text[b:]
    return text.replace("{RENDER}", render) + (f"\n\n{note.strip()}" if note.strip() else "")


def _track(store, sid: str, task, create: bool = False) -> dict | None:
    """The trajectory of the current task. None: the chat was opened with an older contract, which has no TRACE, so its rules don't hold there;
    a pack or an API request (`create`) brings the new contract."""
    from .engine import last_word
    row, tid = store.trajectory(sid), task["id"] if task is not None else None
    if row is None and not create:
        return None
    state = json.loads(row["state"]) if row is not None else None
    if state is None or row["task_id"] != tid:
        state = trajectory.new_state()
        if store.session(sid)["contract"] == "forecast":
            state["ahead"] = forecast.new_state()
        state.update(word=last_word(store, sid), files={}, check=None)
        store.save_trajectory(sid, tid, state)
    elif last_word(store, sid) > state["word"]:                # the user has spoken: every count starts anew
        trajectory.resumed(state)
        if "ahead" in state:
            forecast.resumed(state["ahead"])
        state["word"] = last_word(store, sid)
    return state


def _step_no(store, sid: str, task, upto: int | None = None) -> int:
    return sum(1 for s in store.steps(sid) if s["assistant_turn_id"] > task["goal_turn_id"] and (upto is None or s["assistant_turn_id"] <= upto))


_seen: dict = {}              # path -> (size, mtime, what it holds); only files that look touched are read again


def _state_of(ws: Path) -> dict:
    """{file: what it holds}. By content: a step that writes the same bytes again has changed nothing."""
    out = {}
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("__pycache__", "node_modules")]
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
                old = _seen.get(p)
                if old is None or old[:2] != (st.st_size, st.st_mtime_ns):
                    if st.st_size <= 8 << 20:
                        with open(p, "rb") as fh:
                            what = hashlib.sha1(fh.read()).hexdigest()
                    else:
                        what = f"{st.st_size}:{st.st_mtime_ns}"
                    old = _seen[p] = (st.st_size, st.st_mtime_ns, what)
                out[os.path.relpath(p, ws).replace(os.sep, "/")] = old[2]
            except OSError:
                pass
        if len(out) > 5000:
            break
    return out


_TRACE_TEXT = re.compile(r"(?ms)^<<<TRACE[ \t]*\n.*?^>>>[ \t]*(?:\n|\Z)")


def handle(cfg, store, sid: str, reply: str, source: str) -> tuple:
    """(kind, observation, step id, exit code), as engine.Outcome takes them."""
    from .engine import rejections_in_a_row, steps_since_goal
    task = store.task_at(sid)
    found = blocks._parse_reply(reply.replace("\r\n", "\n"))
    done_line = blocks._has_done_line(reply)
    text_of = lambda b: f"<<<{b.kind} {b.params.get('path', '')}".rstrip() + "\n" + "".join(b.body)
    acts = [b for b in found if not blocks.is_trace(b)]
    key = "\n\n".join(text_of(b) for b in acts)
    track = _track(store, sid, task, create=len(acts) < len(found) or store.session(sid)["contract"] == "forecast") if task is not None and task["status"] != "closed" else None
    # Refusals come before anything is run. The reply at which the work stops is not written as one of the model's: the red button makes it again
    refusal, stop = "", False
    if task is not None and task["status"] == "open" and found:
        run_it, refusal, stop = trajectory.before(track if track is not None else trajectory.new_state(), key, len(found))
        if run_it:
            refusal = ""
        elif refusal == trajectory.EXACT_REPEAT:
            refusal = _answer_to(store, sid, key) + refusal
    elif task is not None and task["status"] == "open" and not done_line and "?" not in _TICKS.sub("", reply):
        refusal, stop = trajectory.no_blocks(track) if track is not None else (trajectory.NO_BLOCKS, False)
    if track is not None:
        store.save_trajectory(sid, task["id"], track)
    if stop:
        store.add_turn(sid, "notice", f"{refusal}\nНе выполнено:\n{reply}", "harness")
        return ("limit", "[HARNESS]\n" + refusal)
    turn_id = store.add_turn(sid, "assistant", reply, source)
    if task is None:
        return ("talk",)                                       # greeting: no goal yet, nothing is executed
    if task["status"] == "closed":
        return ("done", "")
    if task["status"] == "reporting":
        if acts:
            store.set_task_status(task["id"], "open")          # it went on working instead: the task is open again
        else:
            text = "\n".join(x for x in _TRACE_TEXT.sub("", reply).split("\n") if x.strip() != "DONE").strip()
            if text:
                _close(store, sid, task, cfg.workspace(sid), text)
                return ("done", "")
            msg = "[HARNESS]\n" + ASK_REPORT
            store.add_turn(sid, "notice", "REJECTED: " + msg, "harness")
            return ("limit" if rejections_in_a_row(store, sid) >= cfg.max_rejections else "rejected", msg)
    if not found and not done_line and not refusal:
        return ("talk",)                                       # a question to the user
    if refusal:
        msg = "[HARNESS]\n" + refusal
        store.add_turn(sid, "notice", "REJECTED: " + msg, "harness")
        return ("limit" if rejections_in_a_row(store, sid) >= cfg.max_rejections else "rejected", msg)
    if steps_since_goal(store, sid) >= cfg.max_steps:
        msg = f"[HARNESS]\nstep limit {cfg.max_steps} reached for this goal; waiting for the user."
        store.add_turn(sid, "notice", msg, "harness")
        return ("limit", msg)

    ws = cfg.workspace(sid)
    status = next((x.strip() for x in reply.split("\n") if x.strip() and not x.startswith("<<<")), "") if not reply.lstrip().startswith("<<<") else ""
    code = "\n\n".join(text_of(b) for b in found) or "DONE"
    step_id = store.add_step(sid, turn_id, code, status or " + ".join(dict.fromkeys(b.kind for b in found)))
    n, codes, t0 = [0], [], time.monotonic()

    files, outs = _state_of(ws) if track is not None else {}, []
    no, told = _step_no(store, sid, task), []

    ahead = track.get("ahead") if track is not None else None
    version = ahead["version"] if ahead is not None else 0

    def trace(b) -> str:
        if b.kind == forecast.KIND:
            if ahead is None:
                return "WARN: блока ПРОГНОЗ в этом контракте нет, пропущен."
            if not b.closed:
                return "ПРОГНОЗ FAIL: блок не закрыт строкой >>>. Пришли его целиком."
            if told:
                return "ПРОГНОЗ FAIL: в ответе больше одного прогноза, взят первый."
            told.append(True)
            return forecast.accept(ahead, b.params.get("head", ""), "".join(x if x.endswith("\n") else x + "\n" for x in b.body), no, files)
        if ahead is not None:
            return "WARN: TRACE здесь не нужен, путь ведёт ПРОГНОЗ."
        lines = [x[:-1] for x in b.body if x.endswith("\n")]            # whole lines only
        if b.kind == "TRACE":
            if not b.closed:
                track["draft"] = None
                return trajectory.cut(track, lines)
            whole = [x for x in found if x.kind == "TRACE" and x.closed]
            if told:
                return ""                                                # all of them get one answer
            told.append(True)
            track["draft"] = None                                        # a new TRACE makes a forgotten draft useless
            return trajectory.apply(track, ["".join(x.body).rstrip("\n") for x in whole], no)
        if b.kind == "CONT":
            return trajectory.cont(track, lines) if b.closed or track["draft"] is None else trajectory.cut(track, lines)
        return trajectory.end(track, no) if b.kind == "END" else trajectory.drop(track)

    def run(src: str, limit: int = 0):
        n[0] += 1
        shutil.rmtree(ws / ".tmp" / "hxpage", ignore_errors=True)       # a page is opened anew, never from an earlier report
        res = run_step(src, ws, cfg.home, cfg.step_python(sid), step_id, timeout_s=cfg.step_timeout_s, allow_pip=cfg.allow_pip,
                       deny_ctypes=cfg.deny_ctypes, allow_browser=cfg.allow_browser, browser=cfg.browser, script_name=f"step_{step_id:04d}_{n[0]}.py")
        out = res.stdout + ("\n" if res.stdout and not res.stdout.endswith("\n") else "") + res.stderr
        if res.timed_out:
            out += f"\nTIMEOUT: остановлено через {cfg.step_timeout_s} с\n"
        code = res.exit_code if not res.timed_out else (res.exit_code or 1)
        codes.append(code)
        if not limit:                                          # a RUN: its place is kept, all of them are cut together at the end
            outs.append(out)
            return f"\0{len(outs) - 1}\0", code
        out = clip_output(out, limit)
        return out + ("" if not out or out.endswith("\n") else "\n"), code

    def render(path: str, js: str):
        return run(f"from hxpage import probe\nr = probe({path!r}, js={js or None!r})\nraise SystemExit(1 if r['errors'] else 0)\n", 7000)

    text, verified = blocks.Session(ws, run, render if cfg.allow_browser else None, trace if track is not None else None).handle(reply)
    cut = [x + ("" if not x or x.endswith("\n") else "\n") for x in trajectory.clip(outs, cfg.blocks_out_chars, 3 * cfg.blocks_out_chars)]
    text = re.sub("\0(\\d+)\0", lambda m: cut[int(m.group(1))], text)
    report = _after_done(reply) if verified else ""
    obs = "[HARNESS]\n" + text.rstrip("\n") + (f"\n{ASK_REPORT}\nФайлы в папке: {_files(ws)}" if verified and not report else "")
    times = 1 if verified or track is not None else _repeats(store, sid, step_id, code, obs)
    if times >= 3:                                             # Vladimir's rule: asked three times, answered the same three times
        from .engine import LOOPED
        obs += LOOPED.format(n=times)
    failed = any(codes) or any(x.startswith(("FAIL", "TRUNCATED", "WARN")) for x in text.split("\n"))
    halt = False
    if track is not None:
        new = _state_of(ws)
        changed = [f for f in new if files.get(f) != new[f]] + [f for f in files if f not in new]
        track["files"] = dict([(f, i) for f, i in track["files"].items() if f in new and f not in changed] + [(f, no) for f in changed if f in new])
        track["files"] = dict(list(track["files"].items())[-200:])
        if done_line:
            track["check"] = "OK" if verified else f"не прошёл на шаге {no}"
        if ahead is not None:                                  # its own counters judge the way here
            track["no_change"] = track["no_progress"] = 0
        note, halt = trajectory.after(track, no, key, bool(changed), failed, done_line)
        obs += "\n" + note if note else ""
        if ahead is not None and not halt:
            note, halt = forecast.judge(ahead, reply, no, _facts(ws, new, outs, verified, done_line, run, codes), bool(changed), version, verified)
            if halt:
                track["stopped"], track["stop_reason"] = True, "forecast"
            obs += "\n" + note if note else ""
        store.save_trajectory(sid, task["id"], track)
    obs_id = store.add_turn(sid, "observation", obs, "harness")
    store.finish_step(step_id, 1 if failed else 0, obs_id, int((time.monotonic() - t0) * 1000))
    if verified and report:
        _close(store, sid, task, ws, report)
        return ("done", obs, step_id, 0)
    if verified:
        store.set_task_status(task["id"], "reporting")
    from .engine import at_limit
    return ("limit" if not verified and (halt or at_limit(cfg, store, sid)) else "ran", obs, step_id, 1 if failed else 0)


def _facts(ws: Path, files: dict, outs: list, verified: bool, done: bool, run, codes: list) -> dict:
    """What the forecast is held against: the files, what the RUNs of this reply printed, and check.py, run only if something asks for it."""
    kept: list = []
    done = done and bool(outs) and "check.py" in files         # then the last output is that of check.py
    printed = outs[:-1] if done else outs

    def count(path: str) -> int:
        p, bad = blocks._safe_path(ws, path)
        try:
            return 0 if bad else len(re.findall(r"(?m)^##[ \t]+\S", p.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            return 0

    def check() -> tuple:                                      # (passed, how much, of how much, its last words)
        if not kept:
            if "check.py" not in files:
                kept.append((False, 0, 1, "его нет"))
            else:
                n = len(codes)
                out, code = (outs[-1], 0 if verified else 1) if done else run((ws / "check.py").read_text(encoding="utf-8", errors="replace"), 20000)
                del codes[n:]                                  # its failure is not a failure of the step
                m = re.findall(r"(\d+)\s*(?:из|/|of)\s*(\d+)", out)
                have, need = map(int, m[-1]) if m and 0 < int(m[-1][1]) else (int(code == 0), 1)
                kept.append((code == 0, have, need, next((x.strip()[:200] for x in reversed(out.split("\n")) if x.strip()), f"exit {code}")))
        return kept[0]
    return {"files": files, "out": "\n".join(printed), "count": count, "check": check}


_TICKS = re.compile(r"(?s)```.*?```")            # a question mark inside code asks nobody


def _answer_to(store, sid: str, key: str) -> str:
    """What the last step said, for a step that repeats it."""
    s = store.steps(sid)[-1:]
    old = store.conn.execute("SELECT content FROM turns WHERE id=?", (s[0]["observation_turn_id"],)).fetchone() if s else None
    text = old[0].removeprefix("[HARNESS]\n") if old else ""
    return re.split(r"\n(?=TRACE OK|TRACE FAIL|TRACE\?|STALL:|\[ПОВТОР\]|СОВПАЛО|НЕ СОВПАЛО|ЦЕЛЬ|РАСХОЖДЕНИЕ|ПРОГНОЗ\?|ПРОВЕРКА\?)", text)[0] + "\n" if text else ""


WINDOW = 8                    # for chats opened with a contract older than 0.2.20


def _repeats(store, sid: str, step_id: int, code: str, obs: str) -> int:
    """How many times this very step has given this very answer among the last WINDOW steps, this one included: A A A and A B A B A alike."""
    same = lambda t: re.sub(r"step_\d+_\d+", "step", t.split("\n[ПОВТОР]")[0]).strip()
    n = 1
    for s in [s for s in store.steps(sid) if s["id"] < step_id][-(WINDOW - 1):]:
        if s["code"] == code and s["observation_turn_id"]:
            old = store.conn.execute("SELECT content FROM turns WHERE id=?", (s["observation_turn_id"],)).fetchone()
            n += old is not None and same(old[0]) == same(obs)
    return n


def _after_done(reply: str) -> str:
    """The short report of a small task: what follows the DONE line in the same reply."""
    lines = reply.replace("\r\n", "\n").split("\n")
    at = max(i for i, x in enumerate(lines) if x.strip() == "DONE")
    rest = "\n".join(lines[at + 1:]).strip()
    rest = _TRACE_TEXT.sub("", rest + "\n").strip()
    return "" if rest.startswith("[HARNESS]") else rest       # DeepSeek once began to write our answer itself


def _close(store, sid: str, task, ws: Path, report: str) -> None:
    """The report is what the user reads in the chat, drawn by the site; a copy goes to reports/ and the DB."""
    from .tasks import report_rel
    path = ws / report_rel(task)
    try:
        path.parent.mkdir(exist_ok=True)
        path.write_text(report + "\n", encoding="utf-8", newline="\n")
    except OSError:
        pass
    store.save_report(task["id"], str(path), report)
    store.set_task_status(task["id"], "closed")
    store.set_status(sid, "done")
    try:                                                       # the next task needs a check of its own
        (ws / "check.py").replace(ws / f"check_task{task['num']:04d}.py")
    except OSError:
        (ws / "check.py").unlink(missing_ok=True)


def _files(ws: Path) -> str:
    rows, t = [], blocks._hxtools()
    for p in sorted(ws.rglob("*")) if ws.exists() else []:
        rel = p.relative_to(ws)
        if p.is_file() and not any(x.startswith(".") or x == "__pycache__" for x in rel.parts) and not p.name.endswith(".partial.meta"):
            try:
                with t._bytes(p) as b:
                    rows.append(f"{rel.as_posix()} ({f'{len(b)} байт' if b'%s' % bytes(1) in b[:4096] else f'{t._count_lines(b)} строк'})")
            except OSError:
                rows.append(rel.as_posix())
        if len(rows) >= 60:
            break
    return ", ".join(rows) or "пусто"


def _pairs(body: list) -> list[list]:
    """The turns as exchanges: a reply with what came back to it; words of the user before any reply stand alone."""
    out = []
    for t in body:
        if t["role"] == "assistant" or not out:
            out.append([])
        out[-1].append(t)
    return out


def _brief(pair: list, room: int = 300, english: bool = False) -> str:
    """An exchange that doesn't fit whole: what was run and how the answer began. "[exit 0]" alone says nothing about a step that was reading."""
    you, answer, human = ("- YOU: ", "  OUTPUT: ", "- HUMAN: ") if english else ("- ТЫ: ", "  ОТВЕТ: ", "- ЧЕЛОВЕК: ")
    rows = []
    for t in pair:
        text = t["content"].strip()
        if t["role"] == "assistant":
            code = " ⏎ ".join(x.strip() for x in text.split("\n") if x.strip() and x.strip() != ">>>")
            rows.append(you + code[:220] + ("…" if len(code) > 220 else ""))
        elif t["role"] == "observation":
            lines = [x for x in text.split("\n") if x.strip() and x.strip() != "[HARNESS]"]
            mark = [x[:160] for x in lines if x.startswith(("OK", "FAIL", "TRUNCATED", "VERIFIED", "[exit"))]
            said = " ⏎ ".join(x.strip() for x in lines if not x.startswith(("OK", "FAIL", "TRUNCATED", "VERIFIED", "[exit")))
            rows.append(answer + " ".join(mark[:12]) + (" " if mark and said else "") + said[:room] + ("…" if len(said) > room else ""))
        elif t["role"] == "user":
            rows.append(human + " ".join(text.split())[:600])
    return "\n".join(rows)


def _briefs(pairs: list, room: int, english: bool = False) -> str:
    """The older exchanges in short, never above `room` tokens. When they don't all fit, the room goes first to the user's words, then (up to a half)
    to what was changed, then to the latest exchanges; inside each the newest wins, and the head line says how much is told in part or not at all."""
    from .context import est_tokens
    cost = lambda x: est_tokens(x) + 1 if x else 0
    full = [_brief(p, english=english) for p in pairs]
    if sum(map(cost, full)) <= room:
        return "\n".join(x for x in full if x)
    left = max(0, room - 70)                                     # 70: the head line
    said, did, seen = [""] * len(pairs), [""] * len(pairs), set()
    words = [_brief([t for t in p if t["role"] == "user"], english=english) for p in pairs]
    for most in (300, 120, 50):                                  # too many words: all of them get shorter before any is dropped
        if sum(map(cost, words)) > left:
            words = [x if len(x) <= most else x[:most] + "…" for x in words]
    for i in reversed(range(len(pairs))):
        x = words[i]
        if cost(x) <= left:
            said[i], left = x, left - cost(x)
    part = min(left, room // 4)
    for i in reversed(range(len(pairs))):
        done = [x[:120] for t in pairs[i] if t["role"] == "observation" for x in t["content"].split("\n") if x.startswith(("OK path", "FAIL", "VERIFIED"))]
        done = [x for x in dict.fromkeys(done) if x not in seen][:6]      # the same line of a later step is enough
        x = "- " + "; ".join(done) if done else ""
        if x and cost(x) <= part:
            did[i], part, left = x, part - cost(x), left - cost(x)
            seen.update(done)
    told = {m for x in seen for m in re.findall(r"^OK path=(\S+)", x)}      # a file whose edits did not fit is at least named
    files = dict.fromkeys(m for p in reversed(pairs) for t in p if t["role"] == "observation" for m in re.findall(r"(?m)^OK path=(\S+)", t["content"]) if m not in told)
    named, part = [], min(left, room // 4) - 30                  # 30: the words around the names
    for x in files:
        n = (len(x.encode("utf-8")) + 4) // 3                     # with its comma
        if n > part:
            break
        named.append(x)
        part -= n
    names = (f"- changed earlier: {', '.join(reversed(named))}" + (f" and {len(files) - len(named)} more" if len(files) > len(named) else "") if english else
             f"- раньше изменены: {', '.join(reversed(named))}" + (f" и ещё {len(files) - len(named)}" if len(files) > len(named) else "")) if named else ""
    left -= cost(names)
    rows, whole = [], 0
    for i in reversed(range(len(pairs))):
        more = cost(full[i]) - cost(said[i]) - cost(did[i])
        if more <= left:
            left -= more
            whole += 1
            rows.append(full[i])
        else:
            rows.append("\n".join(x for x in (said[i], did[i]) if x))
    rows = [x for x in reversed(rows) if x]
    head = (f"({len(pairs) - whole} steps are told in short: earlier ones only as edits and human words that fit)" if english else
            f"(от {len(pairs) - whole} шагов, больше ранних, здесь только правки и слова человека, что вместилось)")
    return "\n".join([head] + ([names] if names else []) + rows) if room >= 70 else ""


def messages(store, sid: str, ws: Path, high: int, browser: bool = False, note: str = "", out_chars: int = OUT_CHARS, thoughts: bool = False) -> tuple[list[dict], int, int]:
    """(chat messages for the API, their size in tokens, turns left out). The history only grows, so the provider's prompt cache keeps hitting;
    above `high` tokens it is cut once to about half, and what was cut stays as a short list."""
    from .context import est_tokens
    out = [{"role": "system", "content": contract(browser, note, out_chars, store.session(sid)["contract"] == "forecast")}]
    task = store.task_at(sid)
    track = _track(store, sid, task, create=True)
    if task is None:
        out.append({"role": "user", "content": "ЗАДАЧИ ПОКА НЕТ. Поздоровайся одной фразой, спроси задачу и жди."})
        return out, sum(est_tokens(m["content"]) for m in out), 0
    turns = [t for t in store.turns(sid) if t["id"] >= task["goal_turn_id"]]
    goal = [t for t in turns if t["role"] in ("goal", "goal_edit")][-1]["content"]
    body = [t for t in turns if t["role"] in ("assistant", "observation", "user") or (t["role"] == "notice" and t["content"].startswith("REJECTED"))]
    size, first = [est_tokens(t["content"]) + (est_tokens(t["thought"]) if thoughts else 0) for t in body], 0
    for i in range(len(body)):                                # the same walk at every step gives the same cuts
        if sum(size[first:i + 1]) > high:
            starts = [j for j in range(first + 1, i + 1) if body[j]["role"] == "assistant"]
            first = next((j for j in starts if sum(size[j:i + 1]) <= high // 2), starts[-1] if starts else first)
    head = f"ЗАДАЧА {task['num']}:\n{goal.strip()}"
    old = _briefs(_pairs(body[:first]), high // 8) if first else ""
    if old:
        head += "\n\nРАНЬШЕ (коротко: что ты запускал и как начинался ответ):\n" + old
    out.append({"role": "user", "content": head})
    for t in body[first:]:
        role = "assistant" if t["role"] == "assistant" else "user"
        text = t["content"].removeprefix("REJECTED: ").strip() or "(пусто)"
        if out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
        if thoughts and role == "assistant" and t["thought"]:
            out[-1]["reasoning"] = "\n\n".join(x for x in (out[-1].get("reasoning"), t["thought"]) if x)
    if out[-1]["role"] == "assistant":
        out.append({"role": "user", "content": "Продолжай: следующий ответ."})
    if first or not body:                                      # at the very end: it changes at every step and must not spoil the cached part
        out[-1]["content"] += ("\n\n" + _view(track, _step_no(store, sid, task)) if first and _view(track, 0) else "") + "\n\nРАБОЧАЯ ПАПКА: " + _files(ws)
    return out, sum(est_tokens(m["content"]) + est_tokens(m.get("reasoning") or "") for m in out), first


def talk(body: list, room: int, budget_tokens: int) -> list[str]:
    """The exchanges of the task for a new chat, at most `room` tokens."""
    from .context import est_tokens
    parts: list = []
    # The DB has every turn, and the new chat gets as much of it as its window holds: 2/3 of it, the rest is for the work to come.
    # A step made again with the same answer (each earlier resume read the same files anew) is told once, where it was last.
    pairs, seen = [], set()
    for pair in reversed(_pairs(body)):
        k = tuple(t["content"].strip() for t in pair)
        if len(pair) > 1 and all(t["role"] in ("assistant", "observation") for t in pair) and k in seen:
            continue
        seen.add(k)
        pairs.append(pair)
    pairs.reverse()
    name = {"assistant": "ТЫ", "user": "ЧЕЛОВЕК"}
    whole = lambda pair: "\n\n".join(name.get(t["role"], "ПРОГРАММА") + ":\n" + t["content"].strip() for t in pair)
    first = len(pairs)
    size = [est_tokens(whole(x)) + 4 for x in pairs]
    if size[-1] > room:                                    # the last exchange alone is too much: its beginning and end
        pairs[-1] = [{"role": t["role"], "content": clip_output(t["content"], max(400, room * 2 // len(pairs[-1])))} for t in pairs[-1]]
        size[-1] = est_tokens(whole(pairs[-1])) + 4
    if sum(size) > room:
        room = room * 7 // 8                               # something will be told in short
    while first and (size[first - 1] <= room or first == len(pairs)):
        first -= 1
        room -= size[first]
    old = _briefs(pairs[:first], budget_tokens // 12)
    parts.append(f"ЭТО ПРОДОЛЖЕНИЕ ТОЙ ЖЕ РАБОТЫ, перенесённое из базы: {len(pairs) - first} из {len(pairs)} обменов целиком" + (", более ранние коротко" if old else "") +
                 ". Файлы на месте. Что уже прочитано и показано ниже, не читай заново.")
    if old:
        parts.append("РАНЬШЕ (коротко: что ты запускал и как начинался ответ):\n" + old)
    parts.append("ПОСЛЕДНИЕ СООБЩЕНИЯ:\n" + "\n\n".join(whole(x) for x in pairs[first:]))
    return parts


def _view(track: dict, step: int) -> str:
    if track.get("ahead"):
        return forecast.view(track["ahead"], step) if track["ahead"]["version"] else ""
    return trajectory.view(track, step) if track["trace"] else ""


def pack(store, sid: str, ws: Path, budget_tokens: int, browser: bool = False, out_chars: int = OUT_CHARS) -> str:
    """The text for a new chat. With a TRACE: DeepSeek's short pack (contract, goal, trajectory, journal, files, two exchanges in short), within 5000 tokens.
    Without one, or when that can't be made that short: as much of the talk from the DB as the window holds."""
    from .context import est_tokens
    parts = [f"[HARNESS RESUME PACK] {sid}", contract(browser, "", out_chars, store.session(sid)["contract"] == "forecast"), "РАБОЧАЯ ПАПКА: " + _files(ws)]
    task = store.task_at(sid)
    track = _track(store, sid, task, create=True)
    if task is None:
        parts.append("ЗАДАЧИ ПОКА НЕТ. Поздоровайся одной фразой, спроси задачу и жди. Следующее сообщение человека и будет задачей: отвечай на него уже блоками.")
        return "\n\n".join(parts)
    turns = [t for t in store.turns(sid) if t["id"] >= task["goal_turn_id"]]
    goal = [t for t in turns if t["role"] in ("goal", "goal_edit")][-1]["content"]
    parts.append(f"ЗАДАЧА {task['num']}:\n{goal.strip()}")
    body = [t for t in turns if t["role"] in ("assistant", "observation", "user") or (t["role"] == "notice" and t["content"].startswith("REJECTED"))]
    if track["trace"] and task["status"] == "open":
        short = _short_pack(store, sid, ws, task, track, goal, body, "\n\n".join(parts[:2]))
        if short:
            return short
        parts.append(trajectory.view(track, _step_no(store, sid, task)))
    elif track.get("ahead") and task["status"] == "open" and body:
        parts.append(_view(track, _step_no(store, sid, task)))
    if body:
        parts += talk(body, budget_tokens * 2 // 3 - sum(est_tokens(x) for x in parts), budget_tokens)
    if task["status"] == "closed":
        parts.append("Эта задача закрыта. Спроси следующую и жди.")
    elif task["status"] == "reporting":
        parts.append(ASK_REPORT)
    else:
        parts.append("Продолжай: следующий ответ." if body else "Начинай: первый ответ.")
    return "\n\n".join(parts)


def _short_pack(store, sid: str, ws: Path, task, track: dict, goal: str, body: list, head: str) -> str:
    """"" when it doesn't fit."""
    said = [" ".join(t["content"].split()) for t in body if t["role"] == "user" and t["content"].strip().rstrip(".!").lower() not in ("продолжай", "continue", "/help")]
    goal = goal.strip() + ("\n\nЧЕЛОВЕК ДОБАВИЛ ПО ХОДУ:\n" + "\n".join("- " + x for x in said) if said else "")
    pairs = [p for p in _pairs(body) if p[0]["role"] == "assistant"][-2:]
    strip = lambda x: x.removeprefix("REJECTED: ").removeprefix("[HARNESS]\n").strip()
    exchanges = [(_step_no(store, sid, task, p[0]["id"]), p[0]["content"], "\n".join(strip(t["content"]) for t in p[1:] if t["role"] != "user")) for p in pairs]
    files = [(f, track["files"].get(f)) for f in sorted(_state_of(ws))]
    end = "\n\nЭТО ПРОДОЛЖЕНИЕ ТОЙ ЖЕ РАБОТЫ, перенесённое из базы. Файлы на месте. Продолжай с ДАЛЬШЕ: следующий ответ."
    try:
        return trajectory.pack(track, head, goal, files, exchanges, _step_no(store, sid, task), track["check"]) + end
    except trajectory.PackFail:
        return ""
