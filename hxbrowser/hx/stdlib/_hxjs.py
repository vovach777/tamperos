"""Finds functions, classes and sections in JavaScript and in the scripts of an HTML page. Used by hxtools."""
import re

KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "function", "with", "super", "do", "else", "new", "typeof", "await"}
_PRE_REGEX = set("(,=:[!&|?{};+-*%<>~^\n")
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.S | re.I)
_SECTION = re.compile(r"^[ \t]*(?://|/\*|<!--)[ \t]*[=\-─—#*]{3,}[ \t]*([^=\-─—#*\n].*?)[ \t]*(?:[=\-─—#*]{2,}.*)?$", re.M)


class Unbalanced(ValueError):
    pass


def mask(text, html=False):
    """Same-length text where strings, comments, regexes and (in HTML) everything outside scripts are blanked."""
    if not html:
        return _mask_js(text)
    out = ["\n" if c == "\n" else " " for c in text]
    for m in _SCRIPT.finditer(text):
        kind = re.search(r"type\s*=\s*[\"']?([^\"'\s>]+)", m.group(1), re.I)
        if kind and kind.group(1).lower() not in ("module", "text/javascript", "application/javascript"):
            continue                                  # importmap, JSON, shaders
        out[m.start(2):m.end(2)] = _mask_js(m.group(2))
    return "".join(out)


def _mask_js(s):
    out, i, n = list(s), 0, len(s)
    stack = []                                        # brace depth of every open ${ } of a template

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    def template(i):                                  # i: just after ` or after the } of ${ }
        a = i
        while i < n:
            if s[i] == "\\":
                i += 2
            elif s[i] == "`":
                blank(a, i + 1)
                return i + 1
            elif s.startswith("${", i):
                blank(a, i + 2)
                stack.append(0)
                return i + 2
            else:
                i += 1
        blank(a, n)
        return n

    prev = "\n"
    while i < n:
        c = s[i]
        if c in "\"'":
            j = i + 1
            while j < n and s[j] != c and s[j] != "\n":
                j += 2 if s[j] == "\\" else 1
            blank(i, j + 1)
            i, prev = j + 1, "x"
        elif c == "`":
            blank(i, i + 1)
            i, prev = template(i + 1), "x"
        elif s.startswith("//", i):
            j = s.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif s.startswith("/*", i):
            j = s.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == "/" and (prev in _PRE_REGEX or re.search(r"\b(return|typeof|case|of|in)\s*$", s[max(0, i - 12):i])):
            j, cls = i + 1, False
            while j < n and s[j] != "\n" and (cls or s[j] != "/"):
                if s[j] == "\\":
                    j += 1
                elif s[j] in "[]":
                    cls = s[j] == "["
                j += 1
            blank(i, j + 1)
            i, prev = j + 1, "x"
        elif stack and c == "}" and stack[-1] == 0:
            stack.pop()
            blank(i, i + 1)
            i, prev = template(i + 1), "x"
        else:
            if stack and c in "{}":
                stack[-1] += 1 if c == "{" else -1
            if not c.isspace():
                prev = c
            i += 1
    return "".join(out)


def pairs(code):
    """{position of an opening bracket: position of its closing one}; raises Unbalanced."""
    close, st, res = {"(": ")", "[": "]", "{": "}"}, [], {}
    for i, c in enumerate(code):
        if c in close:
            st.append((c, i))
        elif c in ")]}":
            if not st or close[st[-1][0]] != c:
                raise Unbalanced(f"unexpected {c!r} at line {code.count(chr(10), 0, i) + 1}")
            res[st.pop()[1]] = i
    if st:
        raise Unbalanced(f"{st[-1][0]!r} opened at line {code.count(chr(10), 0, st[-1][1]) + 1} is never closed")
    return res


_FUNC = re.compile(r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([\w$]+)\s*(\()")
_CLASS = re.compile(r"(?:export\s+)?(?:default\s+)?class\s+([\w$]+)[^{;]*(\{)")
_VAR = re.compile(r"(?:export\s+)?(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s+)?(?:function\s*\*?\s*[\w$]*\s*(\()|(\()|[\w$]+\s*=>)")
_METHOD = re.compile(r"(?<![\w$.])(?:(?:static|async|get|set)\s+)*\*?\s*(#?[\w$]+)\s*(\()")


def definitions(text, html=False):
    """[(start, end, kind, name)] in file order; start/end are character positions, end exclusive."""
    code = mask(text, html)
    br = pairs(code)
    found = []

    def body_after(paren):                            # "(" of the parameters -> end of the "{ }" after them
        k = br[paren] + 1
        while k < len(code) and code[k].isspace():
            k += 1
        return br[k] + 1 if k < len(code) and code[k] == "{" else None

    def arrow_end(k):                                 # after "=>": a block, or an expression up to ; or end of line
        while k < len(code) and code[k].isspace():
            k += 1
        if k < len(code) and code[k] == "{":
            return br[k] + 1
        while k < len(code) and code[k] not in ";\n":
            k = br[k] + 1 if k in br else k + 1
        return k

    for m in _FUNC.finditer(code):
        e = body_after(m.start(2))
        if e:
            found.append((m.start(), e, "function", m.group(1)))
    for m in _VAR.finditer(code):
        if m.group(2):
            e = body_after(m.start(2))
        else:
            k = br[m.start(3)] + 1 if m.group(3) else m.end() - 2
            a = re.compile(r"\s*=>").match(code, k)
            e = arrow_end(a.end()) if a else None
        if e:
            found.append((m.start(), e + (code[e:e + 1] == ";"), "const", m.group(1)))
    for m in _CLASS.finditer(code):
        a, e = m.start(2), br[m.start(2)] + 1
        found.append((m.start(), e, "class", m.group(1)))
        k = a + 1
        while k < e - 1:                              # only the class's own level
            if code[k].isspace():
                k += 1
                continue
            mm = _METHOD.match(code, k)
            if mm and mm.group(1) not in KEYWORDS:
                me = body_after(mm.start(2))
                if me:
                    found.append((mm.start(), me, "method", f"{m.group(1)}.{mm.group(1)}"))
                    k = me
                    continue
            k = br[k] + 1 if k in br else k + 1
    return sorted(set(found))


def sections(text):
    return [(m.start(), m.group(1).strip().removesuffix("*/").removesuffix("-->").strip()) for m in _SECTION.finditer(text)]


def tags(text):
    """The big parts of a page: head, style, body, scripts."""
    out = []
    for m in re.finditer(r"<(head|style|body|script)\b[^>]*>", text, re.I):
        e = re.compile(rf"</{m.group(1)}\s*>", re.I).search(text, m.end())
        out.append((m.start(), e.end() if e else m.end(), m.group(0)[:80]))
    return out
