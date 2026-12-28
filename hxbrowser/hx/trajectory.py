"""The way to the goal, as the model itself keeps it: the TRACE block, its journal of facts, the counters that notice a model going nowhere, and
the short pack for a new chat. Rules, texts and code: DeepSeek-V4.1-Flash, 2026-12-23, in three replies. No files, no DB, no network here.
Changed by hand: a field may take several lines (a list under ДАЛЬШЕ was refused, a СВОДКА in lines wiped the journal and said OK); ФАКТ next to СВОДКА is kept;
four loop warnings in a row stop the work again, as in his second table (A B A B went on for ever); clip gives back as many outputs as it got; the limits of
clip are arguments; a blocked step is told that it wasn't run; markers are read at the start of a line only, a path may have spaces."""
import re

MODE_EDIT = "ПРАВКА"
MODE_DESC = "ОПИСАНИЕ"

EXACT_REPEAT = (
    "[ПОВТОР] Этот шаг слово в слово повторяет предыдущий, поэтому второй раз он не "
    "выполнялся: выше прежний ответ. Продолжай с него. Если шаг и правда нужно "
    "выполнить ещё раз, измени код."
)

TRUNCATED = (
    "TRUNCATED: черновик TRACE открыт. Продолжай:\n"
    "<<<CONT path=TRACE\n"
    "следующие строки\n"
    ">>>\n"
    "закончи <<<END path=TRACE>>> или <<<DROP path=TRACE>>>."
)

NO_BLOCKS = (
    "NO BLOCKS: в ответе нет ни одного блока, ничего не выполнено. Не используй ``` и JSON. "
    "Блок открывается строкой <<<RUN (или <<<WRITE path=file, <<<EDIT path=file, <<<TRACE) "
    "и закрывается строкой >>>. Пришли ответ заново: один блок, например\n"
    "<<<RUN\n"
    "print(1)\n"
    ">>>"
)


class PackFail(Exception):
    pass


def new_state():
    return {
        "trace": None,
        "mode": None,
        "facts": [],
        "trace_step": None,
        "trace_new_step": None,
        "draft": None,
        "no_change": 0,
        "no_progress": 0,
        "history": [],
        "no_blocks_count": 0,
        "loops": 0,
        "stopped": False,
        "stop_reason": None,
    }


def _append_attempt(state, key, executed):
    hist = state.setdefault("history", [])
    hist.append({
        "key": key,
        "executed": bool(executed),
        "failed": False,
        "changed": False,
        "step": None,
    })
    if len(hist) > 8:
        del hist[:-8]


_FIELD_RE = re.compile(r"\s*(РЕЖИМ|СЕЙЧАС|ФАКТ|СВОДКА|ДАЛЬШЕ):(.*)")


def _fields(body):
    """[(name, lines)]: a field goes on until the next one begins."""
    out = []
    for raw in body.split("\n"):
        m = _FIELD_RE.match(raw)
        if m:
            out.append((m.group(1), [m.group(2).strip()]))
        elif out:
            out[-1][1].append(raw.rstrip())
    return out


def apply(state, bodies, step):
    if not bodies:
        return ""
    if len(bodies) > 1:
        return "TRACE FAIL: больше одного TRACE в ответе. Прежняя траектория сохранена."

    body = bodies[0]
    if len(body) > 1200:
        return "TRACE FAIL: TRACE длиннее 1200 символов. Прежняя траектория сохранена."

    fields = _fields(body)
    last = {name: "\n".join(lines).strip() for name, lines in fields}
    mode = last.get("РЕЖИМ") if last.get("РЕЖИМ") in (MODE_EDIT, MODE_DESC) else None
    now, nxt = last.get("СЕЙЧАС"), last.get("ДАЛЬШЕ")
    facts_add = [f for name, lines in fields if name == "ФАКТ" for f in [" ".join(x.strip() for x in lines if x.strip())] if f]
    summary = [f for f in (x.strip().removeprefix("- ").strip() for x in last.get("СВОДКА", "").split("\n")) if f]

    if mode is None:
        return "TRACE FAIL: нет РЕЖИМ: ПРАВКА или РЕЖИМ: ОПИСАНИЕ. Прежняя траектория сохранена."
    if not now or not nxt:
        return "TRACE FAIL: нет СЕЙЧАС или ДАЛЬШЕ. Прежняя траектория сохранена."

    old_trace = state.get("trace")
    old_mode = state.get("mode")
    old_facts = list(state.get("facts", []))

    new_facts = summary or old_facts[:]
    for f in facts_add:
        if f not in new_facts:
            new_facts.append(f)

    if len("\n".join(new_facts)) > 800:
        return "TRACE FAIL: журнал фактов превысит 800 символов. Напиши TRACE с СВОДКА: ..."

    changed = (body != old_trace) or (mode != old_mode) or (new_facts != old_facts)
    state["trace"] = body
    state["mode"] = mode
    state["facts"] = new_facts
    state["trace_step"] = step
    if changed:
        state["trace_new_step"] = step
    return "TRACE OK" if changed else "TRACE OK (без изменений)"


def cut(state, lines):
    if state.get("draft") is None:
        state["draft"] = list(lines)
    else:
        state["draft"].extend(lines)
    return TRUNCATED


def cont(state, lines):
    if state.get("draft") is None:
        return "TRACE FAIL: черновика TRACE нет."
    state["draft"].extend(lines)
    return "TRACE DRAFT: черновик TRACE дополнен, открыт."


def end(state, step):
    if state.get("draft") is None:
        return "TRACE FAIL: черновика TRACE нет."
    body = "\n".join(state["draft"])
    state["draft"] = None
    return apply(state, [body], step)


def drop(state):
    if state.get("draft") is None:
        return "TRACE FAIL: черновика TRACE нет."
    state["draft"] = None
    return "TRACE DROP: черновик TRACE выброшен, прежняя траектория сохранена."


def before(state, key, blocks):
    if state.get("stopped"):
        return False, "STOP: работа остановлена. Человек должен сказать «продолжай».", True

    if blocks > 20:
        return (
            False,
            f"TOO MANY BLOCKS: {blocks} > 20. Ничего не выполнено. "
            "Пришли не больше 20 блоков за ответ.",
            False,
        )

    if blocks > 0:
        state["no_blocks_count"] = 0

    if key == "":
        _append_attempt(state, key, True)
        return True, "", False

    hist = state.get("history", [])
    recent = hist[-8:]
    count = sum(1 for r in recent if r.get("key") == key) + 1

    if count >= 6:
        state["stopped"] = True
        state["stop_reason"] = "repeat"
        return (
            False,
            "[ПОВТОР] Этот шаг уже 6 раз среди последних 8. Останавливаюсь и зову человека.",
            True,
        )

    if count >= 3:
        _append_attempt(state, key, False)
        state["loops"] = state.get("loops", 0) + 1
        if state["loops"] >= 4:
            state["stopped"] = True
            state["stop_reason"] = "loop"
            return False, "[ПОВТОР] Четыре шага подряд попали в цикл. Останавливаюсь и зову человека.", True
        return (
            False,
            f"[ПОВТОР] Этот шаг уже {count} раз среди последних 8, сейчас он не выполнялся. "
            "Сделай другой шаг; если шаг нужен снова, измени код.",
            False,
        )
    state["loops"] = 0

    prev = hist[-1] if hist else None
    if prev and prev.get("key") == key:
        if prev.get("failed"):
            _append_attempt(state, key, True)
            return True, "", False
        _append_attempt(state, key, False)
        return False, EXACT_REPEAT, False

    _append_attempt(state, key, True)
    return True, "", False


def after(state, step, key, changed, failed, done):
    hist = state.setdefault("history", [])
    if hist and hist[-1].get("key") == key and hist[-1].get("step") is None:
        rec = hist[-1]
        rec["executed"] = True
        rec["failed"] = bool(failed)
        rec["changed"] = bool(changed)
        rec["step"] = step
    else:
        hist.append({
            "key": key,
            "executed": True,
            "failed": bool(failed),
            "changed": bool(changed),
            "step": step,
        })
        if len(hist) > 8:
            del hist[:-8]

    trace_new = state.get("trace_new_step") == step
    progress = bool(changed) or trace_new
    mode = state.get("mode")

    if changed:
        state["no_change"] = 0
    elif mode == MODE_EDIT:
        state["no_change"] = state.get("no_change", 0) + 1
    else:
        state["no_change"] = 0

    if progress:
        state["no_progress"] = 0
    else:
        state["no_progress"] = state.get("no_progress", 0) + 1

    if changed:
        state["history"] = []
    else:
        state["history"] = state.get("history", [])[-8:]

    if done:
        return "", False

    if mode == MODE_EDIT:
        if state["no_change"] >= 12:
            state["stopped"] = True
            state["stop_reason"] = "no_change"
            return (
                "STOP: 12 шагов без изменения файлов при РЕЖИМ: ПРАВКА. "
                "Останавливаюсь и зову человека.",
                True,
            )
        if state["no_change"] == 6:
            return (
                "STALL: 6 шагов без изменения файлов при РЕЖИМ: ПРАВКА. "
                "Следующий ответ: измени файл или поставь РЕЖИМ: ОПИСАНИЕ и объясни "
                "в СЕЙЧАС, почему правка не нужна.",
                False,
            )
        return "", False

    if state["no_progress"] >= 12:
        state["stopped"] = True
        state["stop_reason"] = "no_progress"
        return (
            "STOP: 12 шагов без правки и без нового TRACE. "
            "Останавливаюсь и зову человека.",
            True,
        )
    if state["no_progress"] == 6:
        return (
            "TRACE? 6 шагов без новой траектории. Напиши TRACE: что установлено "
            "и что дальше, или сделай правку.",
            False,
        )
    return "", False


def no_blocks(state):
    state["no_blocks_count"] = state.get("no_blocks_count", 0) + 1
    if state["no_blocks_count"] >= 3:
        state["stopped"] = True
        state["stop_reason"] = "no_blocks"
        return "STOP: 3 ответа подряд без блоков. Останавливаюсь и зову человека.", True
    return NO_BLOCKS, False


def resumed(state):
    state["no_change"] = 0
    state["no_progress"] = 0
    state["history"] = []
    state["no_blocks_count"] = 0
    state["loops"] = 0
    state["stopped"] = False
    state["stop_reason"] = None


def clip(outputs, one=4000, total=12000):
    """As many outputs as given: only their middle goes, first of each one, then of all together."""
    per = []
    for s in outputs:
        s = str(s)
        if len(s) > one:
            s = (
                s[:one // 2]
                + f"\n[ОБРЕЗАНО: вывод RUN длиннее {one} символов; показаны первые {one // 2} и последние {one // 2}.]\n"
                + s[-(one // 2):]
            )
        per.append(s)

    size = sum(len(s) for s in per)
    if size <= total:
        return per
    marker = (
        f"\n[ОБРЕЗАНО: суммарный вывод длиннее {total} символов; "
        f"показаны первые {total // 2} и последние {total // 2}.]\n"
    )
    out, at, lo, hi = [], 0, total // 2, size - total // 2          # what lies between lo and hi goes
    for s in per:
        head, tail = s[:max(0, lo - at)], s[max(0, hi - at):]
        if at + len(s) <= lo or at >= hi:
            out.append(s)
        else:
            out.append(head + (marker if at <= lo < at + len(s) else "") + tail)
        at += len(s)
    return out


_BLOCK_RE = re.compile(r"<<<([A-Z]+)(?:\s+path=(.*?))?\s*(>>>)?$")


def _compact_model(ans):
    parts, inside, run = [], False, False
    for ln in ans.split("\n"):
        if inside:
            if ln.rstrip() == ">>>":
                inside = run = False
            elif run and ln.strip():
                first = ln.strip()
                parts[-1] += " " + (first[:80] + "…" if len(first) > 80 else first)
                run = False
            continue
        m = _BLOCK_RE.match(ln.rstrip())
        if m:
            parts.append(m.group(1) + (" " + m.group(2) if m.group(2) else ""))
            inside, run = not m.group(3), m.group(1) == "RUN"
    return "; ".join(parts) if parts else "(нет блоков)"


def _compact_program(ans):
    s = str(ans)
    exits = re.findall(r"\[exit \d+\]", s)
    if len(s) <= 600:
        out = s
    else:
        out = s[:300] + "…" + s[-300:]
    if exits:
        last = exits[-1]
        if last not in out:
            out = out + " " + last
    return out


def view(state, step):
    parts = []
    trace = state.get("trace")
    if trace:
        tstep = state.get("trace_step")
        ago = step - tstep if tstep is not None else 0
        text = "\n".join(name + ": " + "\n".join(lines).strip() for name, lines in _fields(trace) if name not in ("ФАКТ", "СВОДКА"))
        parts.append(f"TRACE (шаг {tstep}, {ago} шагов назад):\n" + text)
    else:
        parts.append("TRACE: нет")
    facts = state.get("facts", [])
    parts.append("ЖУРНАЛ:\n" + "\n".join("- " + f for f in facts) if facts else "ЖУРНАЛ: нет")
    return "\n\n".join(parts)


def pack(state, contract, task, files, exchanges, step, check):
    def build(include_old_output=True, include_new_output=True,
              files_limit=30, names_only=False, drop_old=False):
        parts = [str(contract), "ЗАДАЧА: " + str(task)]

        parts.append(view(state, step))

        fl = list(files)
        fl.sort(key=lambda x: (x[1] is None, -(x[1] or 0)))
        shown = fl[:files_limit]
        lines = []
        for path, last in shown:
            if names_only:
                lines.append(path)
            elif last is not None and step - last <= 10:
                lines.append(f"{path} (изменён на шаге {last})")
            else:
                lines.append(path)
        rest = len(fl) - len(shown)
        if rest > 0:
            lines.append(f"... ещё {rest}")
        parts.append("ФАЙЛЫ: " + (", ".join(lines) if lines else "нет"))

        ex = list(exchanges)[-2:]
        if drop_old and len(ex) == 2:
            ex = ex[1:]
        ex_lines = []
        for i, (n, model, prog) in enumerate(ex):
            is_old = (not drop_old and len(ex) == 2 and i == 0)
            m = _compact_model(model)
            p = _compact_program(prog)
            if is_old and not include_old_output:
                p = ""
            if not is_old and not include_new_output:
                p = ""
            ex_lines.append(f"{n}. Модель: {m}. Программа: {p}")
        parts.append("ПОСЛЕДНИЕ ОБМЕНЫ:\n" + ("\n".join(ex_lines) if ex_lines else "нет"))

        mode = state.get("mode") or "нет"
        chk = check if check is not None else "не запускался"
        parts.append(
            f"СТАТУС: шаг {step}; режим {mode}; без правки {state.get('no_change', 0)}; "
            f"без TRACE {state.get('no_progress', 0)}; check.py: {chk}."
        )
        return "\n\n".join(parts)

    attempts = [
        dict(include_old_output=True, include_new_output=True, files_limit=30, names_only=False, drop_old=False),
        dict(include_old_output=False, include_new_output=True, files_limit=30, names_only=False, drop_old=False),
        dict(include_old_output=False, include_new_output=True, files_limit=10, names_only=False, drop_old=False),
        dict(include_old_output=False, include_new_output=True, files_limit=10, names_only=False, drop_old=True),
        dict(include_old_output=False, include_new_output=False, files_limit=10, names_only=False, drop_old=True),
        dict(include_old_output=False, include_new_output=False, files_limit=10, names_only=True, drop_old=True),
    ]

    for kw in attempts:
        text = build(**kw)
        if len(text) <= 10000:
            return text

    raise PackFail(
        "PACK FAIL: текст для нового чата не влезает в 5000 токенов после сокращения "
        "обменов и файлов. Нужно сократить задачу."
    )
