"""The way to the goal as a forecast (contract "forecast", 0.2.21). The idea is Vladimir's: the first forecast is one step, a jump straight to the goal;
a miss shows what was lacking, a point is put before the goal, and the next jump starts from there; the goal never changes, the way may.
The form of the block, the kinds of checks and the limits (6, 12, 3): DeepSeek-V4.1-Flash, 2026-12-23. The program looks at the results itself and never
takes the model's word for them. No DB and no running of code here: `facts` brings what the reply has really done."""
from __future__ import annotations

import re

KIND = "ПРОГНОЗ"
FORMS = ("файл <путь> существует; файл <путь> изменился; находок в <путь> >= N; вывод содержит число > N; вывод содержит <подстрока>; check.py OK")
_STEP = re.compile(r"\s*(?:(\d+)[.)]|(Последний шаг)\s*:)\s*(.*)")
_CHECK = re.compile(r"\s*Проверка(?:\s+цели)?\s*:\s*(.*)", re.I)
_Q = " \t«»\"'`"
_PATH = r"[«\"'`]?([^\s;«»\"'`]+?)[»\"'`]?"


def new_state() -> dict:
    return {"version": 0, "why": "", "at": None, "steps": [], "goal": None, "base": {}, "score": None, "score_at": None, "need": 0, "past": [], "seen": [],
            "misses": 0, "unchecked": 0, "still": 0, "told": []}


def _one(text: str, path: str) -> tuple:
    """A check as (kind, argument, number); ValueError if the program can't make it itself."""
    t = text.strip().rstrip(".").strip()
    m = re.fullmatch(rf"файл\s+{_PATH}\s+(существует|есть|изменился|изменён)", t, re.I)
    if m:
        return ("file" if m[2].lower() in ("существует", "есть") else "changed", _rel(m[1]), 1)
    if re.fullmatch(r"check\.py\s*(?:OK|ОК|проходит|прошёл|VERIFIED)", t, re.I):
        return ("check", "check.py", 1)
    m = re.fullmatch(rf"находок(?:\s+в(?:\s+файле)?(?:\s+{_PATH})?)?\s*(>=|≥|>)\s*(\d+)", t, re.I)
    if m:
        p = _rel(m[1]) if m[1] else path
        if not p:
            raise ValueError(f"{t!r}: в каком файле?")
        return ("count", p, int(m[3]) + (m[2] == ">"))
    m = re.fullmatch(r"вывод\s+содержит\s+число\s*(>=|≥|>)\s*(-?\d+(?:\.\d+)?)", t, re.I)
    if m:
        return ("number" if m[1] == ">" else "number_eq", m[2], 1)
    m = re.fullmatch(r"вывод\s+содержит\s+(.+)", t, re.I | re.S)
    if m and m[1].strip(_Q):
        x = m[1].strip()                                       # only a pair of quotes around all of it goes: 40 пар «имя: строки» stays as it is
        return ("text", x[1:-1] if len(x) > 2 and x[0] + x[-1] in ("«»", '""', "''", "``") and x[0] not in x[1:-1] else x, 1)
    raise ValueError(repr(t))


def _rel(p: str) -> str:
    return p.replace("\\", "/").removeprefix("./")


def parse(body: str) -> list[dict]:
    steps, where = [], None
    for raw in body.split("\n"):
        m, c = _STEP.match(raw), _CHECK.match(raw)
        if m:
            if m[2] and steps and not steps[-1]["raw"]:
                steps[-1]["text"] += " " + m[3].strip()
            elif m[2] and not m[3].strip(" .<>"):
                pass
            else:
                steps.append({"text": m[3].strip(), "raw": []})
            where = "text"
        elif c and steps:
            steps[-1]["raw"].append(c[1]); where = "raw"
        elif steps and raw.strip():
            if where == "raw":
                steps[-1]["raw"].append(raw)
            else:
                steps[-1]["text"] += " " + raw.strip()
    if len(steps) > 1 and not steps[-1]["raw"]:                # "Последний шаг: RESULT.md" that only names the goal again
        steps.pop()
    for n, s in enumerate(steps, 1):
        path, s["checks"] = "", []
        # a ";" inside «…» belongs to the text that is looked for
        for part in re.findall(r"(?:«[^»]*»|\"[^\"]*\"|[^;])+", " ; ".join(s.pop("raw"))):
            if part.strip(" .\t"):
                try:
                    k = _one(part, path)
                except ValueError as e:
                    raise ValueError(f"шаг {n}: проверку {e} программа сделать не может. Бывают только такие: {FORMS}")
                path = k[1] if k[0] in ("file", "changed", "count") else path
                s["checks"].append(list(k))
        if not s["checks"]:
            raise ValueError(f"шаг {n} без проверки")
        s["state"], s["got"] = "", ""
    if not steps:
        raise ValueError("нет ни одного шага вида «1. что делаю» и под ним «Проверка: …»")
    return steps


def say(c) -> str:
    return {"file": f"файл {c[1]} существует", "changed": f"файл {c[1]} изменился", "check": "check.py OK", "count": f"находок в {c[1]} >= {c[2]}", "number": f"вывод содержит число > {c[1]}",
            "number_eq": f"вывод содержит число >= {c[1]}", "text": f"вывод содержит «{c[1]}»"}[c[0]]


def _says(checks) -> str:
    return "; ".join(say(c) for c in checks)


def accept(st: dict, head: str, body: str, step: int, files: dict) -> str:
    """A new version. `files`: {path: what it holds} before anything of this reply was run."""
    fail = lambda why: f"ПРОГНОЗ FAIL: {why}. " + (f"Действует прежний, v{st['version']}." if st["version"] else "Прогноза пока нет.")
    try:
        steps = parse(body)
    except ValueError as e:
        return fail(str(e))
    goal = sorted(tuple(c) for c in steps[-1]["checks"])
    if not st["version"] and len(steps) > 1:
        return fail(f"первый прогноз это один шаг, прыжок сразу в цель, а здесь их {len(steps)}. Оставь последний и сделай его")
    if st["goal"] and goal != sorted(tuple(c) for c in st["goal"]):
        return fail(f"проверка цели (последнего шага) не меняется. Она такая: {_says(st['goal'])}")
    for n, s in enumerate(steps[:-1], 1):
        if all(c[0] == "file" and c[1] in files for c in s["checks"]):
            return fail(f"шаг {n}: проверка «{_says(s['checks'])}» верна уже сейчас, она ничего не покажет")
    if [(s["text"], s["checks"]) for s in steps] == [(s["text"], s["checks"]) for s in st["steps"]]:
        return f"ПРОГНОЗ тот же, действует v{st['version']}."
    if st["version"]:
        st["past"] = (st["past"] + [[st["version"], st["at"], st["score"], st["why"]]])[-20:]
    first = next((x.strip() for x in body.split("\n") if x.strip()), "")
    why = re.sub(r"^\s*v?\d*\s*", "", head).strip(" ():") or ("" if _STEP.match(first) else first)
    st.update(version=st["version"] + 1, why=why.removeprefix("причина:").strip()[:300], at=step, steps=steps, goal=steps[-1]["checks"], misses=0, still=0)
    st["base"] = {c[1]: files.get(c[1]) for s in steps for c in s["checks"] if c[0] == "changed"}
    return f"ПРОГНОЗ v{st['version']} принят: шагов {len(steps)}."


def _look(c, facts, base) -> tuple[bool, str]:
    kind, arg, n = c
    if kind == "file":
        return arg in facts["files"], f"{arg} есть" if arg in facts["files"] else f"{arg} нет"
    if kind == "changed":
        ok = arg in facts["files"] and facts["files"][arg] != base.get(arg)
        return ok, f"{arg} изменился" if ok else f"{arg} не менялся" if arg in facts["files"] else f"{arg} нет"
    if kind == "count":
        got = facts["count"](arg)
        return got >= n, f"находок {got} из {n}"
    if kind == "check":
        ok, got, need, line = facts["check"]()
        return ok, "check.py OK" if ok else f"check.py: {got} из {need}" if need > 1 else "check.py: " + line
    out = facts["out"]
    if kind == "text":
        return arg in out, f"«{arg[:80]}» есть" if arg in out else f"в выводе нет «{arg[:80]}»" if out.strip() else "вывода нет"
    nums = [float(x) for x in re.findall(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.]*\w)", out)]
    ok = any(x > float(arg) or kind == "number_eq" and x == float(arg) for x in nums)
    return ok, f"наибольшее число {max(nums):g}" if nums else "чисел в выводе нет" if out.strip() else "вывода нет"


def measure(st: dict, facts) -> tuple[float, str, bool, int]:
    """(how much of the goal is there, in words, all of it, what check.py asks for)."""
    total, words, whole, asked = 0.0, [], True, 0
    for c in st["goal"]:
        ok, got = _look(c, facts, st["base"])
        whole = whole and ok
        if c[0] == "count":
            total += min(1.0, facts["count"](c[1]) / max(1, c[2]))
        elif c[0] == "check":
            _, have, need, _ = facts["check"]()
            total, asked = total + (1.0 if ok else min(have / max(1, need), 0.999)), need
        else:
            total += ok
        words.append(got)
    return round(total, 6), ", ".join(words), whole, asked


def _outside(reply: str) -> str:
    out, inside = [], False
    for x in reply.replace("\r\n", "\n").split("\n"):
        if inside:
            inside = x.rstrip() != ">>>"
        elif x.startswith("<<<"):
            inside = not x.rstrip().endswith(">>>")
        else:
            out.append(x)
    return "\n".join(out)


def judge(st: dict, reply: str, step: int, facts: dict, changed: bool, version_before: int, done: bool) -> tuple[str, bool]:
    """After the reply was run: (what to add to the answer, whether the work stops)."""
    said, notes, moved, looked = _outside(reply), [], changed or st["version"] > version_before, False
    if st["version"] and st["version"] == version_before:
        for n in {int(x) for x in re.findall(r"(?m)^\s*(?<!НЕ )СОВПАЛО\s+(\d+)", said)}:
            if n <= len(st["steps"]) and st["steps"][n - 1]["state"] == "miss":
                notes.append(f"РАСХОЖДЕНИЕ? Ты пишешь СОВПАЛО {n}, а программа видела другое: {st['steps'][n - 1]['got']}.")
    if st["version"]:
        last = len(st["steps"])
        named = [n for n in dict.fromkeys(int(x) for x in re.findall(r"(?m)^\W*ШАГ\s+(\d+)", said)) if 1 <= n <= last]
        open_ = next((n for n, s in enumerate(st["steps"][:-1], 1) if s["state"] != "ok"), last)
        missed = False
        for n in [x for x in named or [open_] if x != last]:
            s = st["steps"][n - 1]
            res = [_look(c, facts, st["base"]) for c in s["checks"]]
            if all(ok for ok, _ in res):
                looked = True
                moved = moved or s["state"] != "ok"
                if s["state"] != "ok" or named:
                    notes.append(f"СОВПАЛО {n}: {', '.join(g for _, g in res)}.")
                s["state"], s["got"] = "ok", ", ".join(g for _, g in res)
            elif named:
                looked = missed = True
                s["state"], s["got"] = "miss", ", ".join(g for ok, g in res if not ok)
                notes.append(f"НЕ СОВПАЛО {n}: ожидал: {_says([c for c, (ok, _) in zip(s['checks'], res) if not ok])}; получил: {s['got']}.")
        better = False
        if changed or last in named or st["score"] is None:
            score, words, whole, asked = measure(st, facts)
            better = st["score"] is not None and score > st["score"] or st["score"] is None and score > 0
            if asked and asked < st["need"]:
                notes.append(f"ПРОВЕРКА? check.py раньше требовал {st['need']}, теперь {asked}. Проверку цели ослаблять нельзя.")
            st["need"] = max(st["need"], asked)
            if better or st["score"] is None:
                st["score"], st["score_at"] = score, step
            if not st["seen"] or st["seen"][-1][1] != words:
                st["seen"] = (st["seen"] + [[step, words]])[-12:]
            s = st["steps"][-1]
            s["state"], s["got"] = "ok" if whole else "miss" if last in named else s["state"], words
            looked = looked or last in named
            if whole:
                notes.append(f"ЦЕЛЬ: {words}. Всё сошлось. " + ("" if done else "Отдельной строкой DONE."))
            elif last in named:
                missed = missed or not better
                notes.append(f"НЕ СОВПАЛО {last}, цель: {words}" + (", ближе, чем было." if better and len(st["seen"]) > 1 else "."))
            else:
                notes.append(f"ЦЕЛЬ: {words}" + (", ближе, чем было." if better and len(st["seen"]) > 1 else "."))
        ago = step - (st["score_at"] or step)
        if ago >= 6 and ago % 3 == 0 and st["steps"][-1]["state"] != "ok":
            notes.append(f"ЦЕЛЬ не ближе уже {ago} шагов: {st['seen'][-1][1]}.")
        moved = moved or better
        ask = f"Чего не хватило? Пришли <<<ПРОГНОЗ v{st['version'] + 1} (причина: ...): поставь перед целью одну точку, которая это даст."
        if missed:
            st["misses"] += 1
            if st["misses"] < 3:
                notes.append(ask if st["misses"] == 1 else "РАСХОЖДЕНИЕ? Второй раз не сошлось, а прогноз прежний. Если и третий раз будет так же, работа остановится.")
        elif better:
            st["misses"] = 0
            if last == 1 and st["steps"][-1]["state"] != "ok":       # the first jump fell short, as it should: it isn't held against the model
                notes.append(ask)
    st["still"] = 0 if moved else st["still"] + 1
    st["unchecked"] = 0 if looked or st["version"] > version_before else st["unchecked"] + 1
    if done:
        return "\n".join(notes), False
    if st["misses"] >= 3:
        return "\n".join(notes + ["STOP: 3 расхождения без новой версии прогноза. Останавливаюсь и зову человека."]), True
    if st["still"] >= 12:
        return "\n".join(notes + ["STOP: 12 шагов без движения: ни файла, ни сошедшегося шага, ни новой версии прогноза. Останавливаюсь и зову человека."]), True
    if st["unchecked"] and st["unchecked"] % 6 == 0:
        notes.append("ПРОГНОЗ? 6 шагов без сверки. " + (f"Напиши перед блоками ШАГ N: какой шаг прогноза v{st['version']} ты делаешь." if st["version"] else
                                                       "Пришли ПРОГНОЗ v1: один шаг, прыжок сразу в цель, и сделай его из того, что уже знаешь."))
    return "\n".join(notes), False


def resumed(st: dict) -> None:
    st.update(misses=0, unchecked=0, still=0)


def view(st: dict, step: int) -> str:
    if not st["version"]:
        return "ПРОГНОЗ: пока нет."
    mark = {"ok": "СОВПАЛО", "miss": "НЕ СОВПАЛО", "": "ещё не сделан"}
    rows = [f"ПРОГНОЗ v{st['version']} (шаг {st['at']}" + (f"; причина: {st['why']}" if st["why"] else "") + ")"]
    for n, s in enumerate(st["steps"], 1):
        rows += [f"{n}. {s['text']}", f"   Проверка: {_says(s['checks'])}", f"   {mark[s['state']]}" + (f": {s['got']}" if s["got"] else "")]
    if st["seen"]:
        rows.append("ЦЕЛЬ ПО ШАГАМ: " + " -> ".join(f"[{n}] {w}" for n, w in st["seen"]))
    if st["past"]:
        rows.append("ПРЕЖНИЕ ВЕРСИИ:\n" + "\n".join(f"v{v} (шаг {at})" + (f": {why}" if why else "") for v, at, _, why in st["past"]))
    rows.append(f"Сейчас шаг {step}.")
    return "\n".join(rows)
