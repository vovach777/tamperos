"""Parsing the model's reply. Every check a human used to do by eye is a function here."""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass

OPEN_RE = re.compile(r"```[ \t]*([A-Za-z0-9_+\-]*)[^\n`]*\n")
CLOSE_LINE_RE = re.compile(r"^[ \t]*```[ \t]*$", re.MULTILINE)
PY_LANGS = ("python", "py", "python3")
ASK_RE = re.compile(r"<ask>(.*?)</ask>", re.DOTALL | re.IGNORECASE)
OPT_RE = re.compile(r"<opt>(.*?)</opt>", re.DOTALL | re.IGNORECASE)
# "say continue and I will send the rest": nobody is there to say it, and a file is continued by appending to it
CONTINUE_RE = re.compile(r"\b(напиши|скажи|пришли|отправь|ответь|say|type|send|reply|write)\b.{0,40}?(продолж|дальше|continue|go on|next part)",
                         re.IGNORECASE | re.DOTALL)
DONE_TAG = "<DONE>"

# All content goes through Python. Outside the code block the model may only say a short status,
# or a short question (0.1.8: <DONE> is no longer an action; the harness closes tasks from its DB). One reply may carry at most MAX_CODE_LINES of code;
# bigger artefacts are written in parts and finished by editing inside the workspace (hxtools).
MAX_CODE_LINES = 200
CHARS_PER_LINE = 120   # so that a whole page packed into a few endless lines is not "under the line limit"
TEXT_LIMITS = {"code": (600, 6), "talk": (800, 10), "done": (800, 10)}   # done: 0.1.8 the report is a file   # (chars, lines) outside code


@dataclass
class Parsed:
    kind: str            # code | done | talk | error
    code: str = ""
    status_line: str = ""
    text: str = ""       # reply without the code block
    error: str = ""
    options: tuple = ()  # <opt> choices of a question
    bulky: bool = False  # refused for its size (too long or cut off): the context never shows it back in full


def _too_long(text: str, kind: str) -> str:
    chars, lines = TEXT_LIMITS[kind]
    n_lines = len([l for l in text.splitlines() if l.strip()])
    if len(text) > chars or n_lines > lines:
        return (f"{len(text)} chars / {n_lines} lines of text outside the python block (limit {chars} / {lines}). "
                "Content goes only through Python into the workspace: write it to a file from code. Nothing was run.")
    return ""


SPECIAL_TOKEN_RE = re.compile(r"<\|[a-z_]{2,40}\|>")


def looping(text: str) -> bool:
    """A reply that repeats itself compresses extremely well; real prose and code do not."""
    import zlib
    raw = text.encode("utf-8")
    return len(raw) > 600 and len(zlib.compress(raw, 9)) < len(raw) * 0.12


def _compiles(code: str) -> bool:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            compile(code, "reply", "exec")
            return True
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return False


def split_blocks(reply: str) -> tuple[list[tuple[str, str]], str, bool]:
    """(blocks, text outside them, cut): `cut` means a block was opened and never closed.
    A python block ends at the first closing fence where its code compiles, so ``` inside a string (a markdown
    report written by the code) does not end it. REQ-009: 30 of 52 refusals were this, not the model's fault."""
    blocks, outside, pos = [], [], 0
    while True:
        m = OPEN_RE.search(reply, pos)
        if m is None:
            outside.append(reply[pos:])
            return blocks, "".join(outside), False
        outside.append(reply[pos:m.start()])
        lang, start = m.group(1).lower(), m.end()
        closes = [(c.start(), c.end()) for c in CLOSE_LINE_RE.finditer(reply, start)]
        loose = [(c.start(), c.end()) for c in re.finditer("```", reply[start:])]
        loose = [(a + start, b + start) for a, b in loose]
        end = None
        if lang in PY_LANGS:
            end = next((c for c in (closes + loose)[:80] if _compiles(reply[start:c[0]])), None)
        end = end or (closes or loose or [None])[0]
        if end is None:
            outside.append(reply[m.start():])
            return blocks, "".join(outside), True
        blocks.append((lang, reply[start:end[0]]))
        pos = end[1]


def is_noop(code: str) -> bool:
    """True when the block has nothing to execute: only comments, bare literals or `pass`.
    0.1.11 (REQ-009): the teacher copied the harness's own "code collapsed" comment as its reply; it ran with
    exit 0, did nothing, and went into the training set. Code that does not parse is left to run and fail."""
    try:
        body = ast.parse(code).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return all(isinstance(n, ast.Pass) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)) for n in body)


def parse_reply(reply: str, max_code_lines: int = MAX_CODE_LINES) -> Parsed:
    """Contract: exactly one ```python block = a step; else talk. A bare <DONE> parses as kind "done",
    which the engine rejects (completion is decided by the task graph in the harness DB).
    Content never bypasses Python: no other fenced blocks, short text only, code <= max_code_lines.
    Without code the only valid reply is one <ask>question</ask>, optionally with <opt>choices</opt>."""
    blocks, outside, cut = split_blocks(reply or "")
    py = [body for lang, body in blocks if lang in PY_LANGS]
    other = [lang or "plain" for lang, body in blocks if lang not in PY_LANGS]
    text = outside.replace(DONE_TAG, "").strip()
    status = first_sentence(text)
    if SPECIAL_TOKEN_RE.search(reply or ""):
        return Parsed("error", text=text, status_line=status,
                      error="raw tool-call tokens in the reply: native tools are off here. Your only action is ONE ```python block. Nothing was run.")
    how = (f"Send one finished piece of at most {max_code_lines} lines: the first creates the file with open(path, 'w'), each next one is added "
           "by its own reply with hxtools.append(path, text). Do not continue from where you stopped.")
    if cut:
        return Parsed("error", text=first_sentence(text), status_line=status, bulky=True,
                      error=f"your reply was cut off inside the python block, nothing was run and nothing of it is saved. {how}")
    if looping(text):
        return Parsed("error", text=text, status_line=status,
                      error="your reply repeats the same text over and over. Stop, write one short status sentence and one ```python block. Nothing was run.")
    if other:
        return Parsed("error", text=text, status_line=status,
                      error=f"non-python block(s) {other}: content goes only through Python (write files from code). Nothing was run.")
    if len(py) > 1:
        return Parsed("error", text=text, status_line=status,
                      error=f"{len(py)} python blocks in one reply; the contract is exactly one per step. Nothing was run.")
    if len(py) == 1:
        code = py[0].strip("\n")
        if not code.strip():
            return Parsed("error", text=text, error="empty python block. Nothing was run.")
        if DONE_TAG in (reply or ""):
            return Parsed("error", text=text, status_line=status,
                          error="<DONE> is not used here: the harness decides when the task is done from its checks. Send the code without it. Nothing was run.")
        n = len(code.splitlines())
        if n > max_code_lines:
            return Parsed("error", text=text, status_line=status,
                          bulky=True,
                          error=f"code block has {n} lines (limit {max_code_lines}). Nothing was run. {how}")
        if len(code) > max_code_lines * CHARS_PER_LINE:
            return Parsed("error", text=text, status_line=status, bulky=True,
                          error=f"code block has {len(code)} characters (limit {max_code_lines * CHARS_PER_LINE}): long lines count too. "
                                f"Nothing was run. {how}")
        if is_noop(code):
            return Parsed("error", text=text, status_line=status,
                          error="the python block has no executable statements (only comments or literals), so it would do nothing. "
                                "Nothing was run. Write out the real code of this step in full.")
        err = _too_long(text, "code")
        if err:
            return Parsed("error", text=text, status_line=status, error=err)
        return Parsed("code", code=code, status_line=status, text=text)
    if DONE_TAG in (reply or ""):
        err = _too_long(text, "done")
        return Parsed("error", text=text, status_line=status, error=err) if err else Parsed("done", text=text, status_line=status)
    # 0.1.12: without code the only valid reply is an explicit question. Everything else (invented tool output,
    # "say continue", a cut reply) used to count as a question and stopped the session.
    err = _too_long(text, "talk")
    if err:
        return Parsed("error", text=text, status_line=status, error=err)
    asks = ASK_RE.findall(text)
    if len(asks) != 1 or not asks[0].strip():
        return Parsed("error", text=text, status_line=status,
                      error="no python block, so nothing was run. Your next step is ONE ```python block. "
                            "If you truly need the user's decision, ask it as <ask>question</ask> and nothing else.")
    if CONTINUE_RE.search(asks[0]):
        return Parsed("error", text=text, status_line=status,
                      error=f"nobody will tell you to continue, just take the next step. {how}")
    opts = tuple(o.strip() for o in OPT_RE.findall(asks[0]) if o.strip())
    return Parsed("talk", text=text, status_line=status, options=opts)


def first_sentence(text: str, limit: int = 200) -> str:
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    return line[:limit]


def clip_output(out: str, limit: int) -> str:
    """Keep head and tail: tracebacks live at the end, structured status at the start."""
    if len(out) <= limit:
        return out
    head = limit * 2 // 3
    tail = limit - head - 60
    cut = len(out) - head - tail
    return f"{out[:head]}\n... [{cut} chars cut by harness] ...\n{out[-tail:]}"
