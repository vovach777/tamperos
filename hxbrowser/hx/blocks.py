"""Executor of the block contract (prompt: hx/contract_blocks.md). Written by DeepSeek-V4.1-Flash on 2026-12-22 in three
replies from its own contract; its tests are tests/blocks_check_deepseek.py.
Changed by hand here: a lone CONT answers with the draft's size; DEF (replace whole functions by name) instead of PATCH in the
prompt (PATCH itself still works); EDIT and RENDER, after Qwen's and Bonsai's contract of the same day; dot folders and ":" are off limits; CRLF; a cut RUN names no draft."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import textwrap
from pathlib import Path

from . import near

__all__ = ["Session"]


def _safe_path(workdir: Path, rel: str) -> tuple[Path | None, str | None]:
    if not rel or not isinstance(rel, str):
        return None, "пустой путь"
    if os.path.isabs(rel) or rel.startswith("/") or rel.startswith("\\"):
        return None, f"абсолютный путь запрещён: {rel!r}"
    if len(rel) >= 2 and rel[1] == ":":
        return None, f"путь с диском запрещён: {rel!r}"
    parts = rel.replace("\\", "/").split("/")
    if ":" in rel or "\0" in rel or any(p.startswith(".") and p != "." for p in parts):
        return None, f"путь запрещён: {rel!r}"
    for p in parts:
        if p == ".." or (p.startswith("..") and "/" not in p and "\\" not in p and p == ".."):
            return None, f"компонент '..' запрещён: {rel!r}"
    if any(p == ".." for p in parts):
        return None, f"компонент '..' запрещён: {rel!r}"

    wd = workdir.resolve()
    try:
        target = (wd / rel).resolve(strict=False)
    except OSError as e:
        return None, f"не удалось разрешить путь {rel!r}: {e}"
    try:
        target.relative_to(wd)
    except ValueError:
        return None, f"путь выходит за workdir: {rel!r}"

    cur = wd
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            try:
                resolved = cur.resolve(strict=False)
                resolved.relative_to(wd)
            except (OSError, ValueError):
                return None, f"симлинк ведёт за пределы workdir: {rel!r}"

    return target, None


class _Block:
    __slots__ = ("kind", "params", "body", "closed")

    def __init__(self, kind: str, params: dict[str, str]):
        self.kind = kind
        self.params = params
        self.body: list[str] = []
        self.closed = False


_KINDS_WITH_PARAMS = {"WRITE", "APPEND", "PATCH", "CONT", "END", "DROP"}


def _parse_marker(line: str) -> tuple[str, dict[str, str]] | None:
    """If the line is a block-opening/closing marker, return (kind, params)."""
    s = line.rstrip("\r\n")
    if s == ">>>":
        return (">>>", {})
    if not s.startswith("<<<"):
        return None
    rest = s[3:]
    if not rest:
        return None
    i = 0
    while i < len(rest) and rest[i].isalpha() and rest[i].isupper():
        i += 1
    kind = rest[:i]
    if not kind:
        return None
    tail = rest[i:]
    # CRITICAL: path=..., from=..., to=..., name=... can come IMMEDIATELY after
    # KIND with NO leading space (e.g. "<<<WRITE path=a.txt" -> tail=" path=a.txt",
    # but "<<<WRITEpath=a" is not valid; the byte right after KIND must be space
    # or a key=value). We prepend a space so the " <key>=" matcher finds keys at
    # position 0 too.
    if tail and not (tail[0].isspace() or any(tail.startswith(f"{k}=") for k in ("path", "from", "to", "name"))):
        return None
    padded = " " + tail
    known = ("path", "from", "to", "name")
    positions: list[tuple[int, str]] = []
    for k in known:
        needle = f" {k}="
        idx = 0
        while True:
            j = padded.find(needle, idx)
            if j < 0:
                break
            positions.append((j, k))
            idx = j + len(needle)
    params: dict[str, str] = {}
    if positions:
        positions.sort()
        for n, (pos, k) in enumerate(positions):
            val_start = pos + 1 + len(k) + 1
            if n + 1 < len(positions):
                val_end = positions[n + 1][0]
                val = padded[val_start:val_end]
            else:
                val = padded[val_start:]
            params[k] = val
    # For kinds that don't take params (RUN, ESC, ENDESC), any tail is ignored
    # only if it's whitespace; otherwise reject (typo guard).
    if kind == "ПРОГНОЗ":                       # <<<ПРОГНОЗ v2 (причина: ...)
        params["head"] = tail.strip()
    elif not positions and tail.strip():
        return None
    return (kind, params)


def _parse_reply(reply: str) -> list[_Block]:
    """Split a reply into blocks. Trailing unclosed block has closed=False."""
    # Split on \n only — do NOT use splitlines(), it eats U+2028, \x0c, etc.
    raw_lines = reply.split("\n")
    # If reply ends with "\n", last element is ""; keep semantics:
    # every element except the last is a full line WITH trailing newline,
    # the last element (if non-empty) is an unterminated line.
    blocks: list[_Block] = []
    cur: _Block | None = None
    for idx, raw in enumerate(raw_lines):
        is_last = (idx == len(raw_lines) - 1)
        if is_last and raw == "":
            # trailing newline at end of reply — nothing more
            break
        if is_last:
            line_no_nl = raw
            has_nl = False
        else:
            line_no_nl = raw
            has_nl = True

        marker = _parse_marker(line_no_nl)
        if cur is None:
            if marker is not None and marker[0] != ">>>":
                kind, params = marker
                cur = _Block(kind, params)
                path = params.get("path", "").rstrip()
                if kind in ("END", "DROP") and path.endswith(">>>"):       # <<<DROP path=a.html >>> in one line, as our own answers show it
                    params["path"], cur.closed = path[:-3].rstrip(), True
                    blocks.append(cur)
                    cur = None
        else:
            if marker is not None and marker[0] == ">>>":
                cur.closed = True
                blocks.append(cur)
                cur = None
            else:
                cur.body.append(line_no_nl + "\n" if has_nl else line_no_nl)
    if cur is not None:
        blocks.append(cur)  # unclosed
    return blocks


def _save_draft(workdir: Path, rel: str, kind: str, params: dict[str, str], body_lines: list[str]) -> None:
    wd = workdir.resolve()
    pp = wd / (rel + ".partial")
    mp = wd / (rel + ".partial.meta")
    pp.parent.mkdir(parents=True, exist_ok=True)
    with open(pp, "w", encoding="utf-8", newline="\n") as f:
        for ln in body_lines:
            f.write(ln)
    meta = {"kind": kind, "params": params}
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)


def _load_draft(workdir: Path, rel: str) -> tuple[str, dict[str, str], int] | None:
    wd = workdir.resolve()
    pp = wd / (rel + ".partial")
    mp = wd / (rel + ".partial.meta")
    if not pp.exists() or not mp.exists():
        return None
    try:
        meta = json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        return None
    kind = meta.get("kind", "")
    params = meta.get("params", {}) or {}
    body = pp.read_text(encoding="utf-8")
    n = body.count("\n")
    return kind, params, n


def _append_draft(workdir: Path, rel: str, body_lines: list[str]) -> int:
    wd = workdir.resolve()
    pp = wd / (rel + ".partial")
    with open(pp, "a", encoding="utf-8", newline="\n") as f:
        for ln in body_lines:
            f.write(ln)
    return pp.read_text(encoding="utf-8").count("\n")


def _find_drafts(workdir: Path) -> list[str]:
    wd = workdir.resolve()
    out = []
    for root, dirs, files in os.walk(wd):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")      # a venv has thousands of files
        for f in sorted(files):
            if f.endswith(".partial.meta"):
                out.append((Path(root) / f).relative_to(wd).as_posix()[: -len(".partial.meta")])
    return out


def _drop_draft(workdir: Path, rel: str) -> bool:
    wd = workdir.resolve()
    pp = wd / (rel + ".partial")
    mp = wd / (rel + ".partial.meta")
    existed = pp.exists()
    for x in (pp, mp):
        try:
            x.unlink()
        except FileNotFoundError:
            pass
    return existed


def _find_anchor(lines: list[str], spec: str) -> tuple[int | None, str | None]:
    """Find anchor line index (0-based). Return (index, error).

    Anchor must match a whole line (without trailing \\n) and occur EXACTLY once.
    #N is NOT supported.
    """
    if not spec:
        return None, "пустой якорь"
    matches = [i for i, ln in enumerate(lines) if ln == spec]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) == 0:
        return None, f"якорь {spec!r} не найден"
    return None, f"якорь {spec!r} встречается {len(matches)} раз, нужно 1"


def _hxtools():
    from .sandbox import STDLIB_DIR
    if str(STDLIB_DIR) not in sys.path:
        sys.path.append(str(STDLIB_DIR))
    import hxtools
    return hxtools


def _functions(t, rel: str, content: str) -> list[tuple[str, str]]:
    """[(name, text)] of the outermost functions in a DEF block; anything else in it is an error, never dropped."""
    lines = content.rstrip("\n").split("\n")
    flat = textwrap.dedent("\n".join(lines)).split("\n")
    kind = "x.py" if rel.endswith(".py") else "x.js"
    if not rel.endswith((".py", ".js", ".mjs", ".html", ".htm")):
        raise ValueError("DEF работает для .py, .js и .html")
    out, end = [], 0
    for a, b, name in sorted(t._defs(kind, "\n".join(flat)), key=lambda d: (d[0], -d[1])):
        if a <= end:
            continue                                    # inside the previous one
        out.append((name.removesuffix(" (shares its line)"), "\n".join(lines[a - 1:b]), a, b)); end = b
    if not out:
        raise ValueError("в блоке нет ни одной целой функции")
    inside = {i for _, _, a, b in out for i in range(a, b + 1)}
    for i, x in enumerate(flat, 1):
        if i not in inside and x.strip() and not x.strip().startswith(("#", "//", "/*", "*")):
            raise ValueError(f"в блоке есть строка вне функций: {x.strip()[:80]!r}; здесь только целые функции")
    return [(n, s) for n, s, _, _ in out]


def is_trace(b: _Block) -> bool:
    return b.kind in ("TRACE", "ПРОГНОЗ") or b.kind in ("CONT", "END", "DROP") and b.params.get("path", "").strip() == "TRACE"


class Session:
    def __init__(self, workdir, run, render=None, trace=None):
        self.trace = trace              # trace(block) -> answer; takes TRACE and CONT/END/DROP with path=TRACE. None: no trajectory
        self.render = render            # render(path, js) -> (report, exit code); None: no browser here
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.run = run
        self.done = False

    def handle(self, reply: str) -> tuple[str, bool]:
        if self.done:
            return ("VERIFIED\nСессия завершена.", True)

        reply = reply.replace("\r\n", "\n")
        blocks = _parse_reply(reply)
        out: list[str] = []

        drafts = _find_drafts(self.workdir)
        draft_open = bool(drafts)

        if draft_open and blocks:
            first = blocks[0]
            if first.kind not in ("CONT", "END", "DROP", "TRACE", "ПРОГНОЗ"):
                rel0 = drafts[0]
                info = _load_draft(self.workdir, rel0)
                n = info[2] if info else 0
                out.append(
                    f"FAIL: есть незавершённый черновик {rel0}.partial ({n} строк). "
                    f"Блок {first.kind} не выполнен.\n"
                    f"Заверши черновик: <<<CONT path={rel0}, со следующей строки продолжение, в конце строка >>>\n"
                    f"или явно откажись: <<<DROP path={rel0} >>>"
                )
                return ("\n".join(x for x in out if x).rstrip() + "\n", False)

        for i, b in enumerate(blocks):
            draft_now = _find_drafts(self.workdir)
            if draft_now and b.kind not in ("CONT", "END", "DROP", "TRACE", "ПРОГНОЗ"):
                rel0 = draft_now[0]
                info = _load_draft(self.workdir, rel0)
                n = info[2] if info else 0
                out.append(
                    f"FAIL: черновик {rel0}.partial ещё открыт ({n} строк), "
                    f"блок {b.kind} не выполнен.\n"
                    f"Заверши: <<<CONT path={rel0}, со следующей строки продолжение, в конце строка >>> затем <<<END path={rel0} >>>"
                )
                break
            text, was_done = self._process_block(b)
            if b.kind == "CONT" and b.closed and not text and not (i + 1 < len(blocks) and blocks[i + 1].kind == "END"):
                rel = b.params.get("path", "")                 # silence here made the model send the piece again
                text = f"OK черновик {rel}.partial: {_load_draft(self.workdir, rel)[2]} строк. Дальше: ещё CONT или END"
            if text:
                out.append(text)
            if was_done:
                self.done = True
                return ("\n".join(x for x in out if x).rstrip() + "\n", True)

        if not self.done and _has_done_line(reply):
            draft_now = _find_drafts(self.workdir)
            if draft_now:
                rel0 = draft_now[0]
                info = _load_draft(self.workdir, rel0)
                n = info[2] if info else 0
                out.append(
                    f"FAIL: черновик {rel0}.partial не завершён ({n} строк), "
                    f"VERIFIED не выдан. Заверши: <<<CONT ... >>> затем <<<END ... >>>"
                )
            else:
                text, done = self._finalize()
                out.append(text)
                self.done = done

        if not out:
            return ("(no-op)\n", False)

        return ("\n".join(x for x in out if x).rstrip() + "\n", self.done)

    def _process_block(self, b: _Block) -> tuple[str, bool]:
        kind = b.kind
        if self.trace is not None and is_trace(b):
            return (self.trace(b), False)
        if kind == "RUN":
            if not b.closed:
                return (self._truncated_reply_for_run(b), False)
            code = "".join(b.body)
            output, rc = self.run(code)
            return (f"{output}[exit {rc}]", False)
        if kind == "WRITE":
            return self._handle_write_or_append(b, mode="write"), False
        if kind == "APPEND":
            return self._handle_write_or_append(b, mode="append"), False
        if kind == "PATCH":
            return self._handle_patch(b, mode="complete"), False
        if kind == "DEF":
            return self._handle_def(b), False
        if kind == "EDIT":
            return self._handle_edit(b), False
        if kind == "RENDER":
            return self._handle_render(b), False
        if kind == "CONT":
            return self._handle_cont(b), False
        if kind == "END":
            return self._handle_end(b), False
        if kind == "DROP":
            return self._handle_drop(b), False
        if kind == "ESC" or kind == "ENDESC":
            return (f"WARN: блок {kind} не поддерживается, пропущен.", False)
        return (f"WARN: неизвестный блок {kind!r}, пропущен.", False)

    def _truncated_reply_for_run(self, b: _Block) -> str:
        return (
            "TRUNCATED: блок RUN не закрыт.\n"
            "Ничего не выполнено. Перешли блок RUN целиком."
        )

    def _handle_write_or_append(self, b: _Block, mode: str) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        kind = b.kind
        if not b.closed:
            body_lines = b.body
            if body_lines:
                complete: list[str] = []
                dropped_last = None
                for i, ln in enumerate(body_lines):
                    if ln.endswith("\n"):
                        complete.append(ln)
                    else:
                        if i == len(body_lines) - 1:
                            dropped_last = ln
                        else:
                            complete.append(ln)
            else:
                complete = []
                dropped_last = None
            _save_draft(self.workdir, rel, kind, b.params, complete)
            n = len(complete)
            msg = (
                f"TRUNCATED: блок {kind} path={rel} не закрыт.\n"
                f"В черновик {rel}.partial попало полных строк: {n}.\n"
            )
            if dropped_last is not None:
                msg += f"Последняя неполная строка отброшена: {dropped_last!r}.\n"
            msg += f"Продолжи блок: <<<CONT path={rel}, затем <<<END path={rel}"
            return msg
        content = "".join(b.body)
        return self._apply_write(target, rel, content, mode)

    def _apply_write(self, target: Path, rel: str, content: str, mode: str) -> str:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if mode == "write":
                with open(target, "w", encoding="utf-8", newline="\n") as f:
                    f.write(content)
            else:
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch()
                with open(target, "a", encoding="utf-8", newline="\n") as f:
                    f.write(content)
        except OSError as e:
            return f"FAIL: {e}"
        t = _hxtools()
        with t._bytes(target) as b:
            n = t._count_lines(b)
        return f"OK path={rel} lines={n}"

    def _handle_patch(self, b: _Block, mode: str) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        from_spec = b.params.get("from", "")
        to_spec = b.params.get("to", "")
        if not b.closed:
            complete = [ln for ln in b.body if ln.endswith("\n")]
            dropped = None
            if b.body and not b.body[-1].endswith("\n"):
                dropped = b.body[-1]
            _save_draft(self.workdir, rel, "PATCH", b.params, complete)
            n = len(complete)
            msg = (
                f"TRUNCATED: блок PATCH path={rel} не закрыт.\n"
                f"В черновик {rel}.partial попало полных строк: {n}.\n"
            )
            if dropped is not None:
                msg += f"Последняя неполная строка отброшена: {dropped!r}.\n"
            msg += f"Продолжи блок: <<<CONT path={rel}, затем <<<END path={rel}"
            return msg
        new_content = "".join(b.body)
        return self._apply_patch(target, rel, from_spec, to_spec, new_content)

    def _apply_patch(self, target: Path, rel: str, from_spec: str, to_spec: str, new_content: str) -> str:
        if not target.exists():
            return f"FAIL: файл не существует: {rel}"
        try:
            raw = target.read_text(encoding="utf-8")
        except OSError as e:
            return f"FAIL: {e}"
        # Split only on \n (keep lines). Do NOT use splitlines().
        ends_nl = raw.endswith("\n")
        body = raw[:-1] if ends_nl else raw
        lines = body.split("\n") if body != "" or ends_nl else []
        if body == "" and not ends_nl:
            lines = []
        elif body == "" and ends_nl:
            # file is just "\n" — one empty line
            lines = [""]

        i_from, err = _find_anchor(lines, from_spec)
        if err:
            return f"FAIL: from: {err}"
        i_to, err = _find_anchor(lines, to_spec)
        if err:
            return f"FAIL: to: {err}"
        if i_to < i_from:
            return "FAIL: to раньше from"

        new_content_norm = new_content.replace("\r\n", "\n").replace("\r", "\n")
        new_ends_nl = new_content_norm.endswith("\n")
        new_body = new_content_norm[:-1] if new_ends_nl else new_content_norm
        if new_body == "" and not new_ends_nl:
            new_lines: list[str] = []
        elif new_body == "" and new_ends_nl:
            new_lines = [""]
        else:
            new_lines = new_body.split("\n")

        replaced = lines[:i_from] + new_lines + lines[i_to + 1:]

        text_out = "\n".join(replaced)
        if ends_nl:
            text_out += "\n"
        try:
            with open(target, "w", encoding="utf-8", newline="\n") as f:
                f.write(text_out)
        except OSError as e:
            return f"FAIL: {e}"

        total = len(replaced)
        return (
            f"OK path={rel} replaced lines {i_from+1}..{i_to+1} -> "
            f"{len(new_lines)} lines, total={total}"
        )

    def _handle_edit(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        if not b.closed:
            return self._handle_write_or_append(b, mode="edit")
        return self._apply_edit(target, rel, "".join(b.body))

    def _apply_edit(self, target: Path, rel: str, content: str) -> str:
        """old text, a line ===, new text; the old text must occur exactly once."""
        if not target.is_file():
            return f"FAIL: файл не существует: {rel}"
        lines = content.split("\n")[:-1]
        if lines.count("===") != 1:
            return f"FAIL: EDIT path={rel}: нужна ровно одна строка === между старым и новым куском, а их {lines.count('===')}. Файл не тронут"
        k = lines.index("===")
        old, new = "\n".join(lines[:k]), "\n".join(lines[k + 1:])
        if not old.strip():
            return f"FAIL: EDIT path={rel}: старый кусок пустой. Файл не тронут"
        t = _hxtools()
        try:
            line = t.edit_once(str(target), old, new)
        except t.EditError as e:
            m = re.search(r"found (\d+) times \(lines (\[.*?\])\)", str(e))
            if m:
                return f"FAIL: EDIT path={rel}: старый кусок встречается {m[1]} раз, строки {m[2]}. Добавь к нему соседнюю строку. Файл не тронут"
            r = near.edit(t, str(target), old, new)
            if isinstance(r, tuple):
                return f"OK path={rel} строка {r[0]}: {k} -> {len(lines) - k - 1} строк. Кусок совпал не буквально ({r[1]}); незатронутые строки остались как в файле"
            if r > 1:
                return f"FAIL: EDIT path={rel}: буквально старого куска в файле нет, а похожих мест {r}. Скопируй его точно и добавь соседнюю строку. Файл не тронут"
            why = near.differs(t, str(target), old) or "Ничего похожего в файле нет"
            return f"FAIL: EDIT path={rel}: старый кусок встречается 0 раз. Файл не тронут. {why}"
        return f"OK path={rel} строка {line}: {k} -> {len(lines) - k - 1} строк"

    def _handle_render(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        if self.render is None:
            return "FAIL: браузер здесь выключен, RENDER не работает"
        if not target.is_file():
            return f"FAIL: файл не существует: {rel}"
        if not b.closed:
            return "TRUNCATED: блок RENDER не закрыт, ничего не выполнено. Пришли его заново."
        output, rc = self.render(rel, "".join(b.body).strip())
        return f"{output}[exit {rc}]"

    def _handle_def(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        if not b.closed:
            return self._handle_write_or_append(b, mode="def")          # the draft is the same for every kind
        return self._apply_def(target, rel, "".join(b.body))

    def _apply_def(self, target: Path, rel: str, content: str) -> str:
        """Replace every whole function of the block by its name; all or nothing."""
        t = _hxtools()
        if not target.is_file():
            return f"FAIL: файл не существует: {rel}"
        try:
            pieces = _functions(t, rel, content)
        except (ValueError, t.EditError) as e:
            return f"FAIL: DEF path={rel}: {e}. Файл не тронут"
        before, names = target.read_bytes(), []
        try:
            for name, text in pieces:
                with contextlib.redirect_stdout(io.StringIO()):
                    t.replace_def(str(target), name, text)
                names.append(name)
        except t.EditError as e:
            target.write_bytes(before)
            return f"FAIL: DEF path={rel}: {str(e).replace(str(target), rel)}. Файл не тронут"
        n = len(target.read_text(encoding="utf-8").split("\n")) - 1
        return f"OK path={rel} заменено: {', '.join(names)}; lines={n}"

    def _handle_cont(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        info = _load_draft(self.workdir, rel)
        if info is None:
            return f"FAIL: нет черновика {rel}.partial"
        kind, params, _ = info

        if not b.closed:
            complete = [ln for ln in b.body if ln.endswith("\n")]
            dropped = None
            if b.body and not b.body[-1].endswith("\n"):
                dropped = b.body[-1]
            _append_draft(self.workdir, rel, complete)
            n = _load_draft(self.workdir, rel)[2]
            msg = (
                f"TRUNCATED: блок CONT path={rel} не закрыт.\n"
                f"В черновик {rel}.partial попало полных строк: {n}.\n"
            )
            if dropped is not None:
                msg += f"Последняя неполная строка отброшена: {dropped!r}.\n"
            msg += f"Продолжи блок: <<<CONT path={rel}, затем <<<END path={rel}"
            return msg

        # Closed CONT: append lines to draft. Return EMPTY so that if an END
        # follows in the same reply, the concatenated answer is just END's
        # "OK path=<rel> lines=<n>". If no END follows, handle() will emit
        # "(no-op)" — that's fine, the draft still grew on disk.
        complete = [ln for ln in b.body if ln.endswith("\n")]
        _append_draft(self.workdir, rel, complete)
        return ""

    def _handle_end(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        target, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        info = _load_draft(self.workdir, rel)
        if info is None:
            return f"FAIL: нет черновика {rel}.partial"
        kind, params, _ = info
        pp = self.workdir / (rel + ".partial")
        try:
            content = pp.read_text(encoding="utf-8")
        except OSError as e:
            return f"FAIL: {e}"

        if kind == "WRITE":
            res = self._apply_write(target, rel, content, "write")
        elif kind == "APPEND":
            res = self._apply_write(target, rel, content, "append")
        elif kind == "DEF":
            res = self._apply_def(target, rel, content)
        elif kind == "EDIT":
            res = self._apply_edit(target, rel, content)
        elif kind == "PATCH":
            from_spec = params.get("from", "")
            to_spec = params.get("to", "")
            res = self._apply_patch(target, rel, from_spec, to_spec, content)
        else:
            res = f"FAIL: неизвестный вид черновика {kind!r}"

        if res.startswith("OK"):
            _drop_draft(self.workdir, rel)
        return res

    def _handle_drop(self, b: _Block) -> str:
        rel = b.params.get("path", "")
        _, err = _safe_path(self.workdir, rel)
        if err:
            return f"FAIL: {err}"
        existed = _drop_draft(self.workdir, rel)
        if existed:
            return f"OK dropped {rel}"
        return f"OK dropped {rel} (черновика не было)"

    def _finalize(self) -> tuple[str, bool]:
        check = self.workdir / "check.py"
        if not check.exists():
            return ("FAIL: check.py отсутствует, VERIFIED не выдан.", False)
        try:
            code = check.read_text(encoding="utf-8")
        except OSError as e:
            return (f"FAIL: не читается check.py: {e}", False)
        output, rc = self.run(code)
        if rc == 0:
            return (f"{output}VERIFIED", True)
        return (f"{output}[exit {rc}]\ncheck.py не прошёл, VERIFIED не выдан.", False)


def _has_done_line(reply: str) -> bool:
    """True if some line outside any block equals 'DONE' (stripped)."""
    raw_lines = reply.split("\n")
    in_block = False
    for raw in raw_lines:
        if raw == "":
            continue
        line = raw
        marker = _parse_marker(line)
        if in_block:
            if marker is not None and marker[0] == ">>>":
                in_block = False
            continue
        if marker is not None and marker[0] != ">>>":
            in_block = True
            continue
        if line.strip() == "DONE":
            return True
    return False
