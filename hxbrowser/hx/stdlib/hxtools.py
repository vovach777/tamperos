"""hxtools — edit large files without pulling them through the model's context.

Find first, show a small numbered slice, change exactly what you mean, read back a short receipt.
Every function prints a compact report and returns a value; nothing ever prints a whole big file.

    from hxtools import *
    stat("big.py")                      # size, lines, sha
    append("page.html", r'''...''')     # add the next piece at the end; the receipt shows the last lines
    outline("page.html")                # functions/classes/sections (.py .js .html), headings (.md) with line numbers
    show_def("page.html", "makePalm")   # one function by name ("Island.update" for a method)
    replace_def("page.html", "makePalm", r'''function makePalm(...) {...}''')   # change it whole, without quoting the old one
    grep("def parse", "big.py")         # hits with line numbers and 1 line of context
    grep(r"TODO\\(\\w+\\)", ".", regex=True, glob="*.py")
    show("big.py", 120, 140)            # numbered slice, at most 120 lines
    replace("big.py", "old text", "new text")             # old must occur exactly once
    replace("big.py", "x = 1", "x = 2", count="all")      # every occurrence
    replace_lines("big.py", 120, 124, "new block\\n", expect="def parse(")   # guard by first line
    insert("big.py", 121, "    log()\\n")                 # before line 121; line=-1 appends
"""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import mmap
import os
import re
import shutil

__all__ = ["stat", "append", "outline", "grep", "show", "show_def", "replace_def", "replace", "replace_lines", "insert", "EditError"]

JS_EXT = (".js", ".mjs", ".jsx", ".ts")
HTML_EXT = (".html", ".htm")

MAX_SHOW = 120
MAX_LINE = 200
SKIP_DIRS = {".venv", ".hx", ".tmp", ".appdata", ".pip-cache", "__pycache__", ".git"}


class EditError(ValueError):
    """Raised when an edit is ambiguous or its guard does not match; the file is left unchanged."""


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8-sig")
    nl = "\r\n" if b"\r\n" in raw else "\n"
    return text.replace("\r\n", "\n"), nl, raw.startswith(b"\xef\xbb\xbf")


def _write(path, text, nl, bom):
    data = text.replace("\n", nl).encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    tmp = f"{path}.hxtmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _cut(s, at=None):
    """One line for printing, at most MAX_LINE characters; `at`: (start, end) that must stay visible."""
    s = s.rstrip("\r\n")
    if len(s) <= MAX_LINE:
        return s
    if at is None or at[1] <= MAX_LINE - 20:
        return s[:MAX_LINE] + " …"
    a = max(0, at[0] - 60)
    return f"… {s[a:a + MAX_LINE]}" + (" …" if a + MAX_LINE < len(s) else "")


# Big files: everything below works on bytes in pieces. A 100 MB file is searched and edited without being loaded or re-encoded,
# and an edit cannot touch a byte outside its own range.
CHUNK = 1 << 20


@contextlib.contextmanager
def _bytes(path):
    """The file as one read-only byte sequence (mmap; an empty file cannot be mapped)."""
    with open(path, "rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            yield b""
            return
        m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            yield m
        finally:
            m.close()


def _newlines(b, start, end):
    n = 0
    while start < end:
        stop = min(end, start + CHUNK)
        n += b[start:stop].count(b"\n")
        start = stop
    return n


def _count_lines(b):
    n = len(b)
    return _newlines(b, 0, n) + (1 if n and b[n - 1:n] != b"\n" else 0)


def _line_start(b, line):
    """Byte offset where 1-based `line` starts, or None if the file is shorter."""
    if line <= 1:
        return 0
    need, pos, n = line - 1, 0, len(b)
    while pos < n:
        piece = b[pos:pos + CHUNK]
        have = piece.count(b"\n")
        if have < need:
            need -= have
            pos += len(piece)
            continue
        at = -1
        for _ in range(need):
            at = piece.index(b"\n", at + 1)
        return pos + at + 1
    return None


def _splice(path, start, end, new):
    """Replace bytes start..end, copying the rest as it is; atomic."""
    tmp = f"{path}.hxtmp"
    with open(path, "rb") as f, open(tmp, "wb") as g:
        left = start
        while left:
            piece = f.read(min(CHUNK, left))
            g.write(piece)
            left -= len(piece)
        g.write(new)
        f.seek(end)
        shutil.copyfileobj(f, g, CHUNK)
    os.replace(tmp, path)


def _crlf(b):
    """Does the file use \\r\\n (judged by its first line)?"""
    i = b.find(b"\n")
    return i > 0 and b[i - 1:i] == b"\r"


def _find_all(b, old, limit):
    """Offsets of `old` (first `limit`) and how many places it fits, overlapping ones too: `aa` fits `aaa` twice."""
    at, n, i = [], 0, b.find(old)
    while i != -1:
        n += 1
        if len(at) < limit:
            at.append(i)
        i = b.find(old, i + 1)
    return at, n


def _lines_of(b, offsets):
    out, line, pos = [], 1, 0
    for o in offsets:
        line += _newlines(b, pos, o)
        pos = o
        out.append(line)
    return out


def edit_once(path, old, new):
    """Replace `old`, which must occur exactly once; returns its line. The core of replace() and of the EDIT block."""
    old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    if not old:
        raise EditError(f"{path}: the old text is empty")
    with _bytes(path) as b:
        crlf, o = _crlf(b), old.encode("utf-8")
        if "\n" in old and b.find(b"\r\n") != -1:                        # nobody sees which line ends a file has: both kinds fit
            p, at, n, pos = re.compile(re.escape(o).replace(b"\\\n", rb"(?:\r\n|(?<!\r)\n)")), [], 0, 0
            while m := p.search(b, pos):
                n, pos, found = n + 1, m.start() + 1, m.group()
                del m                                                     # it holds the mapped file
                if len(at) < 10:
                    at.append(pos - 1)
                if n == 1:
                    o, crlf = found, found[found.find(b"\n") - 1:][:1] == b"\r"
        else:
            at, n = _find_all(b, o, 10)
        if n != 1:
            lines = _lines_of(b, at)
            raise EditError(f"{path}: found {n} times (lines {lines}), expected 1; add context to make it unique" if n else
                            f"{path}: text not found; grep for a shorter unique piece first")
        start, end, line = at[0], at[0] + len(o), _lines_of(b, at)[0]
        if not new and (start == 0 or b[start - 1:start] == b"\n"):       # whole lines removed: no empty line stays behind
            tail = b[end:end + 2]
            end += 2 if tail == b"\r\n" else 1 if tail[:1] == b"\n" else 0
    _splice(path, start, end, (new.replace("\n", "\r\n") if crlf else new).encode("utf-8"))
    return line


def stat(path):
    """Size, line count and short sha256 of a file."""
    h = hashlib.sha256()
    with _bytes(path) as b:
        n, crlf, bom = _count_lines(b), _crlf(b), b[:3] == b"\xef\xbb\xbf"
        for i in range(0, len(b), CHUNK):
            h.update(b[i:i + CHUNK])
    info = {"path": path, "bytes": os.path.getsize(path), "lines": n, "sha": h.hexdigest()[:12],
            "newline": "crlf" if crlf else "lf", "bom": bom}
    print(f"{path}: {info['bytes']} B, {n} lines, sha {info['sha']}, {info['newline']}{', bom' if bom else ''}")
    return info


def outline(path, max_items=60):
    """Structure with line numbers: functions/classes/sections (.py .js .html), headings (.md), else first lines."""
    text, _, _ = _read(path)
    items = []
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            print(f"{path}: SyntaxError at line {e.lineno}: {e.msg}")
            return []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "def"
                items.append((node.lineno, node.end_lineno, f"{kind} {node.name}"))
        items.sort()
    elif path.endswith((".md", ".markdown")):
        for i, line in enumerate(text.split("\n"), 1):
            if line.startswith("#"):
                items.append((i, i, line.strip()[:MAX_LINE]))
    elif path.endswith(JS_EXT + HTML_EXT):
        import _hxjs
        ln = lambda i: text.count("\n", 0, i) + 1
        html = path.endswith(HTML_EXT)
        items = [(ln(a), ln(a), f"# {name}") for a, name in _hxjs.sections(text)]
        if html:
            items += [(ln(a), ln(b - 1), name) for a, b, name in _hxjs.tags(text)]
        try:
            items += [(ln(a), ln(b - 1), f"{kind} {name}") for a, b, kind, name in _hxjs.definitions(text, html)]
        except _hxjs.Unbalanced as e:
            print(f"{path}: brackets do not balance: {e}")
        items.sort(key=lambda t: (t[0], -t[1]))
    else:
        lines = text.split("\n")
        items = [(i, i, _cut(l)) for i, l in enumerate(lines[:10], 1)]
    for a, b, name in items[:max_items]:
        print(f"{a:>6}-{b:<6} {name}" if b != a else f"{a:>6}        {name}")
    if len(items) > max_items:
        print(f"... {len(items) - max_items} more")
    return items


def _defs(path, text):
    """[(first line, last line, name)] of the functions, classes and methods of a .py/.js/.html file."""
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            raise EditError(f"{path}: SyntaxError at line {e.lineno}: {e.msg}; use show/replace_lines") from None
        out = []

        def walk(node, prefix):
            for n in getattr(node, "body", []):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first = min([n.lineno] + [d.lineno for d in n.decorator_list])
                    out.append((first, n.end_lineno, prefix + n.name))
                    walk(n, prefix + n.name + ".")
        walk(tree, "")
        return out
    if path.endswith(JS_EXT + HTML_EXT):
        import _hxjs
        try:
            found = _hxjs.definitions(text, path.endswith(HTML_EXT))
        except _hxjs.Unbalanced as e:
            raise EditError(f"{path}: brackets do not balance: {e}; use show/replace_lines") from None
        out = []
        for a, b, _, name in found:
            before = text[text.rfind("\n", 0, a) + 1:a]
            nl_at = text.find("\n", b)
            after = text[b:nl_at if nl_at >= 0 else len(text)]
            whole = not before.strip() and not after.split("//")[0].strip(" \t;,")
            out.append((text.count("\n", 0, a) + 1, text.count("\n", 0, b - 1) + 1, name if whole else name + " (shares its line)"))
        return out
    raise EditError(f"{path}: definitions are known only for .py, .js and .html; use grep and show")


def _find_def(path, text, name):
    defs = _defs(path, text)
    hits = [d for d in defs if d[2] == name] or [d for d in defs if d[2].split(".")[-1] == name]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise EditError(f"{path}: {name!r} is defined {len(hits)} times (lines {[h[0] for h in hits]}); use replace_lines")
    if any(d[2] == name + " (shares its line)" for d in defs):
        raise EditError(f"{path}: {name!r} shares its line with other code; use replace or replace_lines")
    raise EditError(f"{path}: no function or class {name!r}; see outline({path!r})")


def show_def(path, name):
    """Print one function/class/method by name ("Class.method"), numbered."""
    a, b, _ = _find_def(path, _read(path)[0], name)
    return show(path, a, b)


def replace_def(path, name, new_text):
    """Replace a whole function/class/method by name; the old text need not be quoted."""
    text, nl, bom = _read(path)
    a, b, full = _find_def(path, text, name)
    new = new_text.replace("\r\n", "\n").strip("\n")
    if not re.search(rf"(?<![\w$]){re.escape(full.split('.')[-1])}(?![\w$])", new):
        raise EditError(f"{path}: the new text does not define {name!r}")
    lines = text.split("\n")
    lines[a - 1:b] = new.split("\n")
    out = "\n".join(lines)
    try:                                              # a broken edit is refused, the file stays as it was
        found = [d for d in _defs(path, out) if d[2] == full]
    except EditError as e:
        raise EditError(f"edit refused, file unchanged: the result is broken: {e}") from None
    if len(found) != 1:
        raise EditError(f"{path}: edit refused, file unchanged: after it {name!r} is defined {len(found)} times")
    _write(path, out, nl, bom)
    print(f"{path}: {full} replaced, lines {a}-{b} -> {found[0][0]}-{found[0][1]}")


def append(path, text):
    """Add the next piece at the end of a file (creates it if missing). The receipt shows where the file ends now."""
    piece = text.replace("\r\n", "\n").strip("\n") + "\n"
    exists = os.path.exists(path)
    if not exists:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        open(path, "wb").close()
    with _bytes(path) as b:
        crlf, open_end = _crlf(b), len(b) > 0 and b[len(b) - 1:len(b)] != b"\n"
        if piece.count("\n") >= 5:
            i = b.find((piece.replace("\n", "\r\n") if crlf else piece).encode("utf-8"))
            if i != -1:
                raise EditError(f"{path}: this piece is already in the file (line {_lines_of(b, [i])[0]}); nothing added")
    data = ("\n" if open_end else "") + piece
    with open(path, "ab") as f:
        f.write((data.replace("\n", "\r\n") if crlf else data).encode("utf-8"))
    with _bytes(path) as b:
        n = _count_lines(b)
        tail = b[max(0, len(b) - 4096):].decode("utf-8", "replace").split("\n")
    if tail and tail[-1] == "":
        tail.pop()
    print(f"{path}: +{piece.count(chr(10))} lines, now {n}; it ends with:")
    for i, x in list(enumerate(tail, n - len(tail) + 1))[-2:]:
        print(f"{i:>6}| {_cut(x)}")


def _files(root, glob):
    if os.path.isfile(root):
        yield root
        return
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for f in sorted(files):
            if fnmatch.fnmatch(f, glob):
                yield os.path.join(d, f)


def grep(pattern, path=".", regex=False, context=1, max_hits=30, glob="*", ignore_case=False):
    """Find lines (plain substring or regex) with line numbers and a little context. Many hits: the first ones, one line each."""
    flags = re.IGNORECASE if ignore_case else 0
    rx = re.compile(pattern if regex else re.escape(pattern), flags)
    raw = None if regex or ignore_case or "\n" in pattern or not pattern else pattern.encode("utf-8")
    hits, shown = [], []
    for fp in _files(path, glob):
        try:
            for n, before, line, after in _hits(fp, rx, raw, context, max_hits - len(shown)):
                hits.append((fp, n))
                if line is not None:
                    shown.append((fp, n, before, line, after))
        except (UnicodeDecodeError, OSError, ValueError):
            continue
    if len(hits) > max_hits:                              # a list to narrow down, not to read: no context, fewer lines
        per = {}
        for fp, _ in hits:
            per[fp] = per.get(fp, 0) + 1
        for fp, n, _, line, _ in shown[:10]:
            m = rx.search(line)
            print(f"{fp}:{n}> {_cut(line, m and m.span())}")
        where = f" in {len(per)} files: " + ", ".join(f"{k} {v}" for k, v in sorted(per.items(), key=lambda x: -x[1])[:8]) if len(per) > 1 else ""
        print(f"... {len(hits)} hits{where}; the first 10 are shown, narrow the pattern")
        return hits
    for fp, n, before, line, after in shown:
        for i, x in enumerate(before, n - len(before)):
            print(f"{fp}:{i}  {_cut(x)}")
        m = rx.search(line)
        print(f"{fp}:{n}> {_cut(line, m and m.span())}")
        for i, x in enumerate(after, n + 1):
            print(f"{fp}:{i}  {_cut(x)}")
        if context:
            print("--")
    if not hits:
        if not regex and re.search(r"[|*+?^$\\\[(]|\.", pattern):      # seen live: grep("inline|call") looks for the bars themselves, "no hits" misled the model
            try:
                re.compile(pattern)
            except re.error:
                pass
            else:
                print(f"no hits for the text {pattern!r} as it is; taken as a regular expression:")
                return grep(pattern, path, True, context, max_hits, glob, ignore_case)
        print(f"no hits for {pattern!r} in {path}")
    return hits


def _hits(fp, rx, raw, context, room):
    """(line number, lines before, line, lines after) of every hit; the texts only for the first `room` hits."""
    dec = lambda x: x.decode("utf-8", "replace").rstrip("\r")
    with _bytes(fp) as b:
        if b"\0" in b[:4096]:
            return                                        # binary
        size, skip = len(b), 3 if b[:3] == b"\xef\xbb\xbf" else 0

        def around(a, e):
            before, after = [], []
            for _ in range(context):
                if a <= skip: break
                p = b.rfind(b"\n", skip, a - 1) + 1 or skip
                before.insert(0, dec(b[p:a - 1])); a = p
            for _ in range(context):
                if e + 1 >= size: break
                q = b.find(b"\n", e + 1); q = size if q == -1 else q
                after.append(dec(b[e + 1:q])); e = q
            return before, after
        line, pos, k = 1, skip, 0
        if raw is not None:                               # plain text: jump from hit to hit
            i = b.find(raw, skip)
            while i != -1:
                line += _newlines(b, pos, i); pos = i
                a = b.rfind(b"\n", skip, i) + 1 or skip
                e = b.find(b"\n", i); e = size if e == -1 else e
                k += 1
                if k <= room:
                    before, after = around(a, e); yield line, before, dec(b[a:e]), after
                else:
                    yield line, None, None, None
                i = b.find(raw, e)
            return
        a = skip
        while a < size or (a == size and size and b[size - 1:size] != b"\n" and a == skip):
            e = b.find(b"\n", a); e = size if e == -1 else e
            text = dec(b[a:e])
            if rx.search(text):
                k += 1
                if k <= room:
                    before, after = around(a, e); yield line, before, text, after
                else:
                    yield line, None, None, None
            line += 1; a = e + 1


def show(path, start=1, end=None):
    """Print lines start..end (1-based, inclusive), at most 120."""
    start = max(1, start)
    with _bytes(path) as b:
        total = _count_lines(b)
        end = min(end or start + 39, total, start + MAX_SHOW - 1)
        a = _line_start(b, start) if start <= total else None
        got = []
        while a is not None and start + len(got) <= end:
            e = b.find(b"\n", a); e = len(b) if e == -1 else e
            got.append(b[a:e].decode("utf-8", "replace").rstrip("\r").removeprefix("\ufeff")); a = e + 1
    for i, x in enumerate(got, start):
        print(f"{i:>6}| {_cut(x)}")
    if end < total or not got:
        print(f"... ({total} lines total)")
    return "\n".join(got)


def replace(path, old, new, count=1):
    """Replace text. count=1: `old` must occur exactly once; count='all': every occurrence."""
    old_n, new_n = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    if count == 1:
        n, line = 1, edit_once(path, old, new)
    else:
        text, nl, bom = _read(path)
        n = text.count(old_n)
        if n == 0:
            raise EditError(f"{path}: text not found; grep for a shorter unique piece first")
        if count != "all" and n != count:
            raise EditError(f"{path}: found {n} times, expected {count}")
        line = text.count("\n", 0, text.find(old_n)) + 1
        _write(path, text.replace(old_n, new_n), nl, bom)
    print(f"{path}: replaced {n}x at line {line} ({old_n.count(chr(10)) + 1} -> {new_n.count(chr(10)) + 1} lines)")
    return n


def replace_lines(path, start, end, new_text, expect=None):
    """Replace lines start..end (inclusive) with new_text. `expect`: text that line `start` must contain."""
    with _bytes(path) as b:
        total, crlf = _count_lines(b), _crlf(b)
        if not (1 <= start <= end <= total):
            raise EditError(f"{path}: bad range {start}-{end} (file has {total} lines)")
        a = _line_start(b, start)
        e = b.find(b"\n", a)
        first = b[a:len(b) if e == -1 else e].decode("utf-8", "replace")
        if expect is not None and expect not in first:
            raise EditError(f"{path}: line {start} is {_cut(first)!r}, does not contain {expect!r}; file changed? show() it again")
        z = _line_start(b, end + 1)
        z = len(b) if z is None else z
        closed = b[z - 1:z] == b"\n"
    new = new_text.replace("\r\n", "\n")
    if new and closed and not new.endswith("\n"):
        new += "\n"
    if new.endswith("\n") and not closed:
        new = new[:-1]
    _splice(path, a, z, (new.replace("\n", "\r\n") if crlf else new).encode("utf-8"))
    print(f"{path}: lines {start}-{end} replaced with {0 if not new_text else new.count(chr(10)) + (0 if closed else 1)} lines")


def insert(path, line, text):
    """Insert text before `line` (1-based); line=-1 appends at the end."""
    add = text.replace("\r\n", "\n")
    if not add.endswith("\n"):
        add += "\n"
    with _bytes(path) as b:
        total, crlf, size = _count_lines(b), _crlf(b), len(b)
        if line != -1 and not (1 <= line <= total + 1):
            raise EditError(f"{path}: line {line} out of range (1..{total + 1})")
        at = size if line == -1 else _line_start(b, line)
        at = size if at is None else at
        if at == size and size and b[size - 1:size] != b"\n":
            add = "\n" + add[:-1]                                         # the last line had no end: it still has none
        bom = 3 if at == 0 and b[:3] == b"\xef\xbb\xbf" else 0
    _splice(path, at + bom, at + bom, (add.replace("\n", "\r\n") if crlf else add).encode("utf-8"))
    print(f"{path}: inserted {len(add.strip(chr(10)).split(chr(10)))} lines at {'end' if line == -1 else f'line {line}'}")
