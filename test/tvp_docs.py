#!/usr/bin/env python3
"""Выполняет каждый пример ```tvp из docs/TVP.md и сверяет с блоком ```out под ним.
  python3 test/tvp_docs.py            сверка, код выхода 1 при расхождении
  python3 test/tvp_docs.py --write    переписать блоки ```out настоящим выводом (потом прочитать diff глазами)
"""
import asyncio, contextlib, io, pathlib, re, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runner_tamperos as R

PAGE = ROOT / "docs" / "TVP.md"
BLOCK = re.compile(r"```tvp\n(.*?)```\n(?:\n```out\n(.*?)```\n)?", re.S)


def show(doc):
    with contextlib.redirect_stdout(io.StringIO()):      # print из слотов
        summary, results, _ = asyncio.run(R.run_doc_async(doc, {}))
    rows = [f"{'✓' if ok else '✗'} {n}  {shown}" for _, n, _, shown, ok, _ in results]
    return "\n".join(rows + [summary]) + "\n"


def journal_ok():
    """Журнал машины: общий у документов с fresh=false, документ с fresh=true его не видит и не трогает."""
    machine = {}
    run = lambda init, slot: R.run_doc(f"!init: {init}\n!table: t\n| 1 | `{slot}` |\n", machine)[0].endswith("1/1")
    return (run("fresh=false", '!journal["a"] = 1') and run("fresh=true", "!?journal == {}")
            and run("fresh=true", '!journal["b"] = 2') and run("fresh=false", '!?journal == {"a": 1}'))


def main():
    text, bad, count = PAGE.read_text("utf-8"), 0, 0

    def one(m):
        nonlocal bad, count
        count += 1
        got = show(m[1])
        if got != m[2]:
            bad += 1
            if "--write" not in sys.argv:
                print(f"РАСХОЖДЕНИЕ, пример {count}:\n{m[1]}-- на странице:\n{m[2]}-- на деле:\n{got}")
        return f"```tvp\n{m[1]}```\n\n```out\n{got}```\n"

    new = BLOCK.sub(one, text)
    if "--write" in sys.argv:
        PAGE.write_text(new, "utf-8")
        print(f"записано примеров: {count}, изменилось: {bad}")
        return 0
    kept = journal_ok()
    print(f"примеров {count}, расхождений {bad}, журнал между прогонами: {'как описано' if kept else 'НЕ как описано'}")
    return 1 if bad or not count or not kept else 0


if __name__ == "__main__":
    sys.exit(main())
