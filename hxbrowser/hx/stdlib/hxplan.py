"""Task graph for the harness: declare what "done" means, the harness checks it.

The harness, not you, decides when the task is done. Declare the task as nodes, each with a check:
a small read-only function that returns True (or passes its asserts) when that part is really done. After every step the
harness runs every check itself and writes pass/fail into its own DB; when all nodes pass it asks you
for the report step. A small task: do the work, declare the node and write a short report to
report_path() in one script; if the checks pass, the task closes at once.

    from hxplan import node, cancel, show
    def check_impl():
        import fizz                                 # imports go inside: the check runs on its own, after your step
        assert fizz.fizz(15) == "FizzBuzz"
    node("impl", "fizz.py has fizz(n)", check=check_impl)
    node("out", "out.txt holds 100 lines", deps=["impl"],
         check="print('OK' if len(open('out.txt').read().split()) == 100 else 'NO')")
    show()                                          # the graph as the harness last saw it

Rules for a check: read-only (it may not write files in the workspace; ./.tmp is allowed), no pip,
finishes in a few seconds. A string of code instead of a function must print exactly OK as its last line on success. Use `import fizz` or read
files; it runs in the workspace directory with the same sandbox as your steps.
Declaring an existing key again replaces its title/check and resets it to pending.
Nodes are never deleted: cancel(key, reason) marks one cancelled, and that is shown in the report.
"""
import ast
import inspect
import json
import os
import textwrap

__all__ = ["node", "cancel", "show", "report_path"]

_PLAN = os.path.join(".hx", "plan.jsonl")
_STATE = os.path.join(".hx", "plan_state.json")


def _emit(rec: dict) -> None:
    os.makedirs(".hx", exist_ok=True)
    with open(_PLAN, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# A check given as a function: True passes, False fails; without a result it passes if it printed OK last, or if it has
# asserts and printed nothing. A function that just forgot to return is a fail.
_CALL = """
import contextlib as _c, io as _i
_b = _i.StringIO()
with _c.redirect_stdout(_b):
    _r = {name}()
_t = _b.getvalue()
print(_t, end="" if _t.endswith("\\n") or not _t else "\\n")
if _r is True or (_r is None and not _t.strip() and {asserts}):
    print("OK")
elif _r is not None:
    print("NO: {name}() returned", repr(_r)[:200])
elif not _t.strip():
    print("NO: {name}() returned nothing: return True/False or use assert")
"""


def _source(check) -> str:
    """Text of a check: a string as it is, a function as its source plus a call."""
    if not callable(check):
        return str(check)
    try:
        src = textwrap.dedent(inspect.getsource(check))
        fn = ast.parse(src).body[0]
    except (OSError, TypeError, SyntaxError, IndexError):
        fn = None
    if not isinstance(fn, ast.FunctionDef):
        raise ValueError("check: give a plain def function (no lambda) or a string of code")
    return src.rstrip() + "\n" + _CALL.format(name=fn.name, asserts=any(isinstance(x, ast.Assert) for x in ast.walk(fn)))


def node(key: str, title: str, check, deps=()) -> None:
    """Declare (or redeclare) node `key` with a check that prints OK when the node is done."""
    check = _source(check)
    try:
        compile(check, f"check_{key}", "exec")
    except SyntaxError as e:
        raise SyntaxError(f"node {key} NOT declared, its check does not parse: {e.msg}, line {e.lineno}: {(e.text or '').strip()[:200]}\n"
                          "Easier: write the check as a function above and pass it: check=my_check") from None
    _emit({"op": "node", "key": str(key), "title": str(title), "check": check, "deps": [str(d) for d in deps]})
    print(f"[hxplan] node {key} declared; the harness checks it after this step")


def cancel(key: str, reason: str) -> None:
    """Mark node `key` cancelled (it stays in the graph and in the report, with the reason)."""
    _emit({"op": "cancel", "key": str(key), "reason": str(reason)})
    print(f"[hxplan] node {key}: cancel requested")


def report_path() -> str:
    """Where the report of the current task goes (reports/task-NNNN-<slug>-done-report.md)."""
    with open(_STATE, encoding="utf-8") as f:
        return json.load(f)["report"]


def show() -> None:
    """Print the graph with the statuses the harness wrote after the previous step."""
    try:
        with open(_STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        print("[hxplan] no graph yet")
        return
    print(f"task-{st['num']:04d} [{st['status']}] {st['title']}  (report: {st.get('report')})")
    for n in st["nodes"]:
        deps = f" (after {', '.join(n['deps'])})" if n["deps"] else ""
        print(f"  {n['key']}: {n['status']}{deps} — {n['title']}")
        if n["status"] == "fail" and n.get("last_output"):
            print("    " + n["last_output"].replace("\n", "\n    "))
