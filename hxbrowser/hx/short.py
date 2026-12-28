"""A short contract for small models over the API: [RUN], [WRITE name] and DONE, one example, nothing else. On with "v3_try": ["short"].
Why: Qwen 2 1.5B answered no question about the contract of v3 (0 of 15) and copied its words instead of blocks, but by a rule of five lines it wrote the block 5 times of 5;
[RUN]...[/RUN] came easier to it than <<<RUN...>>> (18 of 20 against 11). research/v3/ask_rules.py, ask_wish.py.
The engine is that of v3 and keeps its own words in the DB. Two things differ: how a reply is read (parse) and what of the answers the model is shown (show)."""
import re
from pathlib import Path

from . import blocks

NO_BLOCKS = 'В ответе нет блока, ничего не выполнено. Пришли код так:\n[RUN]\nimport os\nprint(os.listdir("."))\n[/RUN]'
NEXT = "Задача ещё не решена. Измени код и пришли новый блок [RUN]."
_OPEN = re.compile(r"\s*\[(RUN|WRITE)(?:[ \t]+([^\]\n]+?))?[ \t]*\](.*)$")


def contract() -> str:
    return (Path(__file__).parent / "contract_short.md").read_text(encoding="utf-8").strip()


def _unfenced(body: list) -> list:
    """The code without ``` around the whole of it."""
    full = [i for i, x in enumerate(body) if x.strip()]
    if len(full) > 1 and re.match(r"\s*```\w*\s*$", body[full[0]]) and body[full[-1]].strip() == "```":
        return body[full[0] + 1:full[-1]]
    return body


def parse(reply: str) -> tuple[list, str]:
    """(blocks, the text outside of them), as v3.parse."""
    found, outside, cur = [], [], None
    lines = reply.replace("\r\n", "\n").split("\n")
    for i, raw in enumerate(lines):
        if cur is None:
            m = _OPEN.match(raw)
            if not m or m[1] == "WRITE" and not m[2]:
                outside.append(raw)
                continue
            cur = blocks._Block(m[1], {"path": m[2].removeprefix("path=").strip("\"'")} if m[1] == "WRITE" else {})
            found.append(cur)
            raw = m[3].strip()
            if not raw:
                continue
        text, end, rest = raw.partition(f"[/{cur.kind}]")
        if end:
            if text.strip():
                cur.body.append(text + "\n")
            cur.closed, cur = True, None
            if rest.strip():
                outside.append(rest)
        elif not (i == len(lines) - 1 and raw == ""):
            cur.body.append(raw + "\n")
    for b in found:
        if b.kind == "RUN":
            b.body = _unfenced(b.body)
    return found, "\n".join(outside)


def show(text: str) -> str:
    """An answer of v3 in the words of this contract: no plan, no jumps, no [HARNESS] for the model to copy."""
    from . import v3
    text = re.sub(r"\A\[HARNESS\][^\n]*\n?", "Результат:\n", text)
    text = text.replace(v3.NO_BLOCKS, NO_BLOCKS)
    text = re.sub(r"FAIL: у блока RUN нет закрывающей строки.*?\n>>>", 'FAIL: у блока [RUN] нет закрывающей строки [/RUN], поэтому он не выполнен. Вот так:\n[RUN]\nimport os\nprint(os.listdir("."))\n[/RUN]', text, flags=re.S)
    text = re.sub(r"(?m)^PLAN\? .*\n?", "", text)
    text = re.sub(r"(?m)^(?:JUMP\?|STALL:) .*$", NEXT, text)
    return text.rstrip("\n")
