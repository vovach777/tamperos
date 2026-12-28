"""EDIT when the old piece is not in the file letter for letter: forgive what a model loses when it copies, or show where it differs.

Forgiven: spaces at line ends, typographic quotes, dashes and spaces, one common shift of the indent. The place must still be the only one.
Lines the model did not change keep the bytes of the file. `t` is the hxtools module."""
import difflib
import re

CLASSES = ("\"“”„‟«»", "'‘’‚‛", "-‐‑‒–—―−", " \xa0\u2002\u2003\u2009\u202f")
FEW = 8                                                                    # letters and digits a piece needs to be looked for loosely


def _rx(s):
    return b"".join(next((b"(?:" + b"|".join(re.escape(x.encode()) for x in c) + b")" for c in CLASSES if ch in c), re.escape(ch.encode("utf-8")))
                    for ch in s)


def _indent(lines):
    return min((x[:len(x) - len(x.lstrip(" \t"))] for x in lines if x.strip()), key=len, default="")


def _ends(old, new):
    """Empty lines both pieces begin or end with say nothing about the place."""
    a = len(old) - len(old.lstrip("\n"))
    z = len(old) - len(old.rstrip("\n"))
    old = old.strip("\n")
    while a and new[:1] == "\n":
        a, new = a - 1, new[1:]
    while z and new[-1:] == "\n":
        z, new = z - 1, new[:-1]
    return old, new


def edit(t, path, old, new):
    """(line, what was forgiven) after the edit, or how many places fit when it is not one."""
    old, new = _ends(old, new)
    if sum(c.isalnum() for c in old) < FEW:
        return 0
    lines, tail = old.split("\n"), rb"[ \t]*"
    nl, end, lost = tail + rb"\r?\n", tail + rb"(?=\r?\n|\Z)", _indent(lines)
    plain = nl.join(_rx(x.rstrip()) for x in lines) + (end if old[-1:] in " \t" else b"")
    first = next(j for j, x in enumerate(lines) if x.strip())
    shifted = rb"^" + nl.join((b"" if not x.strip() else (rb"(?P<i>[ \t]*)" if j == first else rb"(?P=i)") + _rx(x[len(lost):].rstrip()))
                              for j, x in enumerate(lines)) + end
    with t._bytes(path) as b:
        for pattern in (plain, shifted):
            p, pos, hits = re.compile(pattern, re.M), 0, []
            while len(hits) < 9 and (m := p.search(b, pos)):
                pos = m.start() + 1
                hits.append((m.start(), m.end(), m.group(), m.group("i").decode() if pattern is shifted else lost))
                del m                                                      # it holds the mapped file
            if hits:
                break
        if len(hits) != 1:
            return len(hits)
        a, z, raw, has = hits[0]
        line, crlf = t._lines_of(b, [a])[0], b"\r\n" in raw or b"\n" not in raw and t._crlf(b)
        whole = a == 0 or b[a - 1:a] == b"\n"
        if not new and whole:                                              # whole lines removed: no empty line stays behind
            z += 2 if b[z:z + 2] == b"\r\n" else 1 if b[z:z + 1] == b"\n" else 0
    was, out, mine = raw.decode("utf-8").replace("\r\n", "\n").split("\n"), [], lines
    fresh = new.split("\n") if new else []
    if has != lost:
        if any(x.strip() and not x.startswith(lost) for x in fresh):
            return 0                                                       # no telling where such a line should stand
        mine, fresh = ([has + x[len(lost):] if x.strip() else x for x in y] for y in (mine, fresh))
    key = lambda y: [x.rstrip() for x in y]
    for tag, i, j, k, l in difflib.SequenceMatcher(None, key(mine), key(fresh), autojunk=False).get_opcodes():
        out += was[i:j] if tag == "equal" else fresh[k:l]
    t._splice(path, a, z, ("\r\n" if crlf else "\n").join(out).encode("utf-8"))
    why = ["отступ"] if has != lost else []
    why += ["пробелы в конце строк"] if any(x != y and x.rstrip() == y.rstrip() for x, y in zip(mine, was)) or len(was[-1]) > len(mine[-1]) else []
    why += ["кавычки, тире или пробелы другого вида"] if key(mine) != key(was) else []
    return line, ", ".join(why) or "пустые строки по краям"


def _window(t, b, start, count):
    a = t._line_start(b, start)
    if a is None:
        return []
    out = []
    while len(out) < count and a < len(b):
        z = b.find(b"\n", a)
        z = len(b) if z == -1 else z
        out.append(b[a:z].decode("utf-8", "replace").rstrip("\r"))
        a = z + 1
    return out


def differs(t, path, old):
    """Where the closest place of the file and the piece part, in words; "" if nothing in the file looks like it."""
    mine = _ends(old, "")[0].split("\n")
    order = sorted((j for j, x in enumerate(mine) if x.strip()), key=lambda j: -len(mine[j].strip()))[:6]
    with t._bytes(path) as b:
        votes = {}
        for j in order:
            at, n = t._find_all(b, mine[j].strip().encode("utf-8"), 20)
            for line in t._lines_of(b, at) if n <= 20 else []:
                votes[max(1, line - j)] = votes.get(max(1, line - j), 0) + 1
        if not votes and len(b) < 400_000:                                 # no line is right: the most similar one
            text = b[:].decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
            strip = [x.strip()[:300] for x in text]
            for j in order[:2]:
                near = difflib.get_close_matches(mine[j].strip()[:300], strip, 1, 0.7)
                if near:
                    votes[max(1, strip.index(near[0]) + 1 - j)] = 1
                    break
        best = None
        for start in sorted(votes, key=lambda s: (-votes[s], s))[:5]:
            have = _window(t, b, start, len(mine) + 8)
            same = lambda x: x.rstrip()
            ops = difflib.SequenceMatcher(None, [same(x) for x in mine], [same(x) for x in have], autojunk=False).get_opcodes()
            score = sum(j - i for tag, i, j, _, _ in ops if tag == "equal")
            if best is None or score > best[0]:
                best = score, start, have, ops
    if best is None:
        return ""
    _, start, have, ops = best
    rows, more = [], 0
    for n, (tag, i, j, k, l) in enumerate(ops):
        if tag == "equal" or tag == "insert" and n in (0, len(ops) - 1):
            continue
        if n == len(ops) - 1:                                              # the window is longer than the piece
            l = min(l, k + max(1, j - i))
        pairs = [(have[k + d] if k + d < l else None, mine[i + d] if i + d < j else None, start + k + d) for d in range(max(j - i, l - k))]
        for real, said, line in pairs:
            if real is not None and said is not None and (said.rstrip() == real.rstrip() or said is mine[0] and real.endswith(said) or said is mine[-1] and real.startswith(said)):
                continue                                                   # the piece begins or ends inside this line
            if len(rows) >= 3:
                more += 1
                continue
            d = next((q for q, (x, y) in enumerate(zip(real or "", said or "")) if x != y), min(len(real or ""), len(said or "")))
            show = lambda x: "`" + t._cut(x, (d, d + 40)) + "`"
            if said is None:
                rows.append(f"строка {line} есть в файле, а у тебя пропущена: {show(real)}")
            elif real is None:
                rows.append(f"этой строки в файле здесь нет: {show(said)}")
            else:
                rows.append(f"строка {line} в файле: {show(real)}\n  а у тебя: {show(said)}")
    if not rows:
        return ""
    return f"Самое похожее место начинается со строки {start}, расходится здесь:\n" + "\n".join(rows) + (f"\nи ещё расхождений: {more}" if more else "")
