"""The way to the goal in the v3 contract: the PLAN block, its checks, what counts as movement, when a jump is asked for and when the work stops.
The design is vibe's (HX_0_3_1_COMPILED_SPEC.md, 2026-12-23), the jump and the stack of what is missing are Vladimir's idea. Four changes to vibe's text, agreed with
Vladimir the same day: a jump is asked for again whenever the goal has come no closer, a fact is not movement; outputs are compared by likeness (an animated page
moves a few digits); files are kept before a RUN too; a new chat also gets the talk. No DB, no files, no running of code here."""
from __future__ import annotations

import ast
import difflib
import re

FORMS = 'exists <путь>; changed <путь>; contains <путь> "<текст>"; regex <путь> "<шаблон>"; stdout "<текст>"; check OK; check >= N/M'
DEPTH = 4
CHECKS = ("check.py", "check_task.py")


def new_state() -> dict:
    return {"version": 0, "why": "", "at": None, "goal": "", "goal_checks": [], "steps": [], "base": {}, "score": 0.0, "contact": False, "far": 0, "still": 0, "misses": 0,
            "shas": {}, "outs": [], "best": 0.0, "last_check": "", "need": 0, "asserts": 0, "weak": "", "fail": "", "hinted": False}


def resumed(st: dict) -> None:
    """The user has spoken or pressed "go on": counts start anew, and a changed check.py is taken as it is."""
    st.update(far=0, still=0, misses=0, outs=[], weak="", need=0, asserts=0)


# ---------------------------------------------------------------- the block
def _rel(p: str) -> str:
    return p.strip().strip("\"«»'`").replace("\\", "/").removeprefix("./")


def check_of(text: str) -> list:
    t = text.strip().rstrip(".").strip()
    m = re.fullmatch(r"check\s*(?:\.py)?\s*(?:OK|ОК)", t, re.I)
    if m:
        return ["check", "", 0, 0]
    m = re.fullmatch(r"check\s*(?:>=|≥)\s*(\d+)\s*/\s*(\d+)", t, re.I)
    if m:
        return ["check", "", int(m[1]), int(m[2])]
    m = re.fullmatch(r"(exists|changed)\s+(.+)", t, re.I)
    if m:
        return [m[1].lower(), _rel(m[2]), 0, 0]
    m = re.fullmatch(r"(contains|regex)\s+(\"[^\"]+\"|\S+)\s+[\"«](.+)[\"»]", t, re.I | re.S)
    if m:
        if m[1].lower() == "regex":
            try:
                re.compile(m[3])
            except re.error as e:
                raise ValueError(f"{t!r}: шаблон не разбирается, {e}")
        return [m[1].lower(), _rel(m[2]), m[3], 0]
    m = re.fullmatch(r"stdout\s+[\"«](.+)[\"»]", t, re.I | re.S)
    if m:
        return ["stdout", "", m[1], 0]
    raise ValueError(f"проверку {t!r} программа сделать не может. Бывают только такие: {FORMS}")


def say(c: list) -> str:
    kind, path, arg, m = c
    return {"check": f"check >= {arg}/{m}" if m else "check OK", "exists": f"exists {path}", "changed": f"changed {path}", "stdout": f'stdout "{arg}"'}.get(kind) or f'{kind} {path} "{arg}"'


def says(cs: list) -> str:
    return "; ".join(map(say, cs))


def _checks(text: str) -> list:
    return [check_of(x) for x in re.findall(r"(?:\"[^\"]*\"|«[^»]*»|[^;])+", text) if x.strip(" .")]


_KEY = re.compile(r"\s*(?:-\s*)?(?:(GOAL|ЦЕЛЬ)\s*:|(\d+)[.)]\s|(NEED|CLOSED|DEAD|НЕТ|ЗАКРЫТО|ТУПИК)\s+([\w.-]{1,40})\s*:|(FACT|ФАКТ)\s*(?:\[([^\]]+)\])?\s*:)\s*(.*)")


def parse(body: str) -> dict:
    """{"goal": (text, checks) or None, "steps": [...], "gaps"/"closed"/"dead": [(id, text)], "facts": [(file or "", text)]}; ValueError says what is wrong."""
    out, rows = {"goal": None, "steps": [], "gaps": [], "closed": [], "dead": [], "facts": []}, []
    for raw in body.split("\n"):
        m = _KEY.match(raw)
        if m:
            rows.append([m, m[7]])
        elif raw.strip() and rows:
            rows[-1][1] += " " + raw.strip()
    for m, text in rows:
        text = text.strip()
        if m[1] or m[2]:
            what, _, checks = re.split(r"(\|?\s*\b(?:CHECK|Проверка)\s*:)", text, maxsplit=1, flags=re.I) if re.search(r"\b(?:CHECK|Проверка)\s*:", text, re.I) else (text, "", "")
            name = "GOAL" if m[1] else f"шаг {m[2]}"
            got = _checks(checks)
            if not got:
                raise ValueError(f"{name}: нет проверки. Пиши: {'GOAL: итог' if m[1] else m[2] + '. шаг'} | CHECK: ... Бывают: {FORMS}")
            if m[1]:
                out["goal"] = (what.strip(" |"), got)
            else:
                out["steps"].append({"text": what.strip(" |"), "checks": got, "state": "", "got": ""})
        elif m[3]:
            out[{"NEED": "gaps", "CLOSED": "closed", "DEAD": "dead", "НЕТ": "gaps", "ЗАКРЫТО": "closed", "ТУПИК": "dead"}[m[3]]].append((m[4], text))
        elif text:
            out["facts"].append((_rel(m[6]) if m[6] else "", text))
    if not rows:
        raise ValueError("нет ни одной строки вида GOAL:, «1. шаг | CHECK: ...», NEED id:, CLOSED id:, DEAD id: или FACT:")
    return out


def accept(st: dict, head: str, new: dict, step: int, facts: dict) -> str:
    """The goal and the steps of a parsed block; "" when it brought only news (NEED, FACT ...). ValueError: refused, the old plan stands."""
    if not new["goal"] and not new["steps"]:
        return ""
    if not new["goal"] and not st["version"]:
        raise ValueError("в первом плане нужна строка GOAL: итог | CHECK: ...")
    if new["goal"] and st["version"] and sorted(map(say, new["goal"][1])) != sorted(map(say, st["goal_checks"])):
        raise ValueError(f"проверка цели между версиями не меняется. Она такая: {says(st['goal_checks'])}")
    old = {(s["text"], says(s["checks"])): s for s in st["steps"]}
    steps = [old.get((s["text"], says(s["checks"])), s) for s in new["steps"]]
    for n, s in enumerate(steps, 1):
        if not s["state"] and all(c[0] in ("exists", "contains", "regex") for c in s["checks"]) and all(look(c, facts, {})[0] for c in s["checks"]):
            raise ValueError(f"шаг {n} уже выполнен: «{says(s['checks'])}» верно и сейчас, такая проверка ничего не покажет")
    if st["version"] and [(s["text"], says(s["checks"])) for s in steps] == list(old) and len(steps) == len(st["steps"]):
        return "" if new["gaps"] or new["closed"] or new["dead"] or new["facts"] else f"PLAN тот же, действует v{st['version']}."
    if new["goal"]:
        st["goal"], st["goal_checks"] = new["goal"]
    st.update(version=st["version"] + 1, at=step, steps=steps, misses=0, why=re.sub(r"^\s*v?\d*\s*", "", head).strip(" ():").removeprefix("причина:").strip()[:300])
    st["base"] = {c[1]: facts["files"].get(c[1]) for cs in [st["goal_checks"]] + [s["checks"] for s in steps] for c in cs if c[0] == "changed"}
    return f"PLAN v{st['version']} OK: шагов {len(steps)}."


# ---------------------------------------------------------------- checks
def look(c: list, facts: dict, base: dict) -> tuple[bool, str]:
    kind, path, arg, m = c
    if kind == "check":
        r = facts["check"]
        if r is None:
            return False, "проверки нет, напиши check.py"
        ok = r["n"] >= arg and r["m"] >= m if m else r["ok"]
        return ok, f"CHECK {r['n']}/{r['m']}" if r["m"] > 1 or r["ok"] else "CHECK не прошёл"
    if kind == "stdout":
        return arg in facts["out"], f"«{arg[:60]}» есть в выводе" if arg in facts["out"] else f"в выводе нет «{arg[:60]}»"
    if path not in facts["files"]:
        return False, f"{path} нет"
    if kind == "changed":
        ok = facts["files"][path] != base.get(path)
        return ok, f"{path} изменился" if ok else f"{path} не менялся"
    text = facts["read"](path)
    if kind == "exists":
        return bool(text), f"{path} есть" if text else f"{path} пустой"
    ok = arg in text if kind == "contains" else re.search(arg, text, re.M) is not None
    return ok, f"в {path} есть «{arg[:60]}»" if ok else f"в {path} нет «{arg[:60]}»"


def goal_files(st: dict) -> set:
    return {c[1] for c in st["goal_checks"] if c[1]}


def measure(st: dict, facts: dict) -> tuple[float, str, bool]:
    got, words, whole = 0.0, [], True
    for c in st["goal_checks"]:
        ok, w = look(c, facts, st["base"])
        r = facts["check"]
        got += 1.0 if ok else min(.999, r["n"] / max(1, c[3] or r["m"])) if c[0] == "check" and r else 0.0
        whole = whole and ok
        words.append(w)
    return round(got, 6), ", ".join(words), whole


def alike(a: str, b: str, code_a: str, code_b: str) -> bool:
    """Two outputs that say the same: an animated page changes a few digits each time. Short ones ("0", "True") say little, so the code has to be alike too."""
    if abs(len(a) - len(b)) > .05 * max(len(a), len(b)):
        return False
    near = lambda x, y, k: (m := difflib.SequenceMatcher(None, x, y, autojunk=False)).quick_ratio() > k and m.ratio() > k
    return (a == b or len(a) >= 80 and near(a, b, .95)) and (len(a) >= 80 or near(code_a, code_b, .8))


def strength(source: str) -> int | None:
    """How many asserts say something; None: it doesn't parse."""
    try:
        return sum(isinstance(x, ast.Assert) and not isinstance(x.test, ast.Constant) for x in ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError):
        return None


def weaker(st: dict, source: str, m: int) -> bool:
    """Fewer cases, or fewer asserts and nothing counted in their place (six asserts turned into a loop that prints N/6 are not fewer)."""
    k = strength(source)
    return st["need"] > 1 and 0 < m < st["need"] or k is not None and k < st["asserts"] and not (m > 1 and m >= st["need"])


STILL = 20       # steps without movement before the work stops; contract_v3.md names the number too. 12 until 0.3.5: of 16 runs that went past 12, seven solved the task


def judge(st: dict, step: int, *, named: list, version_before: int, facts: dict, ws_sha: str, changed: list, rolled: bool, out: str, code: str, news: int, closed: int, check_src: str | None,
          done: bool, gap: str) -> tuple[list[str], bool, bool]:
    """After a reply was run: (lines for the answer, whether the work stops, whether there was movement). `news`: gaps opened, closed or given up; `gap`: the one on top."""
    notes, moved, closer, stop = [], news > 0 or st["version"] > version_before, closed > 0, ""
    r = facts["check"]
    # ---- the files
    if changed:
        was = st["shas"].get(ws_sha)
        if was is None:
            st["shas"][ws_sha] = step
            st["shas"] = dict(list(st["shas"].items())[-300:])
            st["outs"] = []
            real = [f for f in changed if f not in CHECKS]
            moved = True
            mine = goal_files(st)
            if any(f in mine for f in real) if mine else real:
                closer = st["contact"] = True
        elif not rolled:
            notes.append(f"[PING-PONG] Файлы снова как после шага #{was}: движения нет.")
    # ---- check.py must not get easier
    if check_src is not None and "check.py" in changed and not done:
        k, m = strength(check_src), r["m"] if r and r["name"] == "check.py" else 0
        if weaker(st, check_src, m):
            st["weak"] = f"WEAKER? check.py стал слабее (assert: {st['asserts']} -> {k}, M: {st['need']} -> {m}). Верни проверки или спроси человека."
            notes.append(st["weak"])
        else:
            st["weak"], st["asserts"], st["need"] = "", max(st["asserts"], k or 0), max(st["need"], m)
    # ---- the goal
    if r:
        st["contact"] = True
        now = r["n"] / max(1, r["m"]) if not r["ok"] else 1.0
        if now > st["best"]:
            closer, st["best"] = True, now
        st["last_check"] = f"CHECK {r['n']}/{r['m']} (шаг #{step})"
        st["fail"] = "" if r["ok"] else r["out"][-1500:]
    whole = False
    if st["version"]:
        open_ = next((n for n, s in enumerate(st["steps"], 1) if s["state"] != "ok"), 0)
        missed = False
        for n in [n for n in named if 1 <= n <= len(st["steps"])] or ([open_] if open_ else []):
            s = st["steps"][n - 1]
            res = [look(c, facts, st["base"]) for c in s["checks"]]
            words = ", ".join(w for ok, w in res if ok or n in named)
            if all(ok for ok, _ in res):
                if s["state"] != "ok" or n in named:
                    notes.append(f"MATCH {n}: {words}.")
                moved = moved or s["state"] != "ok"
                s["state"], s["got"] = "ok", words
            elif n in named:
                missed = True
                s["state"], s["got"] = "miss", ", ".join(w for ok, w in res if not ok)
                notes.append(f"MISMATCH {n}: ожидал: {says([c for c, (ok, _) in zip(s['checks'], res) if not ok])}; получил: {s['got']}.")
        if changed or r or named:
            score, words, whole = measure(st, facts)
            better = score > st["score"]
            if better:
                st["score"], closer = score, True
            notes.append(f"GOAL: {words}" + (". Всё сошлось." + ("" if done else " Напиши DONE.") if whole else ", ближе, чем было." if better else "."))
        st["misses"] = 0 if closer else st["misses"] + missed
        if missed and not closer:
            if st["misses"] >= 3:
                stop = "STOP: 3 промаха без новой версии плана."
            else:
                notes.append("Чего не хватило? NEED <id>: <чего> -> <как создать>, или новая версия плана.")
    # ---- the same answer again
    if out.strip() and not (changed and st["shas"].get(ws_sha) == step):
        same = [n for n, o, c in st["outs"] if alike(out[:4000], o, code[:2000], c)]
        if len(same) >= 2:
            stop = stop or f"STOP: в третий раз почти тот же вывод (шаги #{', #'.join(map(str, same))})."
        elif same:
            notes.append(f"[SAME OUTPUT] Почти то же, что на шаге #{same[0]}, и файлы не менялись. Ещё раз даст то же самое: измени подход.")
        st["outs"] = (st["outs"] + [[step, out[:4000], code[:2000]]])[-8:]
    # ---- counters
    moved = moved or closer
    st["still"] = 0 if moved else st["still"] + 1
    st["far"] = 0 if closer else st["far"] + 1
    if done:
        return notes, False, moved
    if not st["version"] and r and r["ok"]:
        whole = True
        notes.append("Проверка прошла. Если всё сделано, напиши DONE.")
    if st["still"] >= STILL:
        stop = stop or f"STOP: {STILL} шагов без движения."
    if stop:
        return notes + [stop + " Останавливаюсь и зову человека."], True, moved
    if whole:
        return notes, False, moved
    tail = (f" Открыто NEED {gap}." if gap else "") + (f" Последнее измерение: {st['last_check']}." if st["last_check"] else "")
    if st["still"] and st["still"] % 6 == 0:
        notes.append(f"STALL: {st['still']} шагов без движения.{tail} Сделай прыжок: поправь файл цели из того, что уже знаешь, или измерь CHECK.")
    elif not st["contact"] and st["far"] >= 2 and st["far"] % 2 == 0:
        notes.append(("JUMP? " if st["far"] == 2 else "STALL: ") + f"шагов: {st['far']}, а цели ещё не касались. Следующим ответом создай или поправь файл цели из того, что уже знаешь, либо напиши check.py и измерь CHECK.")
    elif st["contact"] and st["far"] and st["far"] % 6 == 0:
        notes.append(f"JUMP? Цель не ближе уже {st['far']} шагов.{tail} Внеси в файл цели то, что узнал, пусть не всё, и посмотри, чего не хватило.")
    if not st["version"] and step >= 3 and not st["hinted"]:
        st["hinted"] = True
        notes.append("PLAN? Задача длиннее двух шагов: пришли <<<PLAN v1 с GOAL и её проверкой вместе со следующим действием.")
    return notes, False, moved


def view(st: dict) -> str:
    if not st["version"]:
        return ""
    mark = {"ok": "сошлось", "miss": "НЕ СОШЛОСЬ", "": "ещё не сделан"}
    rows = [f"PLAN v{st['version']} (шаг #{st['at']}" + (f"; причина: {st['why']}" if st["why"] else "") + ")", f"GOAL: {st['goal']} | CHECK: {says(st['goal_checks'])}"]
    return "\n".join(rows + [f"{n}. {s['text']} | CHECK: {says(s['checks'])} | {mark[s['state']]}" + (f": {s['got']}" if s["got"] else "") for n, s in enumerate(st["steps"], 1)])
