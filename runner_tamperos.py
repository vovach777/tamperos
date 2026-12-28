"""ТВП-раннер v0.6.1 для ТамперОС.

Отличие от runner_v061.py только в таймауте слота: вместо жёсткого signal.setitimer
таймер подключаемый (set_timer). На CPython по умолчанию стоит тот же setitimer,
поэтому поведение совпадает с v0.6.1 байт в байт. В Pyodide сигналов нет: хост
(worker.js) ставит свои start/stop, а таймаут делает главный поток браузера:
terminate() воркера (по умолчанию) или прерывание через interrupt buffer (опция).
Прерывание приходит в Python как KeyboardInterrupt и считается таймаутом слота.
"""
import ast, re, signal, sys

def _sig_start(timeout):
    def handler(sig, frm):
        raise SlotTimeout()
    _sig_start.old = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, float(timeout))

def _sig_stop():
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, _sig_start.old)

_TIMER = None if sys.platform == "emscripten" else (_sig_start, _sig_stop)
_SLOT_INFO = {"table": None, "n": 0}

def set_timer(start, stop):
    """start(timeout_seconds) и stop() -> True, если срок слота вышел; None — без таймаута."""
    global _TIMER
    _TIMER = None if start is None else (start, stop)

DEFAULT_TIMEOUT = 10
SAN_RE = re.compile(r"[^a-zA-Z0-9_]")
PREP_RE = re.compile(r"^prep(\d+$|__)")

class SlotTimeout(Exception):
    pass

def _run_code(code, ns, timeout):
    timer = _TIMER
    if timer is None:
        return _run_body(code, ns, timeout)
    timer[0](timeout)
    expired = False
    try:
        res = _run_body(code, ns, timeout)
    except KeyboardInterrupt:
        res = (None, f"⏱ timeout >{timeout}s")
    finally:
        expired = timer[1]()
    # stop() может сказать «срок вышел», если слот застрял в C-вызове (time.sleep),
    # который прерывание не берёт: тогда слот всё равно таймаут, как с setitimer.
    if expired is True:
        return None, f"⏱ timeout >{timeout}s"
    return res

def _run_body(code, ns, timeout):
    try:
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return None, f"💥 SyntaxError: {e.msg}"
        if len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr):
            try:
                val = eval(compile(ast.Expression(tree.body[0].value), "<slot>", "eval"), ns)
                return val, None
            except SlotTimeout:
                raise
            except Exception as e:
                return None, f"💥 {type(e).__name__}: {e}"
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            pre = ast.Module(body=tree.body[:-1], type_ignores=[])
            try:
                exec(compile(pre, "<slot>", "exec"), ns)
                val = eval(compile(ast.Expression(tree.body[-1].value), "<slot>", "eval"), ns)
                return val, None
            except SlotTimeout:
                raise
            except Exception as e:
                return None, f"💥 {type(e).__name__}: {e}"
        try:
            exec(compile(tree, "<slot>", "exec"), ns)
            return None, None
        except SlotTimeout:
            raise
        except Exception as e:
            return None, f"💥 {type(e).__name__}: {e}"
    except SlotTimeout:
        return None, f"⏱ timeout >{timeout}s"

def parse_init(s):
    out = {}
    for part in s.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if v.lower() == "true": out[k] = True
        elif v.lower() == "false": out[k] = False
        else:
            try: out[k] = int(v)
            except ValueError:
                try: out[k] = float(v)
                except ValueError:
                    out[k] = v.strip("'\"")
    return out

def parse_doc(text):
    items, i = [], 0
    lines = text.split("\n")
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|"):
            if re.match(r"^\|[\s\-:|]*\|$", s):
                i += 1; continue
            cells = [c.strip() for c in s.strip().strip("|").split("|")]
            slot = None
            for c in cells:
                if c.startswith("`!") and c.endswith("`"):
                    slot = c[1:-1]
                    break
            if slot is not None:
                items.append(("slot", slot))
            i += 1
            continue
        if s.startswith("!def"):
            header = s[4:].strip()
            body, i2 = [], i + 1
            while i2 < len(lines) and lines[i2].startswith((" ", "\t")) and lines[i2].strip():
                body.append(lines[i2])
                i2 += 1
            items.append(("def", header, body))
            i = i2
            continue
        if s.startswith("!init:"):
            items.append(("init", s[6:].strip())); i += 1; continue
        if s.startswith("!table:"):
            items.append(("table", s[7:].strip())); i += 1; continue
        i += 1
    return items

def _fmt(val):
    return "∅" if val is None else repr(val).replace("|", "\\|")

def run_doc(doc_text, persistent_journal=None):
    items = parse_doc(doc_text)
    init_all = {}
    seen_body = False
    for it in items:
        if it[0] in ("slot", "table"):
            seen_body = True
        elif it[0] == "init":
            if seen_body:
                return _init_error("!init после первой таблицы/слота запрещён (v0.6.1)"), [], {}
            parsed = parse_init(it[1])
            for k in parsed:
                if PREP_RE.match(k):
                    return _init_error(f"имя {k!r} в !init запрещено: коллизия с prep-биндингами (аксиома 9)"), [], {}
                if not k.isidentifier():
                    return _init_error(f"имя {k!r} в !init не идентификатор"), [], {}
            init_all.update(parsed)
    fresh = init_all.get("fresh", True)
    strict = init_all.get("strict", True)
    timeout = init_all.get("TIMEOUT", DEFAULT_TIMEOUT)
    journal = {} if fresh else (persistent_journal if persistent_journal is not None else {})
    helpers = {"raises": lambda fn: _raises(fn)}
    for it in items:
        if it[0] == "def":
            src = "def " + it[1] + ":\n" + "\n".join(it[2])
            ns = {}
            exec(src, ns)
            helpers[it[1].split("(")[0].strip()] = ns[it[1].split("(")[0].strip()]
    base = dict(helpers)
    for k, v in init_all.items():
        base[k] = v
    base["journal"] = journal
    base["TIMEOUT"] = timeout
    base["strict"] = strict
    base["fresh"] = fresh
    cur_name, cur_san, counter, table_ns = None, "", 0, None
    results = []
    tables_summary = {}
    order = []
    aborted = False
    for it in items:
        if aborted:
            break
        if it[0] == "table":
            cur_name = it[1]
            cur_san = SAN_RE.sub("_", cur_name)
            counter = 0
            table_ns = dict(base)
            if cur_name not in order:
                order.append(cur_name); tables_summary[cur_name] = [0, 0, []]
            continue
        if it[0] != "slot":
            continue
        if table_ns is None:
            cur_name = cur_name or "default"
            cur_san = SAN_RE.sub("_", cur_name)
            table_ns = dict(base)
            if cur_name not in order:
                order.append(cur_name); tables_summary[cur_name] = [0, 0, []]
        is_assert = it[1].startswith("!?")
        code = it[1][2:] if is_assert else it[1][1:]
        code = "\n".join(l.strip() for l in code.replace(";;", "\n").split("\n"))
        tables_summary[cur_name][1] += 1
        n = len(results) + 1
        _SLOT_INFO["table"], _SLOT_INFO["n"] = cur_name, n
        val, err = _run_code(code, table_ns, timeout)
        if err is not None:
            results.append((cur_name, n, it[1], err, False, err))
            kind = err[2:].split(":")[0].strip() if err.startswith("💥") else err
            tables_summary[cur_name][2].append(f"строка {n} ({kind})")
            if strict:
                aborted = True
            continue
        if is_assert:
            if val is True:
                results.append((cur_name, n, it[1], "True", True, None))
                tables_summary[cur_name][0] += 1
            else:
                results.append((cur_name, n, it[1], repr(val), False, "assert False"))
                tables_summary[cur_name][2].append(f"строка {n} (assert False)")
                if strict:
                    aborted = True
        else:
            counter += 1
            bind = f"prep__{cur_san}__{counter}"
            table_ns[bind] = val
            results.append((cur_name, n, it[1], _fmt(val) + f" → {bind}", True, None))
            tables_summary[cur_name][0] += 1
    out = []
    total_p = total_t = 0
    for t in order:
        p, tot, fails = tables_summary[t]
        total_p += p; total_t += tot
        line = f"📊 [{t}] passed {p}/{tot}"
        if fails:
            line += f"; failures: {', '.join(fails)}"
        out.append(line)
    out.append(f"📊 total: {total_p}/{total_t}")
    if aborted:
        out.append("(прогон прерван: strict=true, первый провал)")
    return "\n".join(out), results, journal

def _init_error(msg):
    return f"💥 init: {msg}\n📊 total: 0/0\n(прогон не начат)"

def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True
