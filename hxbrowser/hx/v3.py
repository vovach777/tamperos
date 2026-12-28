"""The v3 contract (0.3.0): READ, FIND, CHECK and ROLLBACK next to the blocks of 0.2, the rest of a reply skipped after a failure, PLAN instead of TRACE.
Design: vibe, HX_0_3_1_COMPILED_SPEC.md; what differs from it is said at the top of plan.py. The executor of the old blocks is DeepSeek's (blocks.py)."""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import io
import json
import re
import shutil
import time
import zlib
from pathlib import Path

from . import blocks, blocks_mode, ops, plan, short, trajectory
from .protocol import clip_output
from .sandbox import run_step

HERE = Path(__file__).resolve().parent
HUMAN = "check_task.py"                       # the user's own check: never written by the model
ALONE = ("READ", "FIND", "CHECK", "ROLLBACK", "END", "DROP")        # no body: the header line is all of it
WITH_PATH = ("WRITE", "APPEND", "DEF", "EDIT")
KINDS = ALONE + WITH_PATH + ("RUN", "RENDER", "CONT", "PLAN")
NO_BLOCKS = trajectory.NO_BLOCKS.replace(", <<<TRACE)", ", <<<READ path=file)")
KEEP_FILE, KEEP_ALL = 8 << 20, 64 << 20       # what ROLLBACK can bring back: files up to 8 MB, up to 64 MB of new contents a step


# Rules on trial, off unless Config.v3_try names them. "done": DONE runs the check even with a NEED open, and a passed check closes it.
# "steps": STEP N means nothing; the program looks at the first step that has not come true by itself, so there is no MISMATCH and no stop after three.
# "short": another contract for small models, three things in it (short.py).
# "ops": the contract Qwen4 wrote for itself, batches of commands (ops.py).
TRY = ("done", "steps", "short", "ops")
STEP_WORDS = ((", строку STEP N и вопрос", " и вопрос"),
              ("Перед блоками пиши STEP N, если делаешь шаг плана: программа сама сверит и ответит MATCH или MISMATCH. Три промаха без новой версии, три",
               "Шаги плана программа сверяет сама после каждого ответа: MATCH — шаг сошёлся. Три"))


def contract(browser: bool = False, note: str = "", out_chars: int = blocks_mode.OUT_CHARS, on: tuple = ()) -> str:
    if _mini(on):
        return _mini(on).contract() + (f"\n\n{note.strip()}" if note.strip() else "")
    render = (HERE / "contract_render.md").read_text(encoding="utf-8").rstrip() + "\n" if browser else ""
    text = (HERE / "contract_v3.md").read_text(encoding="utf-8").strip()
    for a, b in STEP_WORDS if "steps" in on else ():
        text = text.replace(a, b)
    return text.replace("{RENDER}\n", render).replace("{OUT}", str(out_chars)) + (f"\n\n{note.strip()}" if note.strip() else "")


# ---------------------------------------------------------------- the reply
_PARAM = re.compile(r"(?:^|\s)(path|lines|query|line|step|end)=")


def _params(tail: str) -> dict:
    at, out = [(m.start(), m.end(), m[1]) for m in _PARAM.finditer(tail)], {}
    for i, (_, e, k) in enumerate(at):
        v = tail[e:at[i + 1][0] if i + 1 < len(at) else len(tail)].strip()
        out.setdefault(k, v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v)
    return out


def parse(reply: str) -> tuple[list, str]:
    """(blocks, the text outside of them)."""
    found, outside, cur, close, closing = [], [], None, ">>>", False
    lines = reply.replace("\r\n", "\n").split("\n")
    for i, raw in enumerate(lines):
        last = i == len(lines) - 1
        if cur is not None:
            if raw.rstrip() == close:
                cur.closed, cur = True, None
            elif not (last and raw == ""):
                cur.body.append(raw if last else raw + "\n")
            continue
        if closing and raw.strip() == ">>>":                   # the closing line of a block that has no body
            closing = False
            continue
        m = re.match(r"<<<([A-ZА-ЯЁ]+)(?=\s|$|>>>)(.*)", raw)
        if not m:
            closing = closing and not raw.strip()
            outside.append(raw)
            continue
        kind, tail = "PLAN" if m[1] == "ПЛАН" else m[1], m[2]
        closing = False
        if kind in ALONE:
            b = blocks._Block(kind, _params(re.sub(r"\s*>>>\s*$", "", tail)))
            b.closed, closing = True, not tail.rstrip().endswith(">>>")
            found.append(b)
            continue
        cur = blocks._Block(kind, {"head": tail.strip()} if kind == "PLAN" else _params(tail))
        close = cur.params.get("end") or ">>>"
        found.append(cur)
    return found, "\n".join(outside)


def _text(b) -> str:
    head = " ".join([b.kind] + [f"{k}={v}" for k, v in b.params.items()])
    return f"<<<{head}\n" + "".join(b.body)


NEWS = re.compile(r"\s*(?:(?:NEED|CLOSED|DEAD|НЕТ|ЗАКРЫТО|ТУПИК)\s+[\w.-]{1,40}|(?:FACT|ФАКТ)\s*(?:\[[^\]]+\])?)\s*:\s*\S")
SHOWN = '<<<RUN\nimport os\nprint(os.listdir("."))\n>>>'


def _wrapped(body: str) -> bool:
    """code='...' around the whole of it, as in a tool call: as Python it is a syntax error or does nothing."""
    t = body.strip()
    if not re.match(r"code\s*=\s*[rf]?[\"']", t) or t[-1] not in "\"'":
        return False
    try:
        return len(ast.parse(t).body) == 1
    except (SyntaxError, ValueError):
        return True


# ---------------------------------------------------------------- the blocks of 0.2, with EDIT line=N
class Session(blocks.Session):
    near_line = 0

    def one(self, b) -> str:
        if b.kind == "RUN" and _wrapped("".join(b.body)):
            return "FAIL: RUN: внутри блока пишется сам код, без code= и кавычек вокруг него. Ничего не выполнено. Вот так:\n" + SHOWN
        if b.kind in ("RUN", "RENDER") and not b.closed:
            return f"FAIL: у блока {b.kind} нет закрывающей строки, поэтому он не выполнен. После кода нужна отдельная строка, в которой только >>>. Вот так:\n" + SHOWN
        self.near_line = int(b.params["line"]) if b.kind == "EDIT" and b.params.get("line", "").isdigit() else 0
        if b.kind == "END":                                    # the draft remembers what the EDIT was asked for
            with contextlib.suppress(OSError, ValueError, KeyError):
                self.near_line = int(json.loads((self.workdir / (b.params.get("path", "") + ".partial.meta")).read_text(encoding="utf-8"))["params"]["line"])
        text = self._process_block(b)[0]
        if b.kind == "CONT" and b.closed and not text:
            rel = b.params.get("path", "")
            text = f"OK черновик {rel}.partial: {blocks._load_draft(self.workdir, rel)[2]} строк. Дальше: ещё CONT или END"
        return text

    def _apply_edit(self, target, rel, content):
        lines = content.split("\n")[:-1]
        if self.near_line and target.is_file() and lines.count("===") == 1:
            t, k = blocks._hxtools(), lines.index("===")
            old, new = "\n".join(lines[:k]), "\n".join(lines[k + 1:])
            with t._bytes(target) as b:
                nl = b"\r\n" if b.find(b"\r\n") != -1 else b"\n"
                o = old.encode("utf-8").replace(b"\n", nl)
                at, n = t._find_all(b, o, 5000) if old.strip() else ([], 0)
                rows = t._lines_of(b, at)
                if n > 1:
                    i = min(range(len(at)), key=lambda j: abs(rows[j] - self.near_line))
                    start, end = at[i], at[i] + len(o)
                    if not new and (start == 0 or b[start - 1:start] == b"\n") and b[end:end + len(nl)] == nl:
                        end += len(nl)
            if n > 1:
                if abs(rows[i] - self.near_line) > 30:
                    return f"FAIL: EDIT path={rel}: рядом со строкой {self.near_line} (±30) старого куска нет, он в строках {rows[:12]}. Файл не тронут"
                t._splice(str(target), start, end, new.encode("utf-8").replace(b"\n", nl))
                return f"OK path={rel} строка {rows[i]}: {k} -> {len(lines) - k - 1} строк (мест было {n}, взято ближайшее к {self.near_line})"
        return super()._apply_edit(target, rel, content)


# ---------------------------------------------------------------- files: what they were, and back
def _files_now(ws: Path) -> dict:
    return {f: h for f, h in blocks_mode._state_of(ws).items() if not f.endswith((".partial", ".partial.meta", ".hxtmp"))}


def _ws_sha(files: dict) -> str:
    from .store import sha
    return sha("\n".join(f"{f} {h}" for f, h in sorted(files.items())))[:16]


def _keep(store, ws: Path, files: dict) -> None:
    """The contents of the files go into the DB before anything may change them, each content once."""
    want = {}
    for f, h in files.items():
        if len(h) == 40 and ":" not in h:
            want.setdefault(h, f)
    hs = list(want)
    for i in range(0, len(hs), 500):
        part = hs[i:i + 500]
        for (h,) in store.conn.execute(f"SELECT sha256 FROM blobs WHERE sha256 IN ({','.join('?' * len(part))})", part):
            want.pop(h, None)
    size = lambda f: (ws / f).stat().st_size if (ws / f).is_file() else 0
    room, rows = KEEP_ALL, []
    for h, f in sorted(want.items(), key=lambda x: size(x[1])):
        n = size(f)
        if n > KEEP_FILE or n > room:
            break
        with contextlib.suppress(OSError):
            rows.append((h, zlib.compress((ws / f).read_bytes(), 1)))
            room -= n
    if rows:
        with store.tx() as c:
            c.executemany("INSERT OR IGNORE INTO blobs(sha256, content) VALUES (?,?)", rows)


def _rollback(store, sid: str, task, ws: Path, to: int, no: int, before: dict) -> str:
    if not 1 <= to <= no:
        return f"FAIL: ROLLBACK step={to}: шаги этой задачи: 1..{no}"
    ids = [s["id"] for s in store.steps(sid) if s["assistant_turn_id"] > task["goal_turn_id"]]
    want = dict(before)                                        # `before`: the files before this reply; then back through what each step had found
    for path, h in store.conn.execute("SELECT path, sha256 FROM file_snapshots WHERE session_id=? AND step_id>=? ORDER BY step_id DESC", (sid, ids[to - 1])):
        want[path] = h
    now, back, lost = _files_now(ws), [], []
    for f in sorted(set(now) | set(want)):
        h = want.get(f)
        if now.get(f) == h or f == HUMAN:
            continue
        p, bad = blocks._safe_path(ws, f)
        if bad:
            continue
        if h is None:
            p.unlink(missing_ok=True)
        else:
            row = store.conn.execute("SELECT content FROM blobs WHERE sha256=?", (h,)).fetchone()
            if row is None:
                lost.append(f)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(zlib.decompress(row[0]))
        back.append(f)
    text = f"ROLLBACK OK: как до шага #{to}, файлов возвращено: {len(back)}" + (f" ({', '.join(back[:12])})" if back else "")
    return text + (f"\nWARN: не вернуть, слишком большие, копии нет: {', '.join(lost[:8])}" if lost else "")


# ---------------------------------------------------------------- what is known
def _stack(store, sid: str, task) -> list:
    return store.conn.execute("SELECT * FROM knowledge WHERE session_id=? AND task_id=? AND kind='gap' AND status='active' ORDER BY id", (sid, task["id"])).fetchall()


def _learn(store, sid: str, task, step_id: int, no: int, new: dict, files: dict) -> tuple[list, int, int]:
    """NEED, CLOSED, DEAD and FACT go into the tables: (lines for the answer, gaps opened or closed, gaps closed)."""
    say, news, closed = [], 0, 0
    add = lambda c, kind, key, text, path=None: c.execute("INSERT INTO knowledge(session_id, task_id, kind, key, summary, step_id, artifact_path, artifact_sha) VALUES (?,?,?,?,?,?,?,?)",
                                                         (sid, task["id"], kind, key, text, step_id, path, files.get(path) if path else None))
    stone = lambda c, event, text: c.execute("INSERT INTO milestones(session_id, task_id, step_id, event, summary) VALUES (?,?,?,?,?)", (sid, task["id"], step_id, event, text[:300]))
    with store.tx() as c:
        for kind, rows in (("closed", new["closed"]), ("dead", new["dead"])):
            for key, text in rows:
                stack = _stack(store, sid, task)
                hit = next((i for i, g in enumerate(stack) if g["key"] == key), None)
                if hit is None and kind == "closed":
                    say.append(f"PLAN WARN: открытого NEED {key} нет" + (f", открыты: {', '.join(g['key'] for g in stack)}" if stack else ""))
                    continue
                if hit is not None:                            # what was opened on the way to it goes with it
                    c.executemany("UPDATE knowledge SET status='closed' WHERE id=?", [(g["id"],) for g in stack[hit:]])
                    news, closed = news + 1, closed + (kind == "closed")
                    say.append("BACK TO: " + (f"NEED {stack[hit - 1]['key']}: {stack[hit - 1]['summary']}" if hit else "план и цель"))
                if kind == "dead":
                    add(c, "dead_end", key, text)
                stone(c, "gap_close" if kind == "closed" else "dead_end", f"{key}: {text}")
        for key, text in new["gaps"]:
            stack = _stack(store, sid, task)
            if any(g["key"] == key for g in stack):
                c.execute("UPDATE knowledge SET summary=? WHERE id=?", (text, next(g["id"] for g in stack if g["key"] == key)))
            elif len(stack) >= plan.DEPTH:
                say.append(f"PLAN WARN: NEED {key} не открыто, глубина уже {plan.DEPTH}. Закрой {stack[-1]['key']} или напиши DEAD.")
            else:
                seen = c.execute("SELECT 1 FROM knowledge WHERE session_id=? AND task_id=? AND kind='gap' AND key=?", (sid, task["id"], key)).fetchone()
                add(c, "gap", key, text)
                stone(c, "gap_open", f"{key}: {text}")
                news += seen is None                           # the same gap opened anew is not a step forward
        for path, text in new["facts"]:
            if path and path not in files:
                say.append(f"PLAN WARN: файла {path} нет, факт записан без файла.")
                path = ""
            if not c.execute("SELECT 1 FROM knowledge WHERE session_id=? AND task_id=? AND kind='fact' AND summary=? AND status='active'", (sid, task["id"], text)).fetchone():
                add(c, "fact", f"#{no}", text, path or None)
    return say, news, closed


def _known(store, sid: str, task, facts: int = 14) -> str:
    rows = store.conn.execute("SELECT * FROM knowledge WHERE session_id=? AND task_id=? ORDER BY id", (sid, task["id"])).fetchall()
    of = lambda kind, status="active": [r for r in rows if r["kind"] == kind and r["status"] == status]
    out, cut = [], lambda t, n=300: t if len(t) <= n else t[:n] + "…"
    if of("gap"):
        out.append("NEED (стек, работа идёт над последним):\n" + "\n".join(f"{'  ' * i}{g['key']}: {cut(g['summary'])}" for i, g in enumerate(of("gap"))))
    if of("dead_end"):
        out.append("DEAD (туда не ходить):\n" + "\n".join(f"- {r['key']}: {cut(r['summary'])}" for r in of("dead_end")[-10:]))
    if of("fact"):
        more = len(of("fact")) - facts
        out.append("FACTS:\n" + (f"(ещё {more} раньше)\n" if more > 0 else "") + "\n".join(f"- {'[' + r['artifact_path'] + '] ' if r['artifact_path'] else ''}{cut(r['summary'])}" for r in of("fact")[-facts:]))
    if of("fact", "stale"):
        out.append("STALE, файл с тех пор менялся, проверь заново: " + "; ".join(f"[{r['artifact_path']}] {cut(r['summary'], 80)}" for r in of("fact", "stale")[-6:]))
    return "\n".join(out)


def _mini(on):
    """The module of the other contract, if one is on."""
    return ops if "ops" in on else short if "short" in on else None


def _state(store, sid: str, task, st: dict) -> str:
    return "\n".join(x for x in (plan.view(st), _known(store, sid, task), f"ПОСЛЕДНЯЯ ПРОВЕРКА: {st['last_check']}" if st["last_check"] else "") if x)


# ---------------------------------------------------------------- one reply
def _track(store, sid: str, task) -> dict:
    from .engine import last_word
    row = store.trajectory(sid)
    st = json.loads(row["state"]) if row is not None else None
    if st is None or row["task_id"] != task["id"] or "plan" not in st:
        st = trajectory.new_state()
        st.update(word=last_word(store, sid), files={}, check=None, plan=plan.new_state())
        store.save_trajectory(sid, task["id"], st)
    elif last_word(store, sid) > st["word"]:
        trajectory.resumed(st)
        plan.resumed(st["plan"])
        st["word"] = last_word(store, sid)
    return st


def _read(ws: Path, b, room: int) -> str:
    rel = b.params.get("path", "")
    p, bad = blocks._safe_path(ws, rel)
    if bad or not p.is_file():
        return f"FAIL: READ: {bad or 'файла нет: ' + rel}"
    m = re.fullmatch(r"(\d+)(?:\s*[-:,]\s*(\d+)?)?", b.params.get("lines", "").strip()) if b.params.get("lines") else None
    if b.params.get("lines") and not m:
        return f"FAIL: READ path={rel}: lines={b.params['lines']!r}, а нужно lines=10-80"
    t = blocks._hxtools()
    with t._bytes(p) as f:
        total = t._count_lines(f)
        if b"\0" in f[:4096]:
            return f"READ path={rel}: двоичный файл, {len(f)} байт"
        a = max(1, int(m[1])) if m else 1
        z = int(m[2]) if m and m[2] else a if m and "-" not in b.params["lines"] else total
        pos, rows, n, size = t._line_start(f, a) if a <= total else None, [], a, 0
        while pos is not None and n <= min(z, total):
            e = f.find(b"\n", pos)
            e = len(f) if e == -1 else e
            line = f[pos:min(e, pos + room * 4)].decode("utf-8", "replace").rstrip("\r").removeprefix("\ufeff")
            row = f"{n:>6}| {line}"
            if size + len(row) + 1 > room:
                if not rows:
                    rows.append(row[:room] + "… (строка длиннее, дальше читай через RUN)")
                    n += 1
                break
            rows.append(row); size += len(row) + 1; n += 1; pos = e + 1
    if not rows:
        return f"READ path={rel}: строк всего {total}, с {a}-й читать нечего"
    rest = f"\n... дальше: lines={n}-{min(z, total)}" if n <= min(z, total) else ""
    return f"READ path={rel} строки {a}-{n - 1} из {total}\n" + "\n".join(rows) + rest


def _find(ws: Path, b, room: int) -> str:
    q, rel = b.params.get("query", ""), b.params.get("path", "")
    if not q:
        return "FAIL: FIND: нужен query=текст"
    p, bad = blocks._safe_path(ws, rel) if rel and rel != "." else (ws, None)
    if bad or not p.exists():
        return f"FAIL: FIND: {bad or 'нет такого пути: ' + rel}"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        hits = blocks._hxtools().grep(q, str(p), context=0, max_hits=50)
    names = [f for f in _files_now(ws) if (not rel or rel == "." or f.startswith(rel.replace("\\", "/").removeprefix("./").rstrip("/") + "/")) and (q.lower() in f.lower() or fnmatch.fnmatch(f.rsplit("/", 1)[-1].lower(), q.lower()))]
    named = f"файлы с таким именем: {', '.join(names[:20])}\n" if names else ""
    text = out.getvalue().replace(str(ws) + "/", "").replace(str(ws) + "\\", "").replace(str(ws), ".")
    return f"FIND query={q!r}{' path=' + rel if rel else ''}: совпадений в тексте {len(hits)}\n{named}" + clip_output(text.rstrip("\n"), room)


def handle(cfg, store, sid: str, reply: str, source: str) -> tuple:
    """(kind, observation, step id, exit code), as engine.Outcome takes them."""
    from .engine import at_limit, rejections_in_a_row, steps_since_goal
    task = store.task_at(sid)
    small = _mini(store.v3_try)
    found, outside = small.parse(reply) if small else parse(reply)
    done_line = any(x.strip() == "DONE" for x in outside.split("\n"))
    news_lines = [x for x in outside.split("\n") if NEWS.match(x)] if not small and not any(b.kind == "PLAN" for b in found) else []
    if news_lines:                                             # CLOSED id: ... written as a plain line, as the program itself seemed to ask for
        found.insert(0, blocks._Block("PLAN", {"head": ""}))
        found[0].body, found[0].closed = [x + "\n" for x in news_lines], True
    acts = [b for b in found if b.kind != "PLAN"]
    key = "\n\n".join(map(_text, acts))
    live = task is not None and task["status"] != "closed"
    track = _track(store, sid, task) if live else None
    refusal, stop = "", False
    if live and task["status"] == "open" and found:
        run_it, refusal, stop = trajectory.before(track, key, len(found))
        if run_it:
            refusal = ""
        elif refusal == trajectory.EXACT_REPEAT:
            refusal = _again(store, sid) + refusal
    elif live and task["status"] == "open" and not done_line and (small or "?" not in blocks_mode._TICKS.sub("", outside)):
        refusal, stop = trajectory.no_blocks(track)
        refusal = NO_BLOCKS if refusal == trajectory.NO_BLOCKS else refusal
    if track is not None:
        store.save_trajectory(sid, task["id"], track)
    if stop:
        store.add_turn(sid, "notice", f"{refusal}\nНе выполнено:\n{reply}", "harness")
        return ("limit", "[HARNESS]\n" + refusal)
    turn_id = store.add_turn(sid, "assistant", reply, source)
    if task is None:
        return ("talk",)
    if task["status"] == "closed":
        return ("done", "")
    ws = cfg.workspace(sid)
    if task["status"] == "reporting":
        if acts:
            store.set_task_status(task["id"], "open")
        else:
            text = "\n".join(x for x in outside.split("\n") if x.strip() != "DONE").strip()
            if text:
                _close(store, sid, task, ws, text)
                return ("done", "")
            refusal = blocks_mode.ASK_REPORT
    elif not found and not done_line and not refusal:
        return ("talk",)
    if refusal:
        msg = "[HARNESS]\n" + refusal
        store.add_turn(sid, "notice", "REJECTED: " + msg, "harness")
        return ("limit" if rejections_in_a_row(store, sid) >= cfg.max_rejections else "rejected", msg)
    if steps_since_goal(store, sid) >= cfg.max_steps:
        msg = f"[HARNESS]\nstep limit {cfg.max_steps} reached for this goal; waiting for the user."
        store.add_turn(sid, "notice", msg, "harness")
        return ("limit", msg)

    st = track["plan"]
    status = next((x.strip() for x in outside.split("\n") if x.strip()), "")
    step_id = store.add_step(sid, turn_id, "\n\n".join(map(_text, found)) or "DONE", status or " + ".join(dict.fromkeys(b.kind for b in found)))
    no, room, t0 = blocks_mode._step_no(store, sid, task), cfg.blocks_out_chars, time.monotonic()
    before = _files_now(ws)
    if any(b.kind not in ("READ", "FIND", "CHECK", "PLAN") for b in found):
        _keep(store, ws, before)
    n, outs, shown, box, saw = [0], [], [], {"check": None, "asked": False}, []          # saw: what the model's own looking brought

    def run(src: str, timeout: int | None = None, name: str = "") -> tuple[str, int]:
        n[0] += 1
        shutil.rmtree(ws / ".tmp" / "hxpage", ignore_errors=True)
        res = run_step(src, ws, cfg.home, cfg.step_python(sid), step_id, timeout_s=timeout or cfg.step_timeout_s, allow_pip=cfg.allow_pip, allow_gcc=cfg.allow_gcc, deny_ctypes=cfg.deny_ctypes, allow_browser=cfg.allow_browser,
                       browser=cfg.browser, script_name=name or f"step_{step_id:04d}_{n[0]}.py", protected=(HUMAN,))
        out = res.stdout + ("\n" if res.stdout and not res.stdout.endswith("\n") else "") + res.stderr
        if res.timed_out:
            out += f"\nTIMEOUT: остановлено через {timeout or cfg.step_timeout_s} с\n"
        return out, res.exit_code if not res.timed_out else (res.exit_code or 1)

    def run_block(src: str):
        out, code = run(src)
        saw.append(out)
        outs.append(out)
        return f"\0{len(outs) - 1}\0", code

    def render(path: str, js: str):
        out, code = run(f"from hxpage import probe\nr = probe({path!r}, js={js or None!r})\nraise SystemExit(1 if r['errors'] else 0)\n")
        saw.append(out)
        out = clip_output(out, max(7000, room))
        return out + ("" if not out or out.endswith("\n") else "\n"), code

    def check():
        """The user's check if there is one, else the model's; None: neither."""
        if box["check"] is None:
            name = next((x for x in (HUMAN, "check.py") if (ws / x).is_file()), None)
            if name is None:
                return None
            src = (ws / name).read_text(encoding="utf-8", errors="replace")
            out, code = run(src, cfg.browser_check_timeout_s if cfg.allow_browser else cfg.check_timeout_s, f"step_{step_id:04d}_{name}")
            m = re.findall(r"CHECK:\s*(\d+)\s*/\s*(\d+)", out) or re.findall(r"(\d+)\s+из\s+(\d+)", out)
            k, of = (int(m[-1][0]), int(m[-1][1])) if m and int(m[-1][1]) > 0 else (int(code == 0), 1)
            box["check"] = {"name": name, "ok": code == 0 and k >= of, "n": k, "m": of, "out": out.rstrip("\n"), "code": code}
        return box["check"]

    def score(r) -> str:
        return f"CHECK {'OK' if r['ok'] else 'FAIL'} ({r['n']}/{r['m']}) {r['name']}"

    session = Session(ws, run_block, render if cfg.allow_browser else None)
    failed, rolled, version, news, closed, planned = "", False, st["version"], 0, 0, None
    seen_facts = lambda: {"files": _files_now(ws), "out": "\n".join(saw), "check": box["check"], "read": lambda f: _content(ws, f)}
    for b in found:
        rel = b.params.get("path", "")
        if b.kind == "PLAN":
            if not b.closed:
                shown.append("PLAN FAIL: блок не закрыт строкой >>>. Пришли его целиком.")
            elif planned is not None:
                shown.append("PLAN FAIL: в ответе больше одного плана, взят первый.")
            else:
                planned = {}
                try:
                    planned = plan.parse("".join(b.body))
                    word = plan.accept(st, b.params.get("head", ""), planned, no, {"files": before, "out": "", "check": None, "read": lambda f: _content(ws, f)})
                except ValueError as e:
                    planned = {}
                    word = f"PLAN FAIL: {e}. " + (f"Действует прежний, v{version}." if version else "Плана пока нет.")
                if word:
                    shown.append(word)
            continue
        if b.kind == "OPS":
            def asked(_):
                box["asked"], box["check"] = True, None        # the files may have changed since the last one
                return check()
            batch = ops.Batch(ws, run, asked, lambda: _files_now(ws), HUMAN)
            shown.append(batch.do(b.body[0]))
            saw.append(shown[-1])
            continue
        if failed:
            shown.append(f"SKIPPED: {b.kind}{' path=' + rel if rel else ''}: до него не удался {failed}")
            continue
        draft = blocks._find_drafts(ws)
        if draft and b.kind not in ("CONT", "END", "DROP"):
            text = f"FAIL: черновик {draft[0]} не закончен ({blocks._load_draft(ws, draft[0])[2]} строк). Сначала CONT и END или DROP path={draft[0]}"
        elif b.kind not in KINDS:
            text = f"WARN: блока {b.kind} нет. Есть: {', '.join(k for k in KINDS if k != 'RENDER' or cfg.allow_browser)}"
        elif rel and rel.replace("\\", "/").removeprefix("./") == HUMAN and b.kind in WITH_PATH + ("CONT", "END"):
            text = f"FAIL: {HUMAN} дал человек, менять его нельзя. Свою проверку пиши в check.py"
        elif small and b.kind == "WRITE" and not b.closed:     # no drafts in the short contract
            text = f"FAIL: у блока [WRITE {rel}] нет закрывающей строки [/WRITE], файл не записан. Пришли блок целиком."
        elif b.kind == "READ":
            left = 3 * room - sum(len(x) for x in saw)         # the outputs of one reply share it, as with RUN
            text = _read(ws, b, min(room, left)) if left > 500 else f"SKIPPED: READ path={rel}: вывод этого ответа уже полон, попроси в следующем"
            saw.append(text)
        elif b.kind == "FIND":
            text = _find(ws, b, room); saw.append(text)
        elif b.kind == "CHECK":
            r = check()
            box["asked"] = True
            text = "CHECK FAIL: проверки ещё нет. Напиши check.py: assert и строка вывода CHECK: N/M." if r is None else score(r) + ("\n" + clip_output(r["out"], room) if r["out"] else "") + f"\n[exit {r['code']}]"
            if r is not None:
                saw.append(r["out"])
        elif b.kind == "ROLLBACK":
            to = b.params.get("step", "").lstrip("#")
            text = _rollback(store, sid, task, ws, int(to), no, before) if to.isdigit() else "FAIL: ROLLBACK: нужен step=номер шага"
            rolled, box["check"] = True, None
        else:
            text = session.one(b)
            box["check"] = None if b.kind != "RENDER" else box["check"]
        shown.append(text.rstrip("\n"))
        bad = text.startswith(("FAIL", "TRUNCATED")) or b.kind == "RUN" and not text.rstrip().endswith("[exit 0]")
        if bad and b.kind not in ("READ", "FIND", "CHECK", "RENDER"):
            failed = b.kind + (f" path={rel}" if rel else "")
    after = _files_now(ws)
    if small is ops:                                          # what the program itself puts there is no work of the model
        after = {f: h for f, h in after.items() if not ops.OWN.search(f)}
        before = {f: h for f, h in before.items() if not ops.OWN.search(f)}
    changed = [f for f in after if before.get(f) != after[f]] + [f for f in before if f not in after]
    if planned:
        words, news, closed = _learn(store, sid, task, step_id, no, planned, after)
        shown += words
    verified, report = False, ""
    gaps = _stack(store, sid, task)
    if done_line:
        if failed:
            shown.append(f"DONE не выполнен: не удался {failed}.")
        elif blocks._find_drafts(ws):
            shown.append(f"DONE BLOCKED: черновик {blocks._find_drafts(ws)[0]} не закончен.")
        elif gaps and "done" not in store.v3_try:
            shown.append(f"DONE BLOCKED: открыто NEED {gaps[-1]['key']}: {gaps[-1]['summary'][:120]}. Напиши отдельной строкой CLOSED {gaps[-1]['key']}: чем закрыто (или DEAD {gaps[-1]['key']}: почему нельзя), и следом DONE.")
        elif st["weak"]:
            shown.append("DONE BLOCKED: " + st["weak"])
        else:
            r = check()
            if r is None:
                shown.append("FAIL: check.py отсутствует, VERIFIED не выдан.")
            else:
                easy = r["name"] == "check.py" and "check.py" in changed and plan.weaker(st, _content(ws, "check.py"), r["m"])
                verified = r["ok"] and not easy
                shown.append("DONE BLOCKED: check.py в этом ответе стал слабее, чем был." if easy else score(r) + ("\n" + clip_output(r["out"], room) if r["out"] and not (verified and box["asked"]) else "") + ("\nVERIFIED" if verified else f"\n[exit {r['code']}]\nПроверка не прошла, VERIFIED не выдан." + (f" Открыто NEED {gaps[-1]['key']}: {gaps[-1]['summary'][:160]}" if gaps else "")))
                if verified and gaps:                          # only with "done" on trial: the goal is there, so nothing was missing after all
                    with store.tx() as c:
                        c.execute("UPDATE knowledge SET status='closed' WHERE session_id=? AND task_id=? AND kind='gap' AND status='active'", (sid, task["id"]))
                    gaps = []
    elif changed and small is not ops:
        r = check()                                            # the goal is measured after every change
        if r is not None and not box["asked"]:
            rows = [x.strip() for x in r["out"].split("\n") if x.strip() and not x.startswith("CHECK:")]
            at = next((i for i, x in enumerate(rows) if x.startswith("Traceback")), len(rows))
            rows = rows[:at][-4:] + (rows[-1:] if at < len(rows) else [])        # its own words and the error, without the traceback
            shown.append(score(r) + (": " + "; ".join(x[:200] for x in rows) if rows and not r["ok"] else ""))
    named = [int(x) for x in dict.fromkeys(re.findall(r"(?m)^\W*(?:STEP|ШАГ)\s+(\d+)", outside))] if "steps" not in store.v3_try else []
    sha_now = _ws_sha(after)
    if not st["shas"]:
        st["shas"][_ws_sha(before)] = no - 1
    trajectory.after(track, no, key, bool(changed) and sha_now not in st["shas"], bool(failed), done_line)
    track["no_change"] = track["no_progress"] = 0
    was_best = st["best"]
    src = _content(ws, "check.py") if "check.py" in after else None
    notes, halt, moved = plan.judge(st, no, named=named, version_before=version, facts=seen_facts() | {"files": after}, ws_sha=sha_now, changed=changed, rolled=rolled, out="\n".join(saw), code=key,
                                    news=news, closed=closed, check_src=src, done=verified, gap=f"{gaps[-1]['key']}: {gaps[-1]['summary'][:160]}" if gaps else "")
    if small is ops:
        notes = [x for x in notes if "Останавливаюсь" in x]
    if halt:
        track["stopped"], track["stop_reason"] = True, "plan"
    cut = [x + ("" if not x or x.endswith("\n") else "\n") for x in trajectory.clip(outs, room, 3 * room)]
    text = re.sub("\0(\\d+)\0", lambda m: cut[int(m.group(1))], "\n".join(x for x in shown if x))
    report = "\n".join(outside.split("\n")[max(i for i, x in enumerate(outside.split("\n")) if x.strip() == "DONE") + 1:]).strip() if verified else ""
    report = "" if report.startswith("[HARNESS]") else report
    report = report or ("Готово." if verified and small else "")          # the short contract asks for no report
    obs = f"[HARNESS] шаг {no}\n" + "\n".join(x for x in [text] + notes if x) + (f"\n{blocks_mode.ASK_REPORT}\nФайлы в папке: {blocks_mode._files(ws)}" if verified and not report else "")
    _record(store, sid, task, step_id, no, ws, before, after, changed, box["check"], st, was_best, sha_now, "\n".join(saw), moved, version)
    store.save_trajectory(sid, task["id"], track)
    obs_id = store.add_turn(sid, "observation", obs, "harness")
    store.finish_step(step_id, 1 if failed else 0, obs_id, int((time.monotonic() - t0) * 1000))
    if verified and report:
        _close(store, sid, task, ws, report)
        return ("done", obs, step_id, 0)
    if verified:
        store.set_task_status(task["id"], "reporting")
    return ("limit" if not verified and (halt or at_limit(cfg, store, sid)) else "ran", obs, step_id, 1 if failed else 0)


def _content(ws: Path, rel: str) -> str:
    p, bad = blocks._safe_path(ws, rel)
    try:
        return "" if bad or p.stat().st_size > 32 << 20 else p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _again(store, sid: str) -> str:
    s = store.steps(sid)[-1:]
    old = store.conn.execute("SELECT content FROM turns WHERE id=?", (s[0]["observation_turn_id"],)).fetchone() if s and s[0]["observation_turn_id"] else None
    return re.sub(r"\A\[HARNESS\][^\n]*\n", "", old[0]) + "\n" if old else ""


def _record(store, sid, task, step_id, no, ws, before, after, changed, r, st, was_best, sha_now, out, moved, version) -> None:
    """What the step has done, into the tables."""
    from .store import sha
    mine, status = plan.goal_files(st), "unknown" if r is None else "pass" if r["ok"] else "fail"
    stone = lambda c, event, text: c.execute("INSERT INTO milestones(session_id, task_id, step_id, event, summary) VALUES (?,?,?,?,?)", (sid, task["id"], step_id, event, text))
    with store.tx() as c:
        for f in changed:
            c.execute("INSERT OR IGNORE INTO file_snapshots(session_id, step_id, path, sha256) VALUES (?,?,?,?)", (sid, step_id, f, before.get(f)))
            if f not in after:
                c.execute("DELETE FROM artifacts WHERE session_id=? AND path=?", (sid, f))
                continue
            if f not in before:
                stone(c, "artifact_new", f"#{no}: {f}")
            role = "check" if f in plan.CHECKS else "target" if f in mine else "work"
            lines = _content(ws, f).count("\n")
            c.execute("INSERT INTO artifacts(session_id, path, role, sha256, lines, last_step_id, check_status) VALUES (?,?,?,?,?,?,?) ON CONFLICT(session_id, path) DO UPDATE SET "
                      "role=excluded.role, sha256=excluded.sha256, lines=excluded.lines, last_step_id=excluded.last_step_id, check_status=excluded.check_status", (sid, f, role, after[f], lines, no, status))
        if changed:
            marks = ",".join("?" * len(changed[:500]))
            for k in c.execute(f"SELECT id, artifact_path, artifact_sha FROM knowledge WHERE session_id=? AND status='active' AND kind='fact' AND artifact_path IN ({marks})", (sid, *changed[:500])).fetchall():
                if after.get(k["artifact_path"]) != k["artifact_sha"]:
                    c.execute("UPDATE knowledge SET status='stale' WHERE id=?", (k["id"],))
        if st["best"] > was_best and r:
            stone(c, "check_progress", f"#{no}: CHECK {r['n']}/{r['m']}")
        if st["version"] > version:
            stone(c, "plan", f"#{no}: план v{st['version']}" + (f", причина: {st['why']}" if st["why"] else ""))
        c.execute("UPDATE steps SET workspace_sha=?, stdout_sha=?, had_progress=? WHERE id=?", (sha_now, sha(out)[:16] if out.strip() else "", int(moved), step_id))


def _close(store, sid: str, task, ws: Path, report: str) -> None:
    blocks_mode._close(store, sid, task, ws, report)
    with contextlib.suppress(OSError):                         # the next task gets a check of its own from the user, too
        (ws / HUMAN).replace(ws / f"check_task{task['num']:04d}_user.py")


# ---------------------------------------------------------------- what the model is shown
def messages(store, sid: str, ws: Path, high: int, browser: bool = False, note: str = "", out_chars: int = blocks_mode.OUT_CHARS, thoughts: bool = False) -> tuple[list[dict], int, int]:
    """As blocks_mode.messages: the history only grows and keeps the provider's cache; what changes at every step stands at the very end."""
    from .context import est_tokens
    out, first, task = [{"role": "system", "content": contract(browser, note, out_chars, store.v3_try)}], 0, store.task_at(sid)
    if task is None:
        out.append({"role": "user", "content": "ЗАДАЧИ ПОКА НЕТ. Поздоровайся одной фразой, спроси задачу и жди."})
        return out, sum(est_tokens(m["content"]) for m in out), 0
    st = _track(store, sid, task)["plan"] if task["status"] != "closed" else None
    goal, body = _talked(store, sid, task)
    size = [est_tokens(t["content"]) + (est_tokens(t["thought"]) if thoughts else 0) for t in body]
    for i in range(len(body)):
        if sum(size[first:i + 1]) > high:
            starts = [j for j in range(first + 1, i + 1) if body[j]["role"] == "assistant"]
            first = next((j for j in starts if sum(size[j:i + 1]) <= high // 2), starts[-1] if starts else first)
    small = _mini(store.v3_try)
    head = f"Задача: {goal}" if small else f"ЗАДАЧА {task['num']}:\n{goal}"
    old = blocks_mode._briefs(blocks_mode._pairs(body[:first]), high // 8) if first else ""
    out.append({"role": "user", "content": head + (f"\n\nРАНЬШЕ (коротко: что ты запускал и как начинался ответ):\n{old}" if old else "")})
    for t in body[first:]:
        role, text = "assistant" if t["role"] == "assistant" else "user", t["content"].removeprefix("REJECTED: ").strip() or "(пусто)"
        text = small.show(text) if small and role == "user" else text
        if out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
        if thoughts and role == "assistant" and t["thought"]:
            out[-1]["reasoning"] = "\n\n".join(x for x in (out[-1].get("reasoning"), t["thought"]) if x)
    if out[-1]["role"] == "assistant":
        out.append({"role": "user", "content": "Продолжай: следующий ответ."})
    state = _state(store, sid, task, st) if st is not None and body and not small else ""
    out[-1]["content"] += (f"\n\n[STATE]\n{state}" if state else "") + ("\n\nРАБОЧАЯ ПАПКА: " + blocks_mode._files(ws) if first or not body else "")
    return out, sum(est_tokens(m["content"]) + est_tokens(m.get("reasoning") or "") for m in out), first


def _talked(store, sid: str, task) -> tuple[str, list]:
    turns = [t for t in store.turns(sid) if t["id"] >= task["goal_turn_id"]]
    goal = [t for t in turns if t["role"] in ("goal", "goal_edit")][-1]["content"].strip()
    return goal, [t for t in turns if t["role"] in ("assistant", "observation", "user") or (t["role"] == "notice" and t["content"].startswith("REJECTED"))]


def pack(store, sid: str, ws: Path, budget_tokens: int, browser: bool = False, out_chars: int = blocks_mode.OUT_CHARS) -> str:
    """The text for a new chat: the tables first (what there is, what is known, what moved the goal, the last failure), then as much of the talk as the window holds, then
    the order to jump. Without the talk a model that never wrote a fact would begin from nothing."""
    from .context import est_tokens
    parts = [f"[HARNESS RESUME PACK] {sid}", contract(browser, "", out_chars, store.v3_try)]
    task = store.task_at(sid)
    if task is None:
        return "\n\n".join(parts + ["РАБОЧАЯ ПАПКА: " + blocks_mode._files(ws), "ЗАДАЧИ ПОКА НЕТ. Поздоровайся одной фразой, спроси задачу и жди. Следующее сообщение человека и будет задачей: отвечай на него уже блоками."])
    goal, body = _talked(store, sid, task)
    said = [" ".join(t["content"].split()) for t in body if t["role"] == "user" and t["content"].strip().rstrip(".!").lower() not in ("продолжай", "continue", "/help")]
    parts.append(f"ЗАДАЧА {task['num']}:\n{goal}" + ("\nЧЕЛОВЕК ДОБАВИЛ ПО ХОДУ:\n" + "\n".join("- " + x for x in said) if said else ""))
    parts.append("РАБОЧАЯ ПАПКА: " + blocks_mode._files(ws))
    if task["status"] == "closed":
        return "\n\n".join(parts + ["Эта задача закрыта. Спроси следующую и жди."])
    st, no = _track(store, sid, task)["plan"], blocks_mode._step_no(store, sid, task)
    if body:
        made = store.conn.execute("SELECT * FROM artifacts WHERE session_id=? ORDER BY last_step_id DESC LIMIT 30", (sid,)).fetchall()
        if made:
            word = {"target": "цель", "check": "проверка", "work": "рабочий"}
            parts.append("СДЕЛАНО ИЛИ ИЗМЕНЕНО:\n" + "\n".join(f"- {a['path']}: {a['lines']} строк, {word[a['role']]}, шаг #{a['last_step_id']}" for a in made))
        state = _state(store, sid, task, st)
        parts += [state] if state else []
        stones = store.conn.execute("SELECT summary, event FROM milestones WHERE session_id=? AND task_id=? AND event IN ('check_progress','gap_close','dead_end','plan') ORDER BY id DESC LIMIT 6", (sid, task["id"])).fetchall()
        if stones:
            parts.append("КАК ШЛО К ЦЕЛИ: " + " -> ".join(s["summary"][:140] for s in reversed(stones)))
        if st["fail"]:
            parts.append("ПОСЛЕДНЯЯ НЕУДАЧНАЯ ПРОВЕРКА ДОСЛОВНО:\n" + st["fail"])
        parts += blocks_mode.talk(body, budget_tokens * 2 // 3 - sum(est_tokens(x) for x in parts), budget_tokens)
    if task["status"] == "reporting":
        parts.append(blocks_mode.ASK_REPORT)
    elif not body:
        parts.append("Начинай: первый ответ.")
    else:
        gaps = _stack(store, sid, task)
        step = next((f"шаг {n} плана: {s['text']}" for n, s in enumerate(st["steps"], 1) if s["state"] != "ok"), "")
        focus = f"NEED {gaps[-1]['key']}: {gaps[-1]['summary']}" if gaps else step or (f"цель: {st['goal']}" if st["goal"] else "цель задачи")
        parts.append(f"[RESUME-JUMP] Позади {no} шагов. Фокус: {focus}. Заново ничего не читай: сразу прыжок. Поправь файл цели из того, что уже известно, или измерь CHECK.")
    return "\n\n".join(parts)
