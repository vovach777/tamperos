"""ТВП-раннер v0.6.1 для ТамперОС.

Отличие от runner_v061.py только в таймауте слота: вместо жёсткого signal.setitimer
таймер подключаемый (set_timer). На CPython по умолчанию стоит тот же setitimer,
поэтому поведение совпадает с v0.6.1 байт в байт. В Pyodide сигналов нет: хост
(worker.js) ставит свои start/stop, а таймаут делает главный поток браузера:
terminate() воркера (по умолчанию) или прерывание через interrupt buffer (опция).
Прерывание приходит в Python как KeyboardInterrupt и считается таймаутом слота.

С ТамперОС 0.4.1 (решение Владимира): `!def async имя(...)` и `await` в слотах. Ядро раннера — корутина
run_doc_async: слот компилируется с PyCF_ALLOW_TOP_LEVEL_AWAIT и, если в нём есть await, ожидается.
run_doc — прежняя синхронная обёртка: документ без await проходит её за один шаг корутины, поэтому
на CPython вывод тот же, что у v0.6.1. В браузере воркер ждёт run_doc_async (промисы браузера, js.fetch).
"""
import ast, re, signal, sys

_TLA = getattr(ast, 'PyCF_ALLOW_TOP_LEVEL_AWAIT', 0x2000)
_CO_COROUTINE = 0x80

async def _ev(code_obj, ns):
    # eval слота; если в нём был await верхнего уровня, eval вернул корутину — ждём её
    r = eval(code_obj, ns)
    if code_obj.co_flags & _CO_COROUTINE:
        r = await r
    # слот вернул корутину или промис (async !def вызван без await) — ждём его тоже (ТамперОС 0.4.3)
    while hasattr(r, "__await__") and not isinstance(r, type):
        r = await r
    return r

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
SAN_RE = re.compile(r"\W")          # буквы любые: таблица «данные» даёт prep__данные__1 (решение Владимира 31.12.2026)
PREP_RE = re.compile(r"^prep(\d+$|__)")

class SlotTimeout(Exception):
    pass

async def _run_code(code, ns, timeout):
    timer = _TIMER
    if timer is None:
        return await _run_body(code, ns, timeout)
    timer[0](timeout)
    expired = False
    try:
        res = await _run_body(code, ns, timeout)
    except KeyboardInterrupt:
        res = (None, f"⏱ timeout >{timeout}s")
    finally:
        expired = timer[1]()
    # stop() может сказать «срок вышел», если слот застрял в C-вызове (time.sleep),
    # который прерывание не берёт: тогда слот всё равно таймаут, как с setitimer.
    if expired is True:
        return None, f"⏱ timeout >{timeout}s"
    return res

async def _run_body(code, ns, timeout):
    try:
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return None, f"💥 SyntaxError: {e.msg}"
        if len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr):
            try:
                val = await _ev(compile(ast.Expression(tree.body[0].value), "<slot>", "eval", flags=_TLA), ns)
                return val, None
            except SlotTimeout:
                raise
            except Exception as e:
                return None, f"💥 {type(e).__name__}: {e}"
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            pre = ast.Module(body=tree.body[:-1], type_ignores=[])
            try:
                await _ev(compile(pre, "<slot>", "exec", flags=_TLA), ns)
                val = await _ev(compile(ast.Expression(tree.body[-1].value), "<slot>", "eval", flags=_TLA), ns)
                return val, None
            except SlotTimeout:
                raise
            except Exception as e:
                return None, f"💥 {type(e).__name__}: {e}"
        try:
            await _ev(compile(tree, "<slot>", "exec", flags=_TLA), ns)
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

def _quote(line, q):
    """Тройная кавычка, открытая после этой строки кода, или "". q — открытая до неё"""
    i = 0
    while i < len(line):
        if q:
            if line[i] == "\\": i += 2
            elif line.startswith(q, i): i += 3; q = ""
            else: i += 1
        elif line[i] == "#": break
        elif line[i:i + 3] in ("\'\'\'", '"""'): q = line[i:i + 3]; i += 3
        elif line[i] in "'\"":
            c = line[i]; i += 1
            while i < len(line) and line[i] != c: i += 2 if line[i] == "\\" else 1
            i += 1
        else: i += 1
    return q

def _body(lines, i):
    """Где кончается тело !def, которое начинается со строки i. Внутри тройных кавычек пустая строка и строка без отступа его не кончают
    (решение Владимира 02.01.2027: так пишут текст файла); кавычка, которую так и не закрыли, ничего не меняет."""
    while i < len(lines) and lines[i].startswith((" ", "\t")) and lines[i].strip():
        q, j = _quote(lines[i], ""), i + 1
        while q and j < len(lines):
            q = _quote(lines[j], q); j += 1
        i = i + 1 if q else j
    return i

def parse_doc(text):
    items, i = [], 0
    lines = text.split("\n")
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|"):
            if re.match(r"^\|[\s\-:|]*\|$", s):
                i += 1; continue
            # ТамперОС 0.4.3 (решение Владимира, вариант А): \| внутри ячейки — литерал |; голый |, разрезавший
            # слот в обратных кавычках, — громкая ошибка разбора (раньше слот молча пропадал).
            cells = [c.strip().replace("\x00", "|") for c in s.strip().replace("\\|", "\x00").strip("|").split("|")]
            slot = None
            for c in cells:
                if c.startswith("`!") and c.endswith("`") and len(c) > 2:
                    slot = c[1:-1]
                    break
                if c.startswith("`!") and c.count("`") % 2 == 1:
                    items.append(("error", f"строка {i + 1} документа: слот разрезан символом | — внутри слота пиши \\|"))
                    break
            if slot is not None:
                items.append(("slot", slot))
            i += 1
            continue
        if s.startswith("!def"):
            header = s[4:].strip()
            i2 = _body(lines, i + 1)
            body = lines[i + 1:i2]
            items.append(("def", header, body))
            # Пустая строка кончает тело. Если дальше снова код с отступом, это продолжение функции, которое раньше
            # молча пропадало (решение Владимира 31.12.2026): громкая ошибка разбора, как у голого |.
            j = i2
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j > i2 and j < len(lines) and lines[j].startswith((" ", "\t")) and not lines[j].strip().startswith(("|", "!def", "!init:", "!table:")):
                items.append(("error", f"строка {i2 + 1} документа: пустая строка внутри !def {header} обрывает функцию, дальше осталось {lines[j].strip()[:60]!r} — убери пустые строки из тела"))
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
    # tos4 (машина vos.js): документ с await — под asyncio.run, если цикла событий ещё нет; остальные, как раньше,
    # за один шаг корутины (сроки слотов и вывод те же)
    if "await" in doc_text:
        try:
            import asyncio
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(run_doc_async(doc_text, persistent_journal))
        except ImportError:
            pass
    co = run_doc_async(doc_text, persistent_journal)
    try:
        co.send(None)
    except StopIteration as e:
        return e.value
    co.close()
    raise RuntimeError("в документе await, который ждёт по-настоящему: такой документ выполняет только машина ТамперОС в браузере")

async def run_doc_async(doc_text, persistent_journal=None):
    items = parse_doc(doc_text)
    errs = [it[1] for it in items if it[0] == "error"]
    if errs:
        return f"💥 разбор: {errs[0]}" + (f" (и ещё {len(errs) - 1})" if len(errs) > 1 else "") + "\n📊 total: 0/0\n(прогон не начат)", [], {}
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
    if sys.platform == "emscripten":          # в браузере слоты видят js (await js.fetch(url) и т.п.)
        import js
        helpers["js"] = js
    # ТамперОС 0.4.3: !def исполняются в общем неймспейсе документа — видят js, raises, друг друга,
    # переменные !init и journal (в v0.6.1 у каждой !def был пустой свой ns).
    shared = dict(helpers)
    shared.update(init_all)
    shared["journal"] = journal
    for it in items:
        if it[0] == "def":
            hdr = it[1]
            is_async = hdr.startswith("async ")
            if is_async:
                hdr = hdr[6:].strip()
            src = ("async def " if is_async else "def ") + hdr + ":\n" + "\n".join(it[2])
            exec(src, shared)
            helpers[hdr.split("(")[0].strip()] = shared[hdr.split("(")[0].strip()]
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
        val, err = await _run_code(code, table_ns, timeout)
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
