"""A small Linux shell in Python, for the contract "rlm" where there is no bash: python pysh.py [--pipefail] 'command'. Stdlib only, never imported by hx.

It reads the Bash that models write (pipes, && ||, loops, if, case, functions, $( ), $(( )), globs, here-documents, redirections, &) and has the everyday tools
inside, with the output of the GNU ones. Any other command is started from PATH; python3 is the Python this runs in. The whole command is parsed before any of it
runs, and what is not supported ends with a message and code 2: a wrong answer that looks right would be worse than none.

Known differences: a regular expression takes the first alternative that fits, not the longest one (seen only with grep -o and s///); sort is by code point."""
import ast
import glob
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

NT = os.name == "nt"


class Unsupported(Exception):
    pass


class Usage(Exception):
    """A tool was called in a way it does not know."""


class Leave(Exception):
    def __init__(self, code): self.code = code


class Loop(Exception):
    def __init__(self, kind, n): self.kind, self.n = kind, n


class Return(Leave):
    pass


# ---- the parser. A word is a list of atoms: ("c", char) unquoted, ("q", text) quoted, ("v", name, op, word, quoted), ("s", tree, quoted), ("a", word, quoted)

OPS = ("&>>", "<<<", "<<-", "&&", "||", ";;", "|&", "&>", ">>", "<<", ">&", "<&", ">|", "<(", ">(", ";", "&", "|", "(", ")", "<", ">", "\n")
REDIR = {"&>>", "<<<", "<<-", "&>", ">>", "<<", ">&", "<&", ">|", "<", ">"}
WORDS = {"if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case", "esac", "{", "}", "!", "[[", "function", "select", "time", "in"}
NAME = re.compile(r"[A-Za-z_]\w*")


class Parser:
    def __init__(self, text):
        self.s, self.i, self.docs = text.replace("\r\n", "\n"), 0, []

    def fail(self, what=None):
        near = self.s[self.i:self.i + 20].split("\n")[0]
        raise SyntaxError(what or (f"syntax error near unexpected token `{near or 'newline'}'" if self.i < len(self.s) else "syntax error: unexpected end of file"))

    def blank(self):
        while self.i < len(self.s):
            if self.s[self.i] in " \t":
                self.i += 1
            elif self.s.startswith("\\\n", self.i):
                self.i += 2
            elif self.s[self.i] == "#":
                while self.i < len(self.s) and self.s[self.i] != "\n":
                    self.i += 1
            else:
                break

    def op(self):
        self.blank()
        return next((o for o in OPS if self.s.startswith(o, self.i)), None)

    def take(self, o):
        self.i += len(o)
        if o == "\n":
            for doc in self.docs:
                self.read_doc(doc)
            self.docs = []

    def read_doc(self, doc):
        end, strip, quoted, rows = doc["end"], doc["strip"], doc["quoted"], []
        while True:
            if self.i >= len(self.s):
                break                          # Bash warns and takes what there is
            j = self.s.find("\n", self.i)
            j = len(self.s) if j < 0 else j
            row, self.i = self.s[self.i:j], min(j + 1, len(self.s))
            row = row.lstrip("\t") if strip else row
            if row == end:
                break
            rows.append(row + "\n")
        text = "".join(rows)
        doc["word"] = [("q", text)] if quoted else Parser(text).inside(None)

    def newlines(self):
        while self.op() == "\n":
            self.take("\n")

    def peek(self):
        """The next bare word, if a reserved one"""
        self.blank()
        m = re.compile(r"[^\s;&|()<>'\"$`\\]+").match(self.s, self.i)
        end = m.end() if m else self.i
        return m[0] if m and m[0] in WORDS and (end >= len(self.s) or self.s[end] in " \t\n;&|()<>") else None

    def want(self, w):
        self.newlines()
        if self.peek() != w:
            self.fail()
        self.i += len(w)

    def program(self):
        tree = self.lists(())
        if self.i < len(self.s):
            self.fail()
        for doc in self.docs:
            self.read_doc(doc)
        return tree

    def lists(self, ends):
        """Up to one of the words in ends, a ) or ;; or the end"""
        out = []
        while True:
            self.newlines()
            if self.i >= len(self.s) or self.op() in (")", ";;") or self.peek() in ends:
                return ("list", out)
            node, o = self.and_or(), self.op()
            out.append((node, o == "&"))
            if o in (";", "&", "\n"):
                self.take(o)
            elif not (o in (")", ";;") or self.i >= len(self.s)):
                self.fail()

    def and_or(self):
        a = self.pipe()
        while self.op() in ("&&", "||"):
            o = self.op()
            self.take(o)
            self.newlines()
            a = (o, a, self.pipe())
        return a

    def pipe(self):
        no = False
        while self.peek() in ("!", "time"):
            if self.peek() == "time":
                raise Unsupported("time")
            self.i += 1
            no = not no
        parts = [self.command()]
        while self.op() in ("|", "|&"):
            if self.op() == "|&":
                parts[-1] = ("group", ("list", [(parts[-1], False)]), [("2", ">&", [("q", "1")])])
            self.take(self.op())
            self.newlines()
            parts.append(self.command())
        a = parts[0] if len(parts) == 1 else ("pipe", parts)
        return ("not", a) if no else a

    def redirs(self):
        out = []
        while True:
            self.blank()
            m = re.compile(r"\d+(?=[<>])").match(self.s, self.i)
            if m:
                self.i = m.end()
            o = self.op()
            if o in ("<(", ">("):
                raise Unsupported("process substitution " + o + ")")
            if o not in REDIR:
                return out
            out.append(self.redir(m[0] if m else "", o))

    def redir(self, fd, o):
        self.take(o)
        self.blank()
        at, w = self.i, self.word()
        if not w:
            self.fail()
        if o in ("<<", "<<-"):
            doc = {"end": "".join(x[1] for x in w if x[0] in "cq"), "strip": o == "<<-", "quoted": any(c in self.s[at:self.i] for c in "'\"\\"), "word": []}
            self.docs.append(doc)
            return fd, "<<", doc
        return fd, o, w

    def command(self):
        self.blank()
        w = self.peek()
        if self.op() == "(":
            if self.s.startswith("((", self.i):
                raise Unsupported("(( ))")
            self.take("(")
            body = self.lists(())
            if self.op() != ")":
                self.fail()
            self.take(")")
            return ("sub", body, self.redirs())
        if w == "{":
            self.i += 1
            body = self.lists(("}",))
            self.want("}")
            return ("group", body, self.redirs())
        if w == "if":
            self.i += 2
            arms, other = [], None
            while True:
                c = self.lists(("then",))
                self.want("then")
                arms.append((c, self.lists(("elif", "else", "fi"))))
                k = self.peek()
                if k == "else":
                    self.i += 4
                    other = self.lists(("fi",))
                    k = self.peek()
                if k == "elif":
                    self.i += 4
                    continue
                self.want("fi")
                return ("if", arms, other, self.redirs())
        if w in ("while", "until"):
            self.i += 5
            c = self.lists(("do",))
            return ("while", c, self.do(), w == "until", self.redirs())
        if w == "for":
            self.i += 3
            self.blank()
            m = NAME.match(self.s, self.i)
            if not m:
                raise Unsupported("for (( ))") if self.s.startswith("((", self.i) else SyntaxError("bad for loop variable")
            self.i, items = m.end(), None
            self.newlines()
            if self.peek() == "in":
                self.i += 2
                items = self.args()
            if self.op() == ";":
                self.take(";")
            return ("for", m[0], items, self.do(), self.redirs())
        if w == "case":
            self.i += 4
            self.blank()
            subject, arms = self.word(), []
            self.want("in")
            while True:
                self.newlines()
                if self.peek() == "esac":
                    break
                if self.op() == "(":
                    self.take("(")
                self.blank()
                pats = [self.word()]
                while self.op() == "|":
                    self.take("|")
                    self.blank()
                    pats.append(self.word())
                if self.op() != ")" or not all(pats):
                    self.fail()
                self.take(")")
                arms.append((pats, self.lists(("esac",))))
                if self.op() == ";;":
                    self.take(";;")
            self.want("esac")
            return ("case", subject, arms, self.redirs())
        if w == "[[":
            return self.cond()
        if w == "function":
            self.i += 8
            self.blank()
        m = re.compile(r"([A-Za-z_][\w-]*)[ \t]*\([ \t]*\)").match(self.s, self.i) or w == "function" and re.compile(r"([A-Za-z_][\w-]*)").match(self.s, self.i)
        if m:
            self.i = m.end()
            self.newlines()
            return ("func", m[1], self.command())
        if w:
            if w == "select":
                raise Unsupported("select")
            self.fail()
        return self.simple()

    def do(self):
        self.want("do")
        body = self.lists(("done",))
        self.want("done")
        return body

    def args(self):
        out = []
        while True:
            self.blank()
            w = self.word()
            if not w:
                return out
            out.append(w)

    def simple(self):
        sets, words, red = [], [], []
        while True:
            red += self.redirs()
            m = None if words else re.compile(r"([A-Za-z_]\w*)(\+?)=").match(self.s, self.i)
            if m:
                self.i = m.end()
                if self.s.startswith("(", self.i):
                    raise Unsupported("arrays")
                sets.append((m[1], bool(m[2]), self.word()))
                continue
            w = self.word()
            if not w:
                break
            words.append(w)
        if not (sets or words or red):
            self.fail()
        return ("cmd", sets, words, red)

    def cond(self):
        self.i += 2
        items = []
        while True:
            self.newlines()
            if self.s.startswith("]]", self.i):
                self.i += 2
                return ("cond", items, self.redirs())
            o = self.op()
            if o in ("&&", "||", "(", ")", "<", ">"):
                self.take(o)
                items.append(o)
                continue
            regex = bool(items) and isinstance(items[-1], list) and items[-1] == [("c", "="), ("c", "~")]
            w = self.word(regex)
            if not w:
                self.fail()
            items.append(w)

    def word(self, regex=False):
        out, depth = [], 0
        while self.i < len(self.s):
            c = self.s[self.i]
            if regex and c in "()|":
                depth += (c == "(") - (c == ")")
                out.append(("c", c))
                self.i += 1
                continue
            if c in " \t\n;&|()<>" and not (regex and depth and c in " <>"):
                break
            if c == "'":
                j = self.s.find("'", self.i + 1)
                if j < 0:
                    self.fail("unexpected EOF while looking for matching `''")
                out.append(("q", self.s[self.i + 1:j]))
                self.i = j + 1
            elif c == '"':
                self.i += 1
                out += [("q", ""), *self.inside('"')]
            elif self.s.startswith("$'", self.i):
                m = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S).match(self.s, self.i) or self.fail("unexpected EOF while looking for matching `''")
                out.append(("q", escapes(m[1], "c")[0]))
                self.i = m.end()
            elif c == "\\":
                if self.s[self.i + 1:self.i + 2] != "\n":
                    out.append(("q", self.s[self.i + 1:self.i + 2] or "\\"))
                self.i += 2
            elif c in "$`":
                out.append(self.dollar(False))
            else:
                out.append(("c", c))
                self.i += 1
        return out

    def inside(self, end):
        """The text of "..." or of a here-document"""
        out, text = [], ""
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == end:
                self.i += 1
                return [*out, ("q", text)]
            if c == "\\" and self.i + 1 < len(self.s):
                n = self.s[self.i + 1]
                text += "" if n == "\n" else n if n in "$`\\" or n == end else c + n
                self.i += 2
            elif c in "$`":
                out += [("q", text), self.dollar(True)]
                text = ""
            else:
                text += c
                self.i += 1
        if end:
            self.fail(f"unexpected EOF while looking for matching `{end}'")
        return [*out, ("q", text)]

    def dollar(self, quoted):
        s = self.s
        if s[self.i] == "`":
            m = re.compile(r"`((?:[^`\\]|\\.)*)`", re.S).match(s, self.i) or self.fail("unexpected EOF while looking for matching ``'")
            self.i = m.end()
            return ("s", Parser(re.sub(r"\\([\\`$])", r"\1", m[1])).program(), quoted)
        if s.startswith("$((", self.i):
            depth, j = 0, self.i + 1
            while j < len(s):
                depth += (s[j] == "(") - (s[j] == ")")
                j += 1
                if not depth:
                    break
            if s[j - 2:j] == "))":
                text, self.i = s[self.i + 3:j - 2], j
                return ("a", Parser(text).inside(None), quoted)
        if s.startswith("$(", self.i):
            self.i += 2
            keep, self.docs = self.docs, []
            tree = self.lists(())
            if self.op() != ")":
                self.fail()
            self.i += 1
            self.docs = keep
            return ("s", tree, quoted)
        if s.startswith("${", self.i):
            m = re.compile(r"\$\{(#?)([A-Za-z_]\w*|[0-9@*#?$!])(:-|:=|:\+|:\?|:(?=[\d ({$-])|-|=|\+|\?|##?|%%?|//?|(?=\}))").match(s, self.i)
            if not m:
                raise Unsupported(s[self.i:self.i + 20].split("}")[0] + "}")
            self.i, o, w = m.end(), "#len" if m[1] else m[3], []
            while self.i < len(s) and s[self.i] != "}":
                c = s[self.i]
                if c == "'" and not quoted or c == '"':
                    j = self.i
                    self.i += 1
                    if c == '"':
                        w += self.inside('"')
                    else:
                        self.i = s.index("'", j + 1) + 1
                        w.append(("q", s[j + 1:self.i - 1]))
                elif c == "\\":
                    w.append(("q", s[self.i + 1:self.i + 2]))
                    self.i += 2
                elif c in "$`":
                    w.append(self.dollar(quoted))
                else:
                    w.append(("c", c))
                    self.i += 1
            if self.i >= len(s):
                self.fail("unexpected EOF while looking for matching `}'")
            self.i += 1
            return ("v", m[2], o, w, quoted)
        m = re.compile(r"\$([A-Za-z_]\w*|[0-9@*#?$!])").match(s, self.i)
        if not m:
            self.i += 1
            return ("q" if quoted else "c", "$")
        self.i = m.end()
        return ("v", m[1], "", [], quoted)


def escapes(s, how):
    """The backslash sequences of echo -e ("e"), printf ("p") and $'' ("c"); (text, whether \\c said to stop)"""
    names = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\\": "\\", "e": "\033", "E": "\033", **({"'": "'", '"': '"', "?": "?"} if how != "e" else {})}
    out, i, raw = "", 0, bytearray()

    def flush():
        nonlocal out
        out += raw.decode("utf-8", "surrogateescape")
        raw.clear()
    while i < len(s):
        m = re.compile(r"\\(?:x([0-9a-fA-F]{1,2})|" + (r"0([0-7]{0,3})" if how == "e" else r"([0-7]{1,3})") + r"|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|(.))", re.S).match(s, i)
        if m and (m[1] or m[2] is not None):
            raw.append(int(m[1], 16) if m[1] else int(m[2] or "0", 8) & 255)
        else:
            flush()
            if not m:
                out += s[i]
            elif m[3] or m[4]:
                out += chr(int(m[3] or m[4], 16))
            elif m[5] == "c" and how != "c":
                return out, True
            else:
                out += names.get(m[5], "\\" + m[5])
        i = m.end() if m else i + 1
    flush()
    return out, False


# ---- running

class State:
    def __init__(self, env, cwd, args=("bash",)):
        self.vars, self.exported, self.cwd, self.args, self.funcs = dict(env), set(env), cwd, list(args), {}
        self.code, self.opts, self.jobs, self.last, self.pid, self.calm, self.locals = 0, set(), [], "", None, 0, []

    def copy(self):
        n = State({}, self.cwd, self.args)
        n.vars, n.exported, n.funcs, n.code, n.opts, n.last, n.calm = dict(self.vars), set(self.exported), dict(self.funcs), self.code, set(self.opts), self.last, self.calm
        return n

    def env(self):
        return {k: v for k, v in self.vars.items() if k in self.exported}

    def path(self, p):
        if NT:
            p = os.devnull if p == "/dev/null" else tempfile.gettempdir() + p[4:] if p == "/tmp" or p.startswith("/tmp/") else p
        return os.path.join(self.cwd, p)

    def get(self, name):
        if name.isdigit():
            return self.args[int(name)] if int(name) < len(self.args) else None
        if name in ("@", "*"):
            return " ".join(self.args[1:]) if len(self.args) > 1 else None
        if name == "!":
            if callable(self.last):
                self.last = self.last()
            return self.last
        return {"#": str(len(self.args) - 1), "?": str(self.code), "$": str(os.getpid())}.get(name, self.vars.get(name))


class IO:
    """The three descriptors of a command; a tool writes text and bytes through it."""

    def __init__(self, fds):
        self.fds, self.buf, self.left = list(fds), bytearray(), b""

    def out(self, x):
        self.buf += x.encode("utf-8", "surrogateescape") if isinstance(x, str) else x
        if len(self.buf) >= 4096:              # as GNU tools do: `grep x big | head` ends with 141
            self.flush()

    def err(self, x):
        self.flush()
        put(self.fds[2], (x + "\n").encode("utf-8", "surrogateescape"))

    def flush(self):
        data, self.buf = bytes(self.buf), bytearray()
        put(self.fds[1], data)


def put(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def reader(fd):
    return open(fd, "rb", closefd=False)


def split_ifs(text, ifs):
    """Fields of an unquoted expansion: (starts with a break, fields, ends with a break)"""
    soft = "".join(c for c in ifs if c in " \t\n")
    hard = "".join(c for c in ifs if c not in " \t\n")
    if not hard:
        parts = [x for x in re.split(f"[{re.escape(soft)}]+", text) if x] if soft else [text]
        return bool(soft and text[:1] in soft), parts, bool(soft and text[-1:] in soft)
    gap = f"[{re.escape(soft)}]" if soft else "(?!)"
    parts = re.split(f"(?:{gap})*[{re.escape(hard)}](?:{gap})*|{gap}+", text.strip(soft) if soft else text)
    if parts and not parts[-1]:
        parts.pop()
    return bool(soft and text[:1] in soft), parts, text[-1:] in ifs


def braces(w):
    """{a,b} and {1..5}, over unquoted characters only"""
    for i, x in enumerate(w):
        if x != ("c", "{") or i and w[i - 1] == ("c", "$"):
            continue
        depth, cuts = 0, [i]
        for j in range(i, len(w)):
            if w[j] == ("c", "{"):
                depth += 1
            elif w[j] == ("c", "}"):
                depth -= 1
                if not depth:
                    break
            elif w[j] == ("c", ",") and depth == 1:
                cuts.append(j)
        else:
            continue
        cuts.append(j)
        if len(cuts) > 2:
            mid = [w[a + 1:b] for a, b in zip(cuts, cuts[1:])]
        else:
            t = "".join(y[1] if y[0] == "c" else "\0" for y in w[i + 1:j])
            m = re.fullmatch(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([A-Za-z])\.\.([A-Za-z])", t)
            if not m:
                continue
            a, b = (int(m[1]), int(m[2])) if m[1] else (ord(m[4]), ord(m[5]))
            step = abs(int(m[3] or 1)) or 1
            wide = max(len(m[1]), len(m[2])) if m[1] and re.match(r"-?0\d", m[1]) or m[1] and re.match(r"-?0\d", m[2]) else 0
            mid = [[("c", c) for c in (str(n).zfill(wide) if m[1] else chr(n))] for n in range(a, b + (1 if b >= a else -1), step if b >= a else -step)]
        return [w[:i] + m1 + r for m1 in mid for r in braces(w[j + 1:])] if len(cuts) == 2 else [w[:i] + m2 + r for m1 in mid for m2 in braces(m1) for r in braces(w[j + 1:])]
    return [w]


def pattern(chars, greedy=True):
    """A glob as a regular expression; chars: (char, quoted)"""
    out, i, many = "", 0, ".*" if greedy else ".*?"
    while i < len(chars):
        c, q = chars[i]
        if q or c not in "*?[":
            out += re.escape(c)
        elif c == "[":
            j = i + 1
            if j < len(chars) and chars[j][0] in "!^":
                j += 1
            j += j < len(chars) and chars[j][0] == "]"
            while j < len(chars) and chars[j][0] != "]":
                j = next((k + 1 for k in range(j + 2, len(chars)) if chars[k][0] == "]" and chars[k - 1][0] == ":"), j) if chars[j][0] == "[" and j + 1 < len(chars) and chars[j + 1][0] == ":" else j + 1
            if j >= len(chars):
                out += r"\["
            else:
                body = "".join(x for x, _ in chars[i + 1:j])
                out += "[" + ("^" if body[0] in "!^" else "") + klass(body[1:] if body[0] in "!^" else body) + "]"
                i = j
        else:
            out += many if c == "*" else "."
        i += 1
    return out


POSIX = {"alpha": r"^\W\d_", "digit": r"\d", "alnum": r"^\W_", "upper": "A-Z", "lower": "a-z", "space": r"\s", "blank": r" \t", "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"), "xdigit": "0-9a-fA-F",
         "print": r"\x20-\x7e\x80-\U0010ffff", "graph": r"\x21-\x7e\x80-\U0010ffff", "cntrl": r"\x00-\x1f\x7f", "word": r"\w"}
POSIX.update(alpha="A-Za-z\u00aa-\U0010ffff", alnum="0-9A-Za-z\u00aa-\U0010ffff")


def klass(body):
    """The inside of [...]: a backslash is a plain character there, [:name:] is a class"""
    def one(m):
        if m[1]:
            if m[1] not in POSIX:
                raise Usage("Invalid character class name")
            return POSIX[m[1]]
        return "\\" + m[0]
    return re.sub(r"\[:(\w+):\]|[\\\[\]&~|^]", one, body)


class Shell:
    def __init__(self, state):
        self.st = state

    # -- words

    def fields(self, w, st, io):
        out = []
        for x in braces(w):
            for f in self.split(x, st, io):
                out += self.glob(f, st)
        return out

    def split(self, w, st, io, whole=False):
        """Fields as lists of (char, quoted); whole: no splitting"""
        out, cur, some = [], [], False
        if not whole and not st.args[1:] and any(x[0] == "v" and x[1] == "@" and x[-1] for x in w) and all(x == ("q", "") or x[0] == "v" and x[1] == "@" for x in w):
            return []                          # "$@" without arguments is no word at all
        if w and w[0] == ("c", "~"):
            n = next((i for i, x in enumerate(w) if x == ("c", "/")), len(w))
            if n == 1:
                w = [("q", st.vars.get("HOME") or os.path.expanduser("~")), *w[1:]]
        for x in w:
            if x[0] == "c":
                cur.append((x[1], False))
                some = True
                continue
            if x[0] == "q":
                cur += [(c, True) for c in x[1]]
                some = True
                continue
            quoted = x[-1]
            if x[0] == "v" and x[1] in "@*" and not x[2] and not whole and (x[1] == "@" or not quoted):
                many = st.args[1:]
                if quoted:
                    for i, a in enumerate(many):
                        if i:
                            out.append(cur)
                            cur = []
                        cur += [(c, True) for c in a]
                        some = True
                    continue
            text = self.value(x, st, io)
            if isinstance(text, list):         # the word of ${x:-word}
                got = self.split(text, st, io, whole)
                for i, f in enumerate(got):
                    if i:
                        out.append(cur)
                        cur = []
                    cur += [(c, q or quoted) for c, q in f]
                    some = True
                continue
            if quoted or whole:
                cur += [(c, quoted) for c in text]
                some = some or quoted or bool(text)
                continue
            if not text:
                continue
            first, parts, last = split_ifs(text, st.vars.get("IFS", " \t\n"))
            if first and some:
                out.append(cur)
                cur, some = [], False
            for i, p in enumerate(parts):
                if i:
                    out.append(cur)
                    cur = []
                cur += [(c, False) for c in p]
                some = True
            if last and some:
                out.append(cur)
                cur, some = [], False
        if some or whole:
            out.append(cur)
        return out

    def chars(self, w, st, io):
        return self.split(w, st, io, True)[0]

    def text(self, w, st, io):
        return "".join(c for c, _ in self.chars(w, st, io))

    def glob(self, f, st):
        plain = "".join(c for c, _ in f)
        if not any(c in "*?[" and not q for c, q in f) or "noglob" in st.opts:
            return [plain]
        pat = "".join(glob.escape(c) if q else c for c, q in f)
        found = sorted(glob.glob(pat if not NT else st.path(pat) if pat.startswith("/tmp/") else pat, root_dir=st.cwd))
        return [x.replace("\\", "/") if NT else x for x in found] or [plain]

    def value(self, x, st, io):
        if x[0] == "a":
            return str(arith(self.text(x[1], st, io), st))
        if x[0] == "s":
            r, w = os.pipe()
            got = []
            t = threading.Thread(target=lambda: got.append(reader(r).read()), daemon=True)
            t.start()
            try:
                st.code = self.sub(x[1], st.copy(), [io.fds[0], w, io.fds[2]])
            finally:
                os.close(w)
                t.join()
                os.close(r)
            return got[0].replace(b"\0", b"").decode("utf-8", "surrogateescape").rstrip("\n")
        _, name, op, w, quoted = x
        v = st.get(name)
        if op == "#len":
            return str(len(v or "") if name not in "@*" else len(st.args) - 1)
        if v is None and op.lstrip(":") not in ("-", "=", "+", "?") and "nounset" in st.opts and name not in "@*!":
            io.err(f"bash: line 1: {name}: unbound variable")
            raise Leave(127)
        none = v is None or op.startswith(":") and v == ""
        if op in ("", None):
            return v or ""
        if op in (":-", "-", ":=", "="):
            if not none:
                return v
            if "=" in op:
                st.vars[name] = self.text(w, st, io)
                return st.vars[name]
            return w
        if op in (":+", "+"):
            return "" if none else w
        if op in (":?", "?"):
            if none:
                io.err(f"bash: line 1: {name}: " + (self.text(w, st, io) or "parameter null or not set"))
                raise Leave(127)
            return v
        v = v or ""
        if op == ":":
            a, _, b = self.text(w, st, io).partition(":")
            a = arith(a, st)
            a = max(0, len(v) + a) if a < 0 else a
            if not b:
                return v[a:]
            b = arith(b, st)
            return v[a:a + b] if b >= 0 else v[a:b]
        if op in ("#", "##"):
            m = re.match(pattern(self.chars(w, st, io), op == "##"), v, re.S)
            return v[m.end():] if m else v
        if op in ("%", "%%"):
            rx = re.compile(pattern(self.chars(w, st, io)) + r"\Z", re.S)
            for i in range(len(v), -1, -1) if op == "%" else range(len(v) + 1):
                if rx.match(v, i):
                    return v[:i]
            return v
        cut = next((i for i, a in enumerate(w) if a == ("c", "/")), len(w))
        old, new = self.chars(w[:cut], st, io), self.text(w[cut + 1:], st, io)
        if not old:
            return v
        lead = old[0][0] if old[0] in (("#", False), ("%", False)) and op == "/" else ""
        rx = pattern(old[1:] if lead else old)
        return re.sub(("" if lead != "#" else r"\A") + "(?:" + rx + ")" + (r"\Z" if lead == "%" else ""), lambda m: new, v, count=0 if op == "//" else 1, flags=re.S)

    # -- commands

    def sub(self, tree, st, fds):
        """A subshell: its exits stay inside"""
        try:
            return self.run(tree, st, fds)
        except Leave as e:
            return e.code
        except Loop:
            return 0
        except BrokenPipeError:
            return 141

    def redirect(self, red, st, fds):
        """(new descriptors, those to close)"""
        fds, mine = list(fds), []
        try:
            for fd, o, w in red:
                io = IO(fds)
                if o == "<<":
                    text = self.text(w["word"], st, io)
                elif o == "<<<":
                    text = self.text(w, st, io) + "\n"
                if o in ("<<", "<<<"):
                    f = tempfile.TemporaryFile()
                    f.write(text.encode("utf-8", "surrogateescape"))
                    f.seek(0)
                    n = os.dup(f.fileno())
                    f.close()
                    mine.append(n)
                    fds[0] = n
                    continue
                name = self.text(w, st, io)
                if int(fd or 0) > 2:
                    raise Unsupported(f"file descriptor {fd}")
                if o in (">&", "<&") and re.fullmatch(r"[012]", name):
                    fds[int(fd or (1 if o == ">&" else 0))] = fds[int(name)]
                    continue
                if o == "<&" or name == "-" and o == ">&":
                    raise Unsupported(f"{o}{name}")
                mode = os.O_RDONLY if o == "<" else os.O_WRONLY | os.O_CREAT | (os.O_APPEND if ">>" in o else os.O_TRUNC)
                n = os.open(st.path(name), mode | getattr(os, "O_BINARY", 0), 0o666)
                mine.append(n)
                if o in ("&>", "&>>") or o == ">&" and not fd:
                    fds[1] = fds[2] = n
                else:
                    fds[int(fd or (0 if o == "<" else 1))] = n
            return fds, mine
        except BaseException as e:
            for n in mine:
                os.close(n)
            if isinstance(e, OSError):
                raise Usage(f"bash: line 1: {name}: {e.strerror}") from None
            raise

    def run(self, node, st, fds):
        kind = node[0]
        if kind == "list":
            for x, bg in node[1]:
                if bg:
                    st.code = self.background(x, st, fds)
                    continue
                st.code = self.run(x, st, fds)
                if st.code and "errexit" in st.opts and not st.calm and x[0] not in ("&&", "||", "not", "if", "while", "for", "case", "group"):
                    raise Leave(st.code)
            return st.code if node[1] else 0
        if kind in ("&&", "||"):
            code = st.code = self.calmly(node[1], st, fds)
            if bool(code) == (kind == "||"):
                code = st.code = self.run(node[2], st, fds)
                last = node[2]
                if code and "errexit" in st.opts and not st.calm and last[0] in ("cmd", "pipe", "sub", "cond"):
                    raise Leave(code)
            return code
        if kind == "not":
            return int(not self.calmly(node[1], st, fds))
        if kind == "pipe":
            return self.pipe(node[1], st, fds)
        if kind == "func":
            st.funcs[node[1]] = node[2]
            return 0
        if kind == "cmd":
            return self.simple(node, st, fds)
        try:
            fds, mine = self.redirect(node[-1], st, fds)
        except Usage as e:
            IO(fds).err(str(e))
            return 1
        try:
            return self.compound(node, st, fds)
        finally:
            for n in mine:
                os.close(n)

    def calmly(self, node, st, fds):
        """Where a failure is an answer: set -e does not end the script"""
        st.calm += 1
        try:
            return self.run(node, st, fds)
        finally:
            st.calm -= 1

    def compound(self, node, st, fds):
        kind, code = node[0], 0
        if kind == "sub":
            return self.sub(node[1], st.copy(), fds)
        if kind == "group":
            return self.run(node[1], st, fds)
        if kind == "cond":
            return int(not self.cond(node[1], st, IO(fds)))
        if kind == "if":
            for c, body in node[1]:
                if not self.calmly(c, st, fds):
                    return self.run(body, st, fds)
            return self.run(node[2], st, fds) if node[2] else 0
        if kind == "case":
            v = self.text(node[1], st, IO(fds))
            for pats, body in node[2]:
                if any(re.fullmatch(pattern(self.chars(p, st, IO(fds))), v, re.S) for p in pats):
                    return self.run(body, st, fds)
            return 0
        items = iter(st.args[1:] if node[2] is None else [y for x in node[2] for y in self.fields(x, st, IO(fds))]) if kind == "for" else None
        while True:
            if kind == "for":
                x = next(items, None)
                if x is None:
                    return code
                st.vars[node[1]] = x
                body = node[3]
            else:
                if bool(self.calmly(node[1], st, fds)) != node[3]:
                    return code
                body = node[2]
            try:
                code = self.run(body, st, fds)
            except Loop as e:
                code = 0
                if e.n > 1:
                    raise Loop(e.kind, e.n - 1) from None
                if e.kind == "break":
                    return 0

    def cond(self, items, st, io):
        pos = 0

        def peek():
            return items[pos] if pos < len(items) else None

        def raw(w):
            return "".join(x[1] for x in w if x[0] == "c") if isinstance(w, list) and all(x[0] == "c" for x in w) else w if isinstance(w, str) else None

        def either():
            nonlocal pos
            a = both()
            while peek() == "||":
                pos += 1
                b = both()
                a = a or b
            return a

        def both():
            nonlocal pos
            a = one()
            while peek() == "&&":
                pos += 1
                b = one()
                a = a and b
            return a

        def one():
            nonlocal pos
            if raw(peek()) == "!":
                pos += 1
                return not one()
            if peek() == "(":
                pos += 1
                a = either()
                pos += 1
                return a
            if peek() is None or isinstance(peek(), str) and peek() in (")", "&&", "||"):
                raise Usage("bash: line 1: syntax error in [[ ]]")
            w = items[pos]
            pos += 1
            if re.fullmatch("-[a-zA-Z]", raw(w) or "") and isinstance(peek(), list):
                v = self.text(items[pos], st, io)
                pos += 1
                return test([raw(w), v], st)
            a, o = self.text(w, st, io), raw(peek())
            if o is None or o in ("&&", "||", ")"):
                return bool(a)
            if pos + 1 >= len(items):
                raise Usage("bash: line 1: syntax error in [[ ]]")
            b = self.chars(items[pos + 1], st, io)
            pos += 2
            text = "".join(c for c, _ in b)
            if o in ("==", "=", "!="):
                return bool(re.fullmatch(pattern(b), a, re.S)) == (o != "!=")
            if o == "=~":
                return bool(re.search(regex("".join("\\" + c if q and not c.isalnum() else c for c, q in b), True), a))
            if o in ("<", ">"):
                return a < text if o == "<" else a > text
            if o in ("-eq", "-ne", "-lt", "-le", "-gt", "-ge"):
                return compare(o, arith(a, st), arith(text, st))
            return test([a, o, text], st)
        got = either()
        if pos < len(items):
            raise Usage("bash: line 1: syntax error in [[ ]]")
        return got

    def pipe(self, parts, st, fds):
        codes, threads, source = [0] * len(parts), [], fds[0]

        def part(i, node, inp, out, state):
            try:
                codes[i] = self.sub(node, state, [inp, out, fds[2]])
            except (Unsupported, Usage) as e:
                put(fds[2], f"{e}\n".encode())
                codes[i] = 2
            finally:
                for n, keep in ((inp, fds[0]), (out, fds[1])):
                    if n != keep:
                        os.close(n)
        for i, node in enumerate(parts):
            r, w = os.pipe() if i + 1 < len(parts) else (None, fds[1])
            threads.append(threading.Thread(target=part, args=(i, node, source, w, st.copy()), daemon=True))
            source = r
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return next((c for c in reversed(codes) if c), 0) if "pipefail" in st.opts else codes[-1]

    def background(self, node, st, fds):
        s, known, null = st.copy(), threading.Event(), os.open(os.devnull, os.O_RDONLY)
        fds = [null, os.dup(fds[1]), os.dup(fds[2])]
        s.pid = known

        def work():
            try:
                s.code = self.sub(node, s, fds)
            except (Unsupported, Usage) as e:
                put(fds[2], f"{e}\n".encode())
                s.code = 2
            finally:
                known.set()
                for n in fds:
                    os.close(n)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        st.jobs.append((t, s))

        def pid():
            known.wait(5)
            return str(getattr(known, "pid", 0) or 0)
        st.last = pid
        return 0

    def simple(self, node, st, fds):
        _, sets, words, red = node
        io = IO(fds)
        mine, saved = [], None
        try:
            before = st.code
            st.code = 0
            args = []
            st.code = before
            for w in words:
                args += self.fields(w, st, io)
            if not args:
                st.code = 0
            new = {}
            for name, more, w in sets:
                new[name] = (st.vars.get(name, "") if more else "") + self.text(w, st, io)
                if not args:
                    st.vars[name] = new[name]
            fds, mine = self.redirect(red, st, fds)
            if not args:
                return st.code
            io = IO(fds)
            if new:
                saved = {k: (st.vars.get(k), k in st.exported) for k in new}
                st.vars.update(new)
                st.exported |= set(new)
            if args[0] in st.funcs:
                return self.call(args, st, fds)
            tool = TOOLS.get(args[0].rsplit("/", 1)[-1] if args[0].startswith(("/bin/", "/usr/bin/")) else args[0])
            if tool is None:
                return self.start(args, st, fds)
            try:
                code = tool(self, st, io, args)
                io.flush()
                return code or 0
            except BrokenPipeError:
                raise
            except OSError as e:
                io.err(f"{args[0]}: {e.filename or ''}: {e.strerror}")
                return 1
            except re.error as e:
                io.err(f"{args[0]}: Invalid regular expression: {e}")
                return 2
        except Usage as e:
            io.err(str(e) if str(e).startswith("bash:") or not words else f"{args[0]}: {e}")
            return 1 if str(e).startswith("bash:") else 2
        finally:
            for k, (v, out) in (saved or {}).items():
                st.vars.pop(k, None)
                if v is not None:
                    st.vars[k] = v
                if not out:
                    st.exported.discard(k)
            for n in mine:
                os.close(n)

    def call(self, args, st, fds):
        keep, st.args = st.args, [st.args[0], *args[1:]]
        st.locals.append({})
        try:
            return self.run(st.funcs[args[0]], st, fds)
        except Return as e:
            return e.code
        finally:
            for k, v in st.locals.pop().items():
                if v is None:
                    st.vars.pop(k, None)
                else:
                    st.vars[k] = v
            st.args = keep

    def start(self, args, st, fds):
        name, env = args[0], st.env()
        if name in ("python3", "python") or re.fullmatch(r"/usr/(local/)?bin/python3?", name):
            exe = sys.executable
        elif "/" in name or NT and "\\" in name:
            exe = st.path(name)
            exe = exe + ".exe" if NT and not os.path.exists(exe) and os.path.exists(exe + ".exe") else exe
            if os.path.isdir(exe):
                IO(fds).err(f"bash: line 1: {name}: Is a directory")
                return 126
            if not os.path.exists(exe):
                IO(fds).err(f"bash: line 1: {name}: No such file or directory")
                return 127
        else:
            exe = shutil.which(name, path=os.pathsep.join(os.path.join(st.cwd, p) for p in env.get("PATH", os.defpath).split(os.pathsep)))
            if not exe:
                IO(fds).err(f"bash: line 1: {name}: command not found")
                return 127
        if NT:
            args = [args[0], *(st.path(x) if x == "/dev/null" or x.startswith("/tmp/") else x for x in args[1:])]
        try:
            with open(exe, "rb") as f:
                top = f.read(200).split(b"\n")[0]
        except OSError:
            top = b""
        if top.startswith(b"#!") and re.search(rb"[/ ](ba|da)?sh\b", top) and (NT or os.access(exe, os.X_OK)):
            return t_bash(self, st, IO(fds), ["bash", args[0] if "/" in args[0] else exe, *args[1:]])
        try:
            p = subprocess.Popen([args[0] if exe != sys.executable else exe, *args[1:]], executable=exe, cwd=st.cwd, env=env, stdin=fds[0], stdout=fds[1], stderr=fds[2])
        except OSError as e:
            IO(fds).err(f"bash: line 1: {name}: {e.strerror}")
            return 126
        if st.pid is not None and not st.pid.is_set():
            st.pid.pid = p.pid
            st.pid.set()
        code = p.wait()
        if code < 0 and -code not in (signal.SIGINT, getattr(signal, "SIGPIPE", 13)):
            what = {6: "Aborted", 8: "Floating point exception", 9: "Killed", 11: "Segmentation fault", 15: "Terminated"}.get(-code, f"Signal {-code}")
            IO(fds).err(f"bash: line 1: {p.pid} {what}")
        return 128 - code if code < 0 else code


def arith(text, st):
    """$(( )) without assignments"""
    if re.search(r"\+\+|--(?=\s*[A-Za-z_])|(?<![=!<>])=(?!=)", text):
        raise Unsupported(f"assignment in $(({text}))")
    text = re.sub(r"0[xX][0-9a-fA-F]+|\b0[0-7]+\b|\d+|[A-Za-z_]\w*", lambda m: str(int(m[0], 8)) if re.fullmatch(r"0[0-7]+", m[0]) else str(int(m[0], 0)) if m[0][0].isdigit() else f"({arith(st.vars.get(m[0]) or '0', st)})", text.strip())
    if "?" in text:
        m = re.fullmatch(r"([^?]+)\?([^:?]+):([^:?]+)", text)
        if not m:
            raise Unsupported(f"$(({text}))")
        return arith(m[2] if arith(m[1], st) else m[3], st)
    text = re.sub(r"!(?!=)", " not ", text.replace("&&", " and ").replace("||", " or "))

    def go(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, int):
            return n.value
        if isinstance(n, ast.UnaryOp):
            v = go(n.operand)
            return int(not v) if isinstance(n.op, ast.Not) else {ast.USub: -v, ast.UAdd: v, ast.Invert: ~v}[type(n.op)]
        if isinstance(n, ast.BoolOp):
            return int(all(map(go, n.values)) if isinstance(n.op, ast.And) else any(map(go, n.values)))
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            a, b = go(n.left), go(n.comparators[0])
            return int({ast.Lt: a < b, ast.LtE: a <= b, ast.Gt: a > b, ast.GtE: a >= b, ast.Eq: a == b, ast.NotEq: a != b}[type(n.ops[0])])
        if isinstance(n, ast.BinOp):
            a, b, o = go(n.left), go(n.right), type(n.op)
            if o in (ast.Div, ast.Mod):
                if not b:
                    raise Usage("bash: line 1: division by 0")
                q = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
                return q if o is ast.Div else a - b * q
            if o is ast.Pow and (b < 0 or b > 64) or o in (ast.LShift, ast.RShift) and not 0 <= b < 64:
                raise KeyError
            v = {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Pow: lambda: a ** b, ast.LShift: lambda: a << b, ast.RShift: lambda: a >> b,
                 ast.BitAnd: lambda: a & b, ast.BitOr: lambda: a | b, ast.BitXor: lambda: a ^ b}[o]()
            return (v + (1 << 63)) % (1 << 64) - (1 << 63)
        raise KeyError
    try:
        return go(ast.parse(text or "0", mode="eval").body)
    except (SyntaxError, KeyError, ValueError):
        raise Usage(f"bash: line 1: {text}: syntax error in expression") from None


# ---- regular expressions of grep and sed

def regex(p, ere):
    """A POSIX pattern, basic or extended, with the GNU additions, as Python's"""
    out, i, n, start = "", 0, len(p), True
    while i < n:
        c, two = p[i], p[i:i + 2]
        if c == "[":
            j = i + 1 + (p[i + 1:i + 2] == "^")
            j += p[j:j + 1] == "]"
            while j < n and p[j] != "]":
                k = p.find(":]", j + 2) if p.startswith("[:", j) else -1
                j = k + 2 if k > 0 else j + 1
            if j >= n:
                raise Usage("Unmatched [, [^, [:, [., or [=")
            no, body = p[i + 1] == "^", p[i + 1:j]
            out += "[" + ("^" if no else "") + klass(body[1:] if no else body) + "]"
            i, start = j + 1, False
            continue
        if c == "\\":
            if i + 1 >= n:
                raise Usage("Trailing backslash")
            d, i = p[i + 1], i + 2
            if not ere and d in "(|)+?{}":
                if d in "{}":
                    j = p.find("\\}", i)
                    if d == "}" or j < 0:
                        raise Usage("Unmatched \\{")
                    out += "{" + ("0" if p[i] == "," else "") + p[i:j] + "}"
                    i = j + 2
                else:
                    out += re.escape(d) if start and d in "+?" else d
                start = d in "(|"
                continue
            out += {"<": r"\b(?=\w)", ">": r"\b(?<=\w)", "b": r"\b", "B": r"\B", "w": r"\w", "W": r"\W", "s": r"\s", "S": r"\S", "`": r"\A", "'": r"\Z", "n": r"\n", "t": "t"}.get(d) or ("\\" + d if d.isdigit() else re.escape(d))
            start = False
            continue
        if c == "^" and (ere or start):
            out, i = out + "^", i + 1
            continue
        if c == "$":
            end = i + 1 == n or ere or p[i + 1:i + 3] in ("\\|", "\\)")
            out, i, start = out + (r"\Z" if end else r"\$"), i + 1, False
            continue
        if c == "*" and start:
            out, i, start = out + ("" if ere else r"\*"), i + 1, False
            continue
        if ere and c in "(|)+?{}":
            if c == "{":
                m = re.compile(r"\{(\d*)(,?)(\d*)\}").match(p, i)
                if m and (m[1] or m[3]):
                    out, i = out + "{" + (m[1] or "0") + m[2] + m[3] + "}", m.end()
                    continue
                out, i, start = out + r"\{", i + 1, False
                continue
            out, i, start = out + (r"\}" if c == "}" else c), i + 1, c in "(|"
            continue
        out += c if c in ".*" else re.escape(c)
        i, start = i + 1, False
    out = re.sub(r"(?<!\\)((?:\\\\)*[*+?}])([+?])", r"\1", out) if re.search(r"[*+?}][+?]", out) else out          # a** and a+? are no lazy forms here
    return out


# ---- the tools

TOOLS = {}


def tool(*names):
    def put_in(f):
        for n in names:
            TOOLS[n] = f
        return f
    return put_in


def flags(args, short, long=None, first=False):
    """(options as a list of (name, value), the rest); short: letters, with ":" after one that takes a value"""
    out, rest, i, long = [], [], 1, long or {}
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return out, rest + args[i:]
        if a.startswith("--"):
            name, eq, v = a[2:].partition("=")
            if name not in long:
                raise Usage(f"unrecognized option '{a}' (pysh, the shell in Python, does not have it)")
            to = long[name]
            if to.endswith(":"):
                if not eq:
                    if i >= len(args):
                        raise Usage(f"option '{a}' requires an argument")
                    v, i = args[i], i + 1
                out.append((to[:-1], v))
            else:
                out.append((to, v if eq else True))
            continue
        if len(a) < 2 or a[0] != "-":
            rest.append(a)
            if first:
                return out, rest + args[i:]
            continue
        j = 1
        while j < len(a):
            c = a[j]
            j += 1
            at = short.find(c)
            if at < 0 or c == ":":
                raise Usage(f"invalid option -- '{c}' (pysh, the shell in Python, does not have it)")
            if short[at + 1:at + 2] == ":":
                v = a[j:]
                if not v:
                    if i >= len(args):
                        raise Usage(f"option requires an argument -- '{c}'")
                    v, i = args[i], i + 1
                out.append((c, v))
                break
            out.append((c, True))
    return out, rest


def number(v, what="invalid number"):
    m = re.fullmatch(r"([+-]?\d+)([kKMG]?)B?", v)
    if not m:
        raise Usage(f"{what}: '{v}'")
    return int(m[1]) * {"": 1, "k": 1024, "K": 1024, "M": 1 << 20, "G": 1 << 30}[m[2]]


def inputs(st, io, names):
    """(name, open file) of each; one that cannot be read is told and None"""
    for n in names:
        if n == "-":
            yield n, reader(io.fds[0])
            continue
        try:
            if os.path.isdir(st.path(n)):
                raise IsADirectoryError(21, "Is a directory")
            f = open(st.path(n), "rb")
        except OSError as e:
            yield n, e
            continue
        with f:
            yield n, f


def dec(b):
    return b.decode("utf-8", "surrogateescape")


@tool("cat")
def t_cat(sh, st, io, args):
    o, names = flags(args, "nAbEsTuv", {"number": "n", "show-all": "A"})
    o, code, n = {k for k, _ in o}, 0, 0
    o |= {"v", "E", "T"} if "A" in o else set()
    empty = False
    for name, f in inputs(st, io, names or ["-"]):
        if isinstance(f, OSError):
            io.err(f"cat: {name}: {f.strerror}")
            code = 1
            continue
        if not o - {"u"}:
            shutil.copyfileobj(f, Out(io))
            continue
        for row in f:
            if "s" in o and row == b"\n" and empty:
                continue
            empty, end = row == b"\n", b"\n" if row.endswith(b"\n") else b""
            row = row[:-1] if end else row
            if "v" in o or "T" in o:
                row = b"".join(b"^I" if c == 9 and "T" in o else bytes([c]) if c == 9 or "v" not in o else (b"M-" if c > 127 else b"") + (b"^" + bytes([(c & 127) ^ 64]) if (c & 127) < 32 or (c & 127) == 127 else bytes([c & 127])) for c in row)
            if "b" in o and row or "n" in o and "b" not in o:
                n += 1
                row = b"%6d\t" % n + row
            io.out(row + (b"$" if "E" in o and end else b"") + end)
    return code


class Out:
    def __init__(self, io): self.io = io
    def write(self, b): self.io.out(b)


@tool("head", "tail")
def t_head(sh, st, io, args):
    top = args[0].endswith("head")
    args = [args[0], *(x for i, a in enumerate(args[1:], 1) for x in (["-n", a[1:]] if re.fullmatch(r"-\d+", a) and args[i - 1] not in ("-n", "-c") and "--" not in args[:i] else [a]))]
    o, names = flags(args, "n:c:qv" + ("" if top else "f"), {"lines": "n:", "bytes": "c:", "quiet": "q"})
    if ("f", True) in o:
        raise Usage("-f is not supported")
    n, unit, code, first = "10", "n", 0, True
    for k, v in o:
        if k in "nc":
            n, unit = v, k
    k, sign, loud = abs(number(n, "invalid number of " + ("lines" if unit == "n" else "bytes"))), n[0], len(names) > 1 and ("q", True) not in o or ("v", True) in o
    for name, f in inputs(st, io, names or ["-"]):
        if isinstance(f, OSError):
            io.err(f"{args[0]}: cannot open '{name}' for reading: {f.strerror}" if not isinstance(f, IsADirectoryError) else f"{args[0]}: error reading '{name}': Is a directory")
            code = 1
            continue
        if loud:
            io.out(("" if first else "\n") + f"==> {'standard input' if name == '-' else name} <==\n")
        first = False
        if top and sign != "-":
            if unit == "c":
                io.out(f.read(k))
            else:
                for _ in range(k):
                    row = f.readline()
                    if not row:
                        break
                    io.out(row)
            continue
        data = f.read() if unit == "c" else f.readlines()
        part = (data[:-k] if k else data) if top else data[max(0, k - 1):] if sign == "+" else data[-k:] if k else data[:0]
        io.out(part if unit == "c" else b"".join(part))
    return code


@tool("grep", "egrep", "fgrep")
def t_grep(sh, st, io, args):
    val = {"A": 0, "B": 0, "m": None}
    args = [args[0], *(x for i, a in enumerate(args[1:], 1) for x in (["-C", a[1:]] if re.fullmatch(r"-\d+", a) and not re.fullmatch(r"-\w*[efm]", args[i - 1]) and "--" not in args[:i] else [a]))]
    o, rest = flags(args, "nrRviEFPGoclLqwxhHsaIe:f:A:B:C:m:", {
        "include": "+inc:", "exclude": "+exc:", "exclude-dir": "+dir:", "color": "+color", "colour": "+color", "line-number": "n", "recursive": "r", "ignore-case": "i", "invert-match": "v", "count": "c",
        "files-with-matches": "l", "files-without-match": "L", "only-matching": "o", "word-regexp": "w", "extended-regexp": "E", "fixed-strings": "F", "perl-regexp": "P", "quiet": "q", "silent": "q", "no-filename": "h",
        "with-filename": "H", "no-messages": "s", "text": "a", "after-context": "A:", "before-context": "B:", "context": "C:", "max-count": "m:", "regexp": "e:", "line-regexp": "x"})
    on, pats, inc, exc, dirs = set(), [], [], [], []
    kind = {"egrep": "E", "fgrep": "F"}.get(args[0], "G")
    for k, v in o:
        if k in "EFPG":
            kind = k
        elif k == "e":
            pats += v.split("\n")
        elif k == "f":
            with (reader(io.fds[0]) if v == "-" else open(st.path(v), "rb")) as f:
                pats += dec(f.read()).removesuffix("\n").split("\n")
        elif k == "C":
            val["A"] = val["B"] = number(v, "invalid context length argument")
        elif k in "ABm":
            val[k] = number(v, "invalid context length argument" if k != "m" else "invalid max count")
        elif k in ("+inc", "+exc", "+dir"):
            {"+inc": inc, "+exc": exc, "+dir": dirs}[k].append(v)
        elif k == "+color":
            if v == "always":
                raise Usage("--color=always is not supported")
        else:
            on.add(k)
    if not any(k in "ef" for k, _ in o):
        if not rest:
            raise Usage("no pattern given")
        pats = rest.pop(0).split("\n")
    one = [re.escape(p) if kind == "F" else p if kind == "P" else regex(p, kind == "E") for p in pats]
    rx = "|".join(f"(?:{p})" for p in one) if len(one) > 1 else one[0] if one else r"(?!)"
    rx = rf"\A(?:{rx})\Z" if "x" in on else rf"(?<!\w)(?:{rx})(?!\w)" if "w" in on else rx
    rx = re.compile(rx, re.I if "i" in on else 0)
    deep = on & {"r", "R"}
    fits = lambda name, pp: any(re.fullmatch(pattern([(c, False) for c in p]), name, re.S) for p in pp)

    def walk(p):
        if not os.path.isdir(st.path(p)):
            yield p
            return
        for e in sorted(os.scandir(st.path(p)), key=lambda e: e.name):
            q = e.name if p == "" else p.rstrip("/") + "/" + e.name
            if e.is_dir(follow_symlinks="R" in on):
                if not fits(e.name, dirs):
                    yield from walk(q)
            elif e.is_file(follow_symlinks="R" in on) and (not inc or fits(e.name, inc)) and not fits(e.name, exc):
                yield q
    names = [y for x in (rest or [""]) for y in walk(x)] if deep else rest or ["-"]
    many = "h" not in on and ("H" in on or bool(deep) and not (len(rest) == 1 and not os.path.isdir(st.path(rest[0]))) or len(rest) > 1)
    found, bad, around = False, False, val["A"] or val["B"]
    shown_any = False
    for name, f in inputs(st, io, names):
        if isinstance(f, OSError):
            if "s" not in on:
                io.err(f"grep: {name}: {f.strerror}")
            bad = True
            continue
        label = "(standard input)" if name == "-" else name
        head = label if many else None
        n = hits = 0
        after, before, last, binary = 0, [], 0, False
        zero = "a" not in on and name != "-" and b"\0" in f.peek(32768)[:32768]
        if zero and "I" in on:
            continue
        for raw in f:
            n += 1
            row = dec(raw[:-1] if raw.endswith(b"\n") else raw)
            if (rx.search(row) is not None) != ("v" in on):
                hits += 1
                found = True
                if "q" in on:
                    return 0
                if on & {"l", "L"}:
                    break
                if "c" not in on:
                    if zero:
                        binary = True
                        break
                    if around and shown_any and (last == 0 or n - len(before) > last + 1):
                        io.out("--\n")
                    shown_any = True
                    for m, b in before:
                        io.out((f"{head}-" if head else "") + (f"{m}-" if "n" in on else "") + b + "\n")
                    before = []
                    lead = (f"{head}:" if head else "") + (f"{n}:" if "n" in on else "")
                    if "o" in on:
                        for m in rx.finditer(row) if "v" not in on else ():
                            if m[0]:
                                io.out(lead + m[0] + "\n")
                    else:
                        io.out(lead + row + "\n")
                    last, after = n, val["A"]
                if val["m"] is not None and hits >= val["m"]:
                    if "c" not in on:
                        for raw2 in f:         # what follows the last match is still shown
                            if after <= 0:
                                break
                            n, after = n + 1, after - 1
                            row = dec(raw2[:-1] if raw2.endswith(b"\n") else raw2)
                            if (rx.search(row) is not None) != ("v" in on):
                                break
                            io.out((f"{head}-" if head else "") + (f"{n}-" if "n" in on else "") + row + "\n")
                    break
            elif after > 0:
                io.out((f"{head}-" if head else "") + (f"{n}-" if "n" in on else "") + row + "\n")
                last, after = n, after - 1
            elif val["B"]:
                before = [*before[-(val["B"] - 1):], (n, row)] if val["B"] > 1 else [(n, row)]
        if binary:
            io.err(f"grep: {label}: binary file matches")
        if "l" in on and hits or "L" in on and not hits:
            io.out(label + "\n")
        elif "c" in on and not on & {"l", "L"}:
            io.out((f"{head}:" if head else "") + f"{hits}\n")
    return 2 if bad else 0 if found else 1


def sed_script(text, ere):
    """A list of (address, not, command, argument)"""
    i, out, stack = 0, [], []

    def until(d, i):
        s = ""
        while i < len(text) and text[i] != d:
            if text[i] == "\\" and i + 1 < len(text):
                s += d if text[i + 1] == d else "\\" + text[i + 1]
                i += 2
            elif text[i] == "[" and d != "[":  # the separator may stand inside of [ ]
                m = re.compile(r"\[\^?\]?(?:\[:\w+:\]|[^\]\n])*\]").match(text, i)
                s, i = (s + m[0], m.end()) if m else (s + "[", i + 1)
            else:
                s, i = s + text[i], i + 1
        if i >= len(text):
            raise Usage("-e expression #1: unterminated address regex or `s' command")
        return s, i + 1

    def address(i):
        m = re.compile(r"\d+|\$|[+~]\d+").match(text, i)
        if m:
            t, i = m[0], m.end()
            m = re.compile(r"~(\d+)").match(text, i)
            if m and t.isdigit():
                return ("step", int(t), int(m[1])), m.end()
            return ("$",) if t == "$" else ("+", int(t[1:])) if t[0] == "+" else ("~", int(t[1:])) if t[0] == "~" else ("n", int(t)), i
        if text[i:i + 1] in ("/", "\\"):
            i += text[i] == "\\"
            p, i = until(text[i], i + 1)
            fl = 0
            if text[i:i + 1] == "I":
                fl, i = re.I, i + 1
            return ("/", re.compile(regex(p, ere), fl) if p else None), i
        return None, i
    while i < len(text):
        if text[i] in " \t\n;":
            i += 1
            continue
        if text[i] == "#":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        a, i = address(i)
        b = None
        if a and re.compile(r"\s*,\s*").match(text, i):
            b, i = address(re.compile(r"\s*,\s*").match(text, i).end())
            if b is None:
                raise Usage("-e expression #1: unexpected `,'")
        i = re.compile(r"\s*").match(text, i).end()
        no = text[i:i + 1] == "!"
        i += no
        i = re.compile(r"\s*").match(text, i).end()
        c, i = text[i:i + 1], i + 1
        where = (a, b) if a else None
        if c == "{":
            stack.append(len(out))
            out.append([where, no, "{", None])
        elif c == "}":
            if not stack:
                raise Usage("-e expression #1: unexpected `}'")
            out[stack.pop()][3] = len(out)
        elif c in "pdq=nNGHhgxDP" and c:
            m = re.compile(r"[ \t]*(\d*)").match(text, i) if c == "q" else None
            i = m.end() if m else i
            out.append([where, no, c, int(m[1] or 0) if m else None])
        elif c == "s":
            d = text[i:i + 1]
            p, i = until(d, i + 1)
            r, i = "", i
            while i < len(text) and text[i] != d:
                if text[i] == "\\" and i + 1 < len(text):
                    r += text[i + 1] if text[i + 1] == d and d not in "&123456789n" else text[i:i + 2]
                    i += 2
                else:
                    r, i = r + text[i], i + 1
            if i >= len(text):
                raise Usage("-e expression #1: unterminated `s' command")
            m = re.compile(r"[gpIi0-9]*").match(text, i + 1)
            i, fl = m.end(), m[0]
            nth = int(re.sub(r"\D", "", fl) or 1)
            if re.search(r"\\[ULEul]", r):
                raise Usage(r"\U \L \u \l \E are not supported")
            parts = [(None if x[1] == "0" else x[1]) and int(x[1]) if x[0] == "\\" and x[1].isdigit() else x for x in re.findall(r"\\\n|\\.|&|[^\\&]+", r, re.S)]
            parts = [0 if x in ("&", None) else x if isinstance(x, int) else {"\\n": "\n", "\\t": "\t"}.get(x, x[1:]) if x[0] == "\\" else x for x in parts]
            out.append([where, no, "s", (re.compile(regex(p, ere), re.I if re.search("[iI]", fl) else 0) if p else None, parts, nth, "g" in fl, "p" in fl)])
        elif c in "aic" and c:
            m = re.compile(r"[ \t]*(?:\\(?:[ \t]*\n)?)?((?:[^\\\n]|\\.|\\\n)*)", re.S).match(text, i)
            i = m.end()
            out.append([where, no, c, re.sub(r"\\(.)", lambda m: {"t": "\t"}.get(m[1], m[1]), m[1], flags=re.S)])
        elif c == "y":
            d = text[i:i + 1]
            x, i = until(d, i + 1)
            y, i = until(d, i)
            if len(x) != len(y) or "\\" in x + y:
                raise Usage("-e expression #1: strings for `y' command are different lengths")
            out.append([where, no, c, str.maketrans(x, y)])
        else:
            raise Usage(f"-e expression #1: unknown command: `{c}'" + (" (pysh, the shell in Python, does not have it)" if c in "btTrRwWlQeFz:v" else ""))
        m = re.compile(r"[ \t]*(?=[;\n}#]|$)").match(text, i)
        if not m and c != "{":
            raise Usage("-e expression #1: extra characters after command")
    if stack:
        raise Usage("-e expression #1: unmatched `{'")
    return out


@tool("sed")
def t_sed(sh, st, io, args):
    here = next((a for a in args[1:] if re.match(r"-[nErsz]*i|--in-place", a)), None)
    suffix = ""
    if here:
        suffix = here.partition("=")[2] if here.startswith("--") else here[here.index("i") + 1:]
        args = [a if a is not here else "-" + here[1:here.index("i")] + "s" if not here.startswith("--") else "-s" for a in args]
    o, rest = flags(args, "nErse:f:u", {"quiet": "n", "silent": "n", "regexp-extended": "E", "expression": "e:", "file": "f:"})
    quiet, ere, sep = ("n", True) in o, any(k in "Er" for k, _ in o), bool(here) or ("s", True) in o
    text = [v if k == "e" else dec(open(st.path(v), "rb").read()) for k, v in o if k in "ef"]
    if not text:
        if not rest:
            raise Usage("no script given")
        text = [rest.pop(0)]
    prog, code = sed_script("\n".join(text), ere), 0
    names = rest or ["-"]
    if here and not rest:
        raise Usage("no input files")
    lastrx, hold = None, ""

    def edit(rows, put_out):
        """rows: an iterator of lines with their ends. True: q was met"""
        nonlocal lastrx, hold
        active, n, short = {k: x[0][1] for k, x in enumerate(prog) if x[0] and x[0][0] == ("n", 0) and x[0][1]}, 0, False

        def write(x):
            nonlocal short
            if x or short:
                put_out("\n" + x if short else x)
                short = not x.endswith("\n")
        nxt = next(rows, None)

        def match(a, s):
            nonlocal lastrx
            if a[0] == "/":
                lastrx = a[1] or lastrx
                return lastrx.search(s) is not None
            return n == a[1] if a[0] == "n" else nxt is None if a[0] == "$" else (n >= a[1] and (n - a[1]) % a[2] == 0 if a[2] else n == a[1])
        simple = quiet and all(x[2] in "pq" and not x[1] and x[0] and x[0][0][0] == "n" and (not x[0][1] or x[0][1][0] == "n") for x in prog)
        top = max([max(a[1], b[1] if b else 0) for (a, b), *_ in prog], default=0) if simple else None
        while nxt is not None:
            row, nxt = nxt, next(rows, None)
            n += 1
            if simple and n > top:             # sed -n 'A,Bp' of a big file: the rest prints nothing
                return False
            end = "\n" if row.endswith("\n") else ""
            s, k, tail, dead, quit_ = row[:-1] if end else row, 0, [], False, None
            while k < len(prog):
                where, no, c, arg = prog[k]
                ok = True
                if where:
                    a, b = where
                    if b is None:
                        ok = match(a, s)
                    elif k in active:
                        stop = active[k]
                        ok = True
                        if stop[0] == "n":
                            if n >= stop[1]:
                                del active[k]
                                ok = n == stop[1]
                                if not ok:
                                    ok = match(a, s)
                        elif match(stop, s):
                            del active[k]
                    else:
                        ok = match(a, s)
                        if ok:
                            stop = ("n", n + b[1]) if b[0] == "+" else ("n", -(-n // b[1]) * b[1] if b[1] else n) if b[0] == "~" else b
                            if stop[0] != "n" or stop[1] > n:
                                active[k] = stop
                k += 1
                if ok == no:
                    k = arg if c == "{" else k
                    continue
                if c == "p":
                    write(s + end)
                elif c == "=":
                    write(f"{n}\n")
                elif c == "d":
                    dead = True
                    break
                elif c == "q":
                    quit_ = arg
                    break
                elif c == "s":
                    rx, parts, nth, every, show = arg
                    lastrx = rx = rx or lastrx
                    new, at, m_n = "", 0, 0
                    for m in rx.finditer(s):
                        m_n += 1
                        if m_n < nth or m_n > nth and not every:
                            continue
                        new += s[at:m.start()] + "".join((m[x] or "") if isinstance(x, int) else x for x in parts)
                        at = m.end()
                    if m_n >= nth:
                        s = new + s[at:]
                        if show:
                            write(s + end)
                elif c == "y":
                    s = s.translate(arg)
                elif c == "a":
                    tail.append(arg + "\n")
                elif c == "i":
                    write(arg + "\n")
                elif c == "c":
                    if not where or not where[1] or no or k - 1 not in active:
                        write(arg + "\n")
                    dead = True
                    break
                elif c in "nN":
                    if nxt is None:
                        if c == "n":
                            quit_ = 0
                        else:
                            quit_ = 0          # GNU prints what it has
                        break
                    if c == "n":
                        if not quiet:
                            write(s + end)
                        for x in tail:
                            write(x)
                        tail = []
                    row, nxt = nxt, next(rows, None)
                    n += 1
                    end = "\n" if row.endswith("\n") else ""
                    s = (s + "\n" if c == "N" else "") + (row[:-1] if end else row)
                elif c == "h":
                    hold = s
                elif c == "H":
                    hold += "\n" + s
                elif c == "g":
                    s = hold
                elif c == "G":
                    s += "\n" + hold
                elif c == "x":
                    s, hold = hold, s
                elif c == "P":
                    write(s.split("\n")[0] + "\n")
                elif c == "D":
                    if "\n" in s:
                        raise Usage("D on several lines is not supported")
                    dead = True
                    break
            if not dead and not quiet:
                write(s + end)
            for x in tail:
                write(x)
            if quit_ is not None:
                return quit_ + 1
        return False

    def lines(names):
        nonlocal code
        for name, f in inputs(st, io, names):
            if isinstance(f, OSError):
                io.err(f"sed: couldn't read {name}: {f.strerror}" if isinstance(f, IsADirectoryError) else f"sed: can't read {name}: {f.strerror}")
                code = 2
                continue
            yield from map(dec, f)
    for group in [[n] for n in names] if sep else [names]:
        if not here:
            q = edit(lines(group), io.out)
        else:
            out = []
            path = st.path(group[0])
            if not os.path.isfile(path):
                io.err(f"sed: can't read {group[0]}: No such file or directory" if not os.path.exists(path) else f"sed: couldn't edit {group[0]}: not a regular file")
                code = 2 if not os.path.exists(path) else 4
                continue
            src = lines(group)
            q = edit(src, out.append)
            out += list(src) if q else []
            if suffix:
                shutil.copy2(path, path + suffix)
            with open(path, "wb") as f:
                f.write("".join(out).encode("utf-8", "surrogateescape"))
        if q:
            return q - 1
    return code


@tool("echo")
def t_echo(sh, st, io, args):
    i, end, esc = 1, "\n", False
    while i < len(args) and re.fullmatch(r"-[neE]+", args[i]):
        end = "" if "n" in args[i] else end
        esc = (args[i].rfind("e") > args[i].rfind("E")) if re.search("[eE]", args[i]) else esc
        i += 1
    s, stop = " ".join(args[i:]), False
    if esc:
        s, stop = escapes(s, "e")
    io.out(s + ("" if stop else end))


@tool("printf")
def t_printf(sh, st, io, args):
    args = args[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        raise Usage("bash: line 1: printf: usage: printf format [arguments]")
    if args[0] == "-v":
        raise Usage("-v is not supported")
    fmt, rest, code = args[0], args[1:], 0
    while True:
        had = len(rest)
        for m in re.finditer(r"%%|%([-+ #0]*)(\*|\d*)(?:\.(\*|\d*))?([diouxXeEfgGcsbq])|(%)|((?:[^%\\]|\\.|\\$)+)", fmt, re.S):
            if m[0] == "%%":
                io.out("%")
            elif m[6]:
                s, stop = escapes(m[6], "p")
                io.out(s)
                if stop:
                    return code
            elif m[5]:
                raise Usage(f"bash: line 1: printf: `{fmt}': invalid format character")
            else:
                w, p, c = m[2], m[3], m[4]
                if w == "*":
                    w = rest.pop(0) if rest else ""
                if p == "*":
                    p = rest.pop(0) if rest else ""
                v = rest.pop(0) if rest else None
                spec = "%" + m[1] + w + ("." + p if m[3] is not None else "")
                if c in "diouxX":
                    try:
                        v = ord(v[1]) if v and v[0] in "'\"" and len(v) > 1 else int(v or "0", 8 if re.fullmatch(r"[+-]?0[0-7]+", v or "") else 0)
                    except ValueError:
                        io.err(f"bash: line 1: printf: {v}: invalid number")
                        v, code = int((re.match(r"\s*[+-]?\d+", v) or ["0"])[0]), 1
                    io.out((spec + ("d" if c in "iu" else c)) % (v if v >= 0 or c in "di" else v + (1 << 64)))
                elif c in "eEfgG":
                    try:
                        v = float(v or 0)
                    except ValueError:
                        io.err(f"bash: line 1: printf: {v}: invalid number")
                        v, code = 0.0, 1
                    io.out((spec + c) % v)
                elif c == "q":
                    raise Usage("%q is not supported")
                else:
                    v = v or ""
                    v, stop = escapes(v, "e") if c == "b" else (v[:1] if c == "c" else v, False)
                    io.out((spec + "s") % v)
                    if stop:
                        return code
        if not rest or len(rest) == had:
            return code


@tool("cd")
def t_cd(sh, st, io, args):
    rest = [x for x in args[1:] if x not in ("-P", "-L", "--")]
    to = rest[0] if rest else st.vars.get("HOME", "/")
    to, show = (st.vars.get("OLDPWD", st.cwd), True) if to == "-" else (to, False)
    new = os.path.normpath(st.path(to)) if to else st.cwd
    new = new.replace("\\", "/") if NT else new
    if not os.path.isdir(new):
        io.err(f"bash: line 1: cd: {to}: " + ("Not a directory" if os.path.exists(new) else "No such file or directory"))
        return 1
    st.vars["OLDPWD"], st.cwd = st.cwd, new
    st.vars["PWD"] = new
    if show:
        io.out(new + "\n")


@tool("pwd")
def t_pwd(sh, st, io, args): io.out(st.cwd + "\n")


@tool("true", ":")
def t_true(sh, st, io, args): return 0


@tool("false")
def t_false(sh, st, io, args): return 1


@tool("exit", "return", "break", "continue")
def t_leave(sh, st, io, args):
    if args[0] in ("break", "continue"):
        raise Loop(args[0], number(args[1]) if len(args) > 1 else 1)
    n = number(args[1]) & 255 if len(args) > 1 else st.code
    io.flush()
    raise (Leave if args[0] == "exit" else Return)(n)


@tool("export", "local", "declare", "unset", "readonly")
def t_vars(sh, st, io, args):
    for a in args[1:]:
        if a.startswith("-") and a not in ("-x", "-f", "-v", "-r", "-i", "-g") or a in ("-i", "-f") and args[0] != "unset":
            raise Unsupported(f"{args[0]} {a}")
        if a.startswith("-"):
            continue
        k, eq, v = a.partition("=")
        if args[0] == "unset":
            st.vars.pop(k, None)
            st.funcs.pop(k, None)
            continue
        if args[0] in ("local", "declare") and st.locals:
            st.locals[-1].setdefault(k, st.vars.get(k))
            v, eq = v, True
        if eq:
            st.vars[k] = v
        if args[0] == "export" or "-x" in args:
            st.exported.add(k)
    if len(args) == 1 and args[0] == "export":
        io.out("".join(f'declare -x {k}="{v}"\n' for k, v in sorted(st.env().items())))


@tool("set")
def t_set(sh, st, io, args):
    names, i = {"e": "errexit", "u": "nounset", "f": "noglob"}, 1
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            st.args = [st.args[0], *args[i:]]
            return
        if a[:1] not in ("-", "+"):
            st.args = [st.args[0], *args[i - 1:]]
            return
        for c in a[1:]:
            o = names.get(c)
            if c == "o":
                o, i = args[i] if i < len(args) else "", i + 1
            if o not in ("errexit", "nounset", "noglob", "pipefail"):
                raise Unsupported(f"set {a[0]}{c} {o or ''}".rstrip())
            (st.opts.add if a[0] == "-" else st.opts.discard)(o)


@tool("shift")
def t_shift(sh, st, io, args):
    n = number(args[1]) if len(args) > 1 else 1
    if n >= len(st.args):
        return 1
    del st.args[1:1 + n]


@tool("eval")
def t_eval(sh, st, io, args):
    io.flush()
    return sh.run(Parser(" ".join(args[1:])).program(), st, io.fds)


@tool("source", ".")
def t_source(sh, st, io, args):
    with open(st.path(args[1]), encoding="utf-8", errors="surrogateescape") as f:
        tree = Parser(f.read()).program()
    try:
        return sh.run(tree, st, io.fds)
    except Return as e:
        return e.code


@tool("bash", "sh")
def t_bash(sh, st, io, args):
    s, i = st.copy(), 1
    s.vars, s.funcs, s.opts, s.calm = st.env(), {}, set(), 0
    while i < len(args) and args[i][:1] in "-+" and args[i] not in ("-c", "-") and args[i]:
        if args[i] in ("-l", "--login", "--norc", "--noprofile"):
            i += 1
        elif re.fullmatch(r"-[euo]*c", args[i]):
            t_set(sh, s, io, ["set", args[i][:-1]])
            args = [*args[:i], "-c", *args[i + 1:]]
        else:
            n = 2 if args[i].endswith("o") else 1
            t_set(sh, s, io, ["set", *args[i:i + n]])
            i += n
    if args[i:i + 1] == ["-c"]:
        if len(args) < i + 2:
            raise Usage("-c: option requires an argument")
        text, s.args = args[i + 1], args[i + 2:] or ["bash"]
    elif i < len(args) and args[i] != "-":
        with open(st.path(args[i]), encoding="utf-8", errors="surrogateescape") as f:
            text = f.read()
        s.args = args[i:]
    else:
        text = dec(reader(io.fds[0]).read())
    try:
        tree = Parser(text).program()
    except SyntaxError as e:
        io.err(f"bash: line 1: {e.msg}")
        return 2
    return sh.sub(tree, s, io.fds)


@tool("read")
def t_read(sh, st, io, args):
    o, names = flags(args, "rp:d:")
    raw, end, data = ("r", True) in o, dict(o).get("d", "\n")[:1].encode() or b"\0", b""
    while True:
        c = os.read(io.fds[0], 1)
        if not c or c == end:
            break
        if c == b"\\" and not raw:
            c = os.read(io.fds[0], 1)
            if c == b"\n":
                continue
        data += c
    s, ifs = dec(data), st.vars.get("IFS", " \t\n")
    soft = "".join(x for x in ifs if x in " \t\n")
    if not names:
        st.vars["REPLY"] = s
        return int(not c)
    s = s.strip(soft) if soft else s
    for k in names[:-1]:
        m = re.compile(f"[{re.escape(soft)}]*(?:[{re.escape(ifs)}]|\\Z)[{re.escape(soft)}]*" if soft and ifs else f"[{re.escape(ifs)}]|\\Z" if ifs else r"\Z").search(s)
        st.vars[k], s = s[:m.start()], s[m.end():]
    st.vars[names[-1]] = s
    return int(not c)


def compare(o, a, b):
    return {"-eq": a == b, "-ne": a != b, "-lt": a < b, "-le": a <= b, "-gt": a > b, "-ge": a >= b}[o]


def test(a, st):
    if not a:
        return False
    if len(a) == 1:
        return a[0] != ""
    if a[0] == "!" and len(a) != 3 or a[0] == "!" and a[1] in ("-f", "-d", "-e", "-z", "-n", "-s", "-x", "-r", "-w", "-L"):
        return not test(a[1:], st)
    if len(a) == 2:
        o, v = a
        p = st.path(v) if v else ""
        if o in "-z-n" and len(o) == 2:
            return (v == "") == (o == "-z")
        if o == "-v":
            return v in st.vars
        if o == "-t":
            return False
        f = {"-e": os.path.exists, "-f": os.path.isfile, "-d": os.path.isdir, "-L": os.path.islink, "-h": os.path.islink, "-r": lambda p: os.access(p, os.R_OK), "-w": lambda p: os.access(p, os.W_OK),
             "-x": lambda p: os.access(p, os.X_OK), "-s": lambda p: os.path.exists(p) and os.path.getsize(p) > 0}.get(o)
        if not f:
            raise Usage(f"bash: line 1: [: {o}: unary operator expected")
        return bool(p) and f(p)
    if len(a) == 3:
        x, o, y = a
        if o in ("=", "=="):
            return x == y
        if o == "!=":
            return x != y
        if o in ("<", ">"):
            return x < y if o == "<" else x > y
        if o in ("-nt", "-ot"):
            m = [os.stat(st.path(z)).st_mtime_ns if os.path.exists(st.path(z)) else -1 for z in (x, y)]
            return m[0] > m[1] if o == "-nt" else m[0] < m[1]
        if o in ("-eq", "-ne", "-lt", "-le", "-gt", "-ge"):
            for z in (x, y):
                if not re.fullmatch(r"\s*[+-]?\d+\s*", z):
                    raise Usage(f"bash: line 1: [: {z}: integer expression expected")
            return compare(o, int(x), int(y))
    for o in ("-o", "-a"):
        if o in a[1:-1]:
            i = a.index(o, 1)
            return (test(a[:i], st) or test(a[i + 1:], st)) if o == "-o" else (test(a[:i], st) and test(a[i + 1:], st))
    raise Usage("bash: line 1: [: too many arguments")


@tool("test", "[")
def t_test(sh, st, io, args):
    if args[0] == "[" and args[-1] != "]":
        raise Usage("bash: line 1: [: missing `]'")
    try:
        return int(not test(args[1:-1] if args[0] == "[" else args[1:], st))
    except Usage as e:
        io.err(str(e))
        return 2


@tool("wait")
def t_wait(sh, st, io, args):
    code = 0
    for t, s in st.jobs:
        if not args[1:] or str(getattr(s.pid, "pid", 0)) in args[1:]:
            t.join()
            code = s.code if args[1:] else 0
    return code


@tool("kill")
def t_kill(sh, st, io, args):
    sig, code = signal.SIGTERM, 0
    for a in args[1:]:
        if a.startswith("-"):
            n = a[1:].upper().removeprefix("SIG")
            sig = int(n) if n.isdigit() else getattr(signal, "SIG" + n, None)
            if sig is None or NT and sig != signal.SIGTERM:
                sig = signal.SIGTERM
            continue
        try:
            if not a.isdigit() or int(a) <= 1:
                raise Usage(f"bash: line 1: kill: {a}: arguments must be process or job IDs")
            os.kill(int(a), sig)
        except OSError as e:
            io.err(f"bash: line 1: kill: ({a}) - {e.strerror}")
            code = 1
    return code


@tool("sleep")
def t_sleep(sh, st, io, args):
    io.flush()
    time.sleep(sum(float(a.rstrip("smh")) * {"m": 60, "h": 3600}.get(a[-1], 1) for a in args[1:]))


@tool("timeout")
def t_timeout(sh, st, io, args):
    o, rest = flags(args, "s:k:", {"signal": "s:", "kill-after": "k:"}, True)
    if len(rest) < 2:
        raise Usage("missing operand")
    limit = float(rest[0].rstrip("smh")) * {"m": 60, "h": 3600}.get(rest[0][-1], 1)
    s, late, over = st.copy(), [], threading.Event()
    s.pid = threading.Event()

    def watch():
        if not over.wait(limit) and getattr(s.pid, "pid", 0):
            late.append(1)
            os.kill(s.pid.pid, signal.SIGTERM)
            if not over.wait(2):
                os.kill(s.pid.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    if rest[1] in TOOLS:
        text = " ".join("'" + x.replace("'", "'\\''") + "'" for x in rest[1:])
        rest[1:] = ["bash", "-c", text] if os.path.basename(__file__) == "vroot.py" else [sys.executable, "-I", "-S", os.path.abspath(__file__), text]     # a thread cannot be stopped, a process can
    threading.Thread(target=watch, daemon=True).start()
    code = sh.start(rest[1:], s, io.fds)
    over.set()
    return 124 if late else code


@tool("env")
def t_env(sh, st, io, args):
    s, i = st.copy(), 1
    while i < len(args) and (args[i] in ("-i", "-u") or "=" in args[i]):
        if args[i] == "-i":
            s.vars, s.exported = {}, set()
        elif args[i] == "-u":
            i += 1
            s.vars.pop(args[i] if i < len(args) else "", None)
        else:
            k, _, v = args[i].partition("=")
            s.vars[k] = v
            s.exported.add(k)
        i += 1
    if i < len(args):
        if args[i].startswith("-"):
            raise Usage(f"{args[i]} is not supported")
        return sh.simple(("cmd", [], [[("q", x)] for x in args[i:]], []), s, io.fds)
    io.out("".join(f"{k}={v}\n" for k, v in s.env().items()))


@tool("which", "command", "type")
def t_which(sh, st, io, args):
    rest = args[1:]
    if args[0] == "command":
        if rest[:1] not in (["-v"], ["-V"]):
            return sh.simple(("cmd", [], [[("q", x)] for x in rest], []), st, io.fds) if rest else 0
        rest = rest[1:]
    code = 0
    for x in (x for x in rest if not x.startswith("-")):
        p = sys.executable if x in ("python", "python3") else shutil.which(x, path=st.vars.get("PATH")) or (x if x in TOOLS or x in st.funcs else None)
        if p:
            io.out(f"{x} is {p}\n" if args[0] == "type" else p + "\n")
        else:
            code = 1
            if args[0] == "type":
                io.err(f"bash: line 1: type: {x}: not found")
    return code


@tool("xargs")
def t_xargs(sh, st, io, args):
    o, cmd = flags(args, "0rn:I:d:L:", {"null": "0", "no-run-if-empty": "r"}, True)
    d, text, cmd = dict(o), dec(reader(io.fds[0]).read()), cmd or ["echo"]
    if "I" in d or "L" in d:
        items = [x.strip() for x in text.split("\n") if x.strip()]
    elif "0" in d or "d" in d:
        items = text.split("\0" if "0" in d else escapes(d["d"], "c")[0])
        items = items[:-1] if items[-1] in ("", "\n") and text else items
    else:
        items = [re.sub(r"'([^']*)'|\"([^\"]*)\"|\\(.)", lambda m: m[1] or m[2] or m[3] or "", x) for x in re.findall(r"(?:[^\s'\"\\]|'[^']*'|\"[^\"]*\"|\\.)+", text)]
    size, code = number(d["n"]) if "n" in d else 1 if "L" in d else 1000, 0
    runs = [[a.replace(d["I"], x) for a in cmd] for x in items] if "I" in d else [cmd + items[i:i + size] for i in range(0, len(items), size)] or ([] if "r" in d else [cmd])
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        for r in runs:
            code = 123 if sh.simple(("cmd", [], [[("q", x)] for x in r], []), st.copy(), [null, *io.fds[1:]]) else code
    finally:
        os.close(null)
    return code


@tool("wc")
def t_wc(sh, st, io, args):
    o, names = flags(args, "lwcmL", {"lines": "l", "words": "w", "bytes": "c", "chars": "m"})
    on, rows, code = [k for k in "lwmcL" if any(k == x for x, _ in o)] or ["l", "w", "c"], [], 0
    for name, f in inputs(st, io, names or ["-"]):
        if isinstance(f, OSError):
            io.err(f"wc: {name}: {f.strerror}")
            code = 1
            continue
        b = f.read()
        rows.append(([{"l": lambda: b.count(b"\n"), "w": lambda: len(b.split()), "c": lambda: len(b), "m": lambda: len(b.decode("utf-8", "ignore")), "L": lambda: max(map(len, dec(b).split("\n")))}[k]() for k in on], name if names else ""))
    if len(names) > 1:
        rows.append(([max(x) if k == "L" else sum(x) for k, x in zip(on, zip(*(r for r, _ in rows)))] if rows else [0] * len(on), "total"))
    known = [os.path.getsize(st.path(n)) for n in names if os.path.isfile(st.path(n))]
    wide = 1 if len(on) == 1 and len(names) <= 1 else max(len(str(sum(known))), 7 if not names or "-" in names else 1)
    for r, name in rows:
        io.out(" ".join(str(x).rjust(wide) for x in r) + (f" {name}" if name else "") + "\n")
    return code


@tool("sort")
def t_sort(sh, st, io, args):
    o, names = flags(args, "nrufbt:k:o:sVh", {"numeric-sort": "n", "reverse": "r", "unique": "u", "key": "k:", "field-separator": "t:"})
    d, on = dict(o), {k for k, v in o if v is True}
    if "h" in on:
        raise Usage("-h is not supported")
    rows, sep, code = [], d.get("t"), 0
    sep = "\t" if sep == "\\t" else sep
    for name, f in inputs(st, io, names or ["-"]):
        if isinstance(f, OSError):
            io.err(f"sort: cannot read: {name}: {f.strerror}")
            return 2
        rows += [dec(x.rstrip(b"\n")) for x in f]

    def keyed(how):
        def one(s):
            if "b" in how or "n" in how:
                s = s.lstrip()
            if "n" in how:
                m = re.match(r"-?\d*\.?\d*", s)
                try:
                    return float(m[0])
                except ValueError:
                    return 0.0
            if "V" in how:
                return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", s)]
            return s.upper() if "f" in how else s
        return one
    keys = []
    for k, v in o:
        if k == "k":
            m = re.fullmatch(r"(\d+)(?:\.(\d+))?([bnrfV]*)(?:,(\d+)(?:\.(\d+))?([bnrfV]*))?", v)
            if not m or m[5]:
                raise Usage(f"-k {v} is not supported")
            how = set((m[3] or "") + (m[6] or "")) or on

            def part(s, a=int(m[1]), c=int(m[2] or 1), b=int(m[4]) if m[4] else None):
                f = s.split(sep) if sep else re.findall(r"\s*\S+", s)
                x = (sep or "").join(f[a - 1:b])
                return x[c - 1:] if c > 1 else x
            keys.append((lambda s, p=part, h=keyed(how): h(p(s)), "r" in how))
    if not keys:
        keys = [(keyed(on), "r" in on)]
    if "u" in on:
        seen, few = set(), []
        for x in rows:
            k = repr([f(x) for f, _ in keys])
            if k not in seen:
                seen.add(k)
                few.append(x)
        rows = few
    elif "s" not in on:
        rows.sort(reverse="r" in on)
    for f, r in reversed(keys):
        rows.sort(key=f, reverse=r)
    data = "".join(x + "\n" for x in rows)
    if "o" in d:
        with open(st.path(d["o"]), "wb") as f:
            f.write(data.encode("utf-8", "surrogateescape"))
    else:
        io.out(data)
    return code


@tool("uniq")
def t_uniq(sh, st, io, args):
    o, names = flags(args, "cdui", {"count": "c", "repeated": "d", "unique": "u"})
    on, last, n = {k for k, _ in o}, None, 0

    def tell():
        if last is not None and not ("d" in on and n < 2 or "u" in on and n > 1):
            io.out((f"{n:7d} " if "c" in on else "") + last + "\n")
    for name, f in inputs(st, io, names[:1] or ["-"]):
        if isinstance(f, OSError):
            io.err(f"uniq: {name}: {f.strerror}")
            return 1
        for raw in f:
            s = dec(raw.rstrip(b"\n"))
            if last is not None and (s.lower() == last.lower() if "i" in on else s == last):
                n += 1
            else:
                tell()
                last, n = s, 1
    tell()


@tool("cut")
def t_cut(sh, st, io, args):
    o, names = flags(args, "d:f:c:b:s", {"delimiter": "d:", "fields": "f:", "characters": "c:"})
    d = dict(o)
    kind = next((k for k in "fcb" if k in d), None)
    if not kind:
        raise Usage("you must specify a list of bytes, characters, or fields")
    spans = []
    for x in d[kind].split(","):
        m = re.fullmatch(r"(\d*)(-?)(\d*)", x)
        if not m or not (m[1] or m[3]):
            raise Usage("invalid range")
        spans.append((int(m[1] or 1), int(m[3]) if m[3] else 1 << 60 if m[2] else int(m[1])))
    keep = lambda n: [i for i in range(n) if any(a <= i + 1 <= b for a, b in spans)]
    code, sep = 0, d.get("d", "\t")
    for name, f in inputs(st, io, names or ["-"]):
        if isinstance(f, OSError):
            io.err(f"cut: {name}: {f.strerror}")
            code = 1
            continue
        for raw in f:
            raw = raw.rstrip(b"\n")
            if kind in "cb":                   # GNU cut counts bytes for both
                io.out(bytes(raw[i] for i in keep(len(raw))) + b"\n")
                continue
            p = dec(raw).split(sep)
            if len(p) > 1 or "s" not in d:
                io.out((sep.join(p[i] for i in keep(len(p))) if len(p) > 1 else p[0]) + "\n")
    return code


@tool("tr")
def t_tr(sh, st, io, args):
    o, sets = flags(args, "dscC", {"delete": "d", "squeeze-repeats": "s", "complement": "c"})
    on = {"c" if k == "C" else k for k, _ in o}

    def chars(s):
        s = re.sub(r"\[:(\w+):\]", lambda m: {"upper": "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "lower": "abcdefghijklmnopqrstuvwxyz", "digit": "0123456789", "space": " \t\n\r\v\f", "blank": " \t",
                                              "alpha": "A-Za-z", "alnum": "A-Za-z0-9", "punct": "!\"#$%&'()*+,\\-./:;<=>?@[\\\\]^_`{|}~"}.get(m[1]) or "\0bad", s)
        if "\0bad" in s:
            raise Usage("invalid character class")
        s = re.sub(r"\\-", "\0m", s)
        s = escapes(s, "c")[0]
        s = re.sub(r"([^\0])-(.)", lambda m: "".join(map(chr, range(ord(m[1]), ord(m[2]) + 1))) if m[1] != "\0" else m[0], s, flags=re.S)
        return s.replace("\0m", "-")
    if not sets or len(sets) < 2 and not on & {"d", "s"}:
        raise Usage("missing operand")
    a = [chars(x) for x in sets]
    text = dec(reader(io.fds[0]).read())
    into = (lambda c: c not in set(a[0])) if "c" in on else set(a[0]).__contains__
    if "d" in on:
        text = "".join(c for c in text if not into(c))
    elif len(a) > 1:
        b = a[1] + a[1][-1:] * max(0, len(a[0]) - len(a[1]))
        table = {} if "c" in on else dict(zip(a[0], b))
        text = "".join(b[-1] if "c" in on and into(c) else table.get(c, c) for c in text)
    if "s" in on:
        of = set(a[-1])
        text = re.sub(r"(.)\1+", lambda m: m[1] if (m[1] in of if len(a) > 1 or "c" not in on else into(m[1])) else m[0], text, flags=re.S)
    io.out(text)


@tool("tee")
def t_tee(sh, st, io, args):
    o, names = flags(args, "a", {"append": "a"})
    files = [open(st.path(n), "ab" if o else "wb") for n in names]
    try:
        for row in reader(io.fds[0]):
            for f in files:
                f.write(row)
            io.out(row)
    finally:
        for f in files:
            f.close()


def shown(path, name, st, long, human=False):
    s = os.lstat(path)
    if not long:
        return name
    try:
        import grp
        import pwd
        user, group = pwd.getpwuid(s.st_uid).pw_name, grp.getgrgid(s.st_gid).gr_name
    except (ImportError, KeyError):
        user, group = str(s.st_uid), str(s.st_gid)
    t = time.localtime(s.st_mtime)
    when = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][t.tm_mon - 1] + f" {t.tm_mday:2d} " + (time.strftime("%H:%M", t) if 0 <= time.time() - s.st_mtime < 15778476 else f" {t.tm_year}")
    return [stat.filemode(s.st_mode), str(s.st_nlink), user, group, size(s.st_size) if human else str(s.st_size), when, name + (f" -> {os.readlink(path)}" if stat.S_ISLNK(s.st_mode) else "")]


def size(n):
    if n < 1024:
        return str(n)
    for u in "KMGT":
        n = n / 1024
        if n < 1024:
            up = -(-n * 10 // 1) / 10
            return f"{up:.1f}{u}" if up < 10 else f"{int(-(-n // 1))}{u}"
    return f"{n:.0f}P"


@tool("ls")
def t_ls(sh, st, io, args):
    o, names = flags(args, "la1hdRtrSAFpn", {"all": "a", "color": "+", "recursive": "R", "human-readable": "h"})
    on, code, files, dirs = {k for k, _ in o}, 0, [], []

    def order(rows):
        stats = {x: os.lstat(p) for x, p in rows}
        rows = sorted(rows, key=lambda r: r[0])
        if "t" in on or "S" in on:
            rows.sort(key=lambda r: -(stats[r[0]].st_mtime_ns if "t" in on else stats[r[0]].st_size))
        return rows[::-1] if "r" in on else rows

    def tell(rows, total=False):
        long = "l" in on or "n" in on
        if long and total:
            io.out(f"total {sum(getattr(os.lstat(p), 'st_blocks', 0) for _, p in rows) // 2 if 'h' not in on else size(sum(getattr(os.lstat(p), 'st_blocks', 0) for _, p in rows) * 512)}\n")
        mark = lambda x, p: x + ("/" if on & {"F", "p"} and os.path.isdir(p) and not (os.path.islink(p) and "F" not in on) else "*" if "F" in on and os.path.isfile(p) and os.access(p, os.X_OK) else "")
        got = [shown(p, mark(x, p), st, long, "h" in on) for x, p in rows]
        if long:
            wide = [max((len(r[i]) for r in got), default=0) for i in range(5)]
            got = [f"{r[0]} {r[1].rjust(wide[1])} {r[2].ljust(wide[2])} {r[3].ljust(wide[3])} {r[4].rjust(wide[4])} {r[5]} {r[6]}" for r in got]
        io.out("".join(x + "\n" for x in got))
    for n in names or ["."]:
        p = st.path(n)
        if not os.path.lexists(p):
            io.err(f"ls: cannot access '{n}': No such file or directory")
            code = 2
        elif os.path.isdir(p) and "d" not in on:
            dirs.append((n, p))
        else:
            files.append((n, p))
    tell(order(files))
    first, todo = not files, order(dirs)
    loud = len(names) > 1 or "R" in on
    while todo:
        n, p = todo.pop(0)
        if loud:
            io.out(("" if first else "\n") + n + ":\n")
        first = False
        try:
            inside = [(x, os.path.join(p, x)) for x in os.listdir(p) if x[0] != "." or on & {"a", "A"}]
        except OSError as e:
            io.err(f"ls: cannot open directory '{n}': {e.strerror}")
            code = 2
            continue
        inside = order(inside + ([(".", p), ("..", os.path.join(p, ".."))] if "a" in on else []))
        tell(inside, True)
        if "R" in on:
            todo = [(n.rstrip("/") + "/" + x, q) for x, q in inside if x not in (".", "..") and os.path.isdir(q) and not os.path.islink(q)] + todo
    return code


@tool("find")
def t_find(sh, st, io, args):
    i, starts = 1, []
    while i < len(args) and args[i][:1] not in ("-", "(", "!"):
        starts.append(args[i])
        i += 1
    toks, pos, low, high, acts, batch = args[i:], 0, 0, 1 << 30, [], {}

    def arg():
        nonlocal pos
        pos += 1
        if pos > len(toks):
            raise Usage(f"missing argument to `{toks[-1]}'")
        return toks[pos - 1]

    def either():
        nonlocal pos
        a = [both()]
        while pos < len(toks) and toks[pos] in ("-o", "-or"):
            pos += 1
            a.append(both())
        return lambda p, q, d: any(f(p, q, d) for f in a)

    def both():
        nonlocal pos
        a = []
        while pos < len(toks) and toks[pos] not in ("-o", "-or", ")"):
            if toks[pos] in ("-a", "-and"):
                pos += 1
                continue
            a.append(one())
        return lambda p, q, d: all(f(p, q, d) for f in a)

    def one():
        nonlocal low, high, pos
        t = arg()
        if t in ("!", "-not"):
            f = one()
            return lambda p, q, d: not f(p, q, d)
        if t == "(":
            f = either()
            if arg() != ")":
                raise Usage("expected `)'")
            return f
        if t in ("-name", "-iname", "-path", "-ipath", "-wholename"):
            rx = re.compile(pattern([(c, False) for c in arg()]) + r"\Z", re.S | (re.I if t[1] == "i" else 0))
            return (lambda p, q, d: rx.match(p.rstrip("/").rsplit("/", 1)[-1]) is not None) if t.endswith("name") and t != "-wholename" else lambda p, q, d: rx.match(p) is not None
        if t == "-type":
            k = arg().split(",")
            return lambda p, q, d: ("l" if os.path.islink(q) else "d" if os.path.isdir(q) else "f") in k
        if t in ("-maxdepth", "-mindepth"):
            n = number(arg())
            low, high = (low, n) if t == "-maxdepth" else (n, high)
            return lambda p, q, d: True
        if t in ("-size", "-mtime", "-mmin"):
            v = arg()
            m = re.fullmatch(r"([+-]?)(\d+)([ckMG]?)", v)
            if not m:
                raise Usage(f"invalid argument `{v}' to `{t}'")
            unit, n = {"c": 1, "": 512, "k": 1024, "M": 1 << 20, "G": 1 << 30}[m[3]], int(m[2])

            def size_or_age(p, q, d):
                s = os.lstat(q)
                x = -(-s.st_size // unit) if t == "-size" else int((time.time() - s.st_mtime) // (86400 if t == "-mtime" else 60))
                return x > n if m[1] == "+" else x < n if m[1] == "-" else x == n
            return size_or_age
        if t == "-newer":
            m = os.stat(st.path(arg())).st_mtime_ns
            return lambda p, q, d: os.lstat(q).st_mtime_ns > m
        if t == "-empty":
            return lambda p, q, d: not os.listdir(q) if os.path.isdir(q) else os.path.getsize(q) == 0
        if t == "-prune":
            return lambda p, q, d: pruned.append(p) or True
        if t in ("-print", "-print0"):
            acts.append(t)
            return lambda p, q, d: io.out(p + ("\n" if t == "-print" else "\0")) or True
        if t == "-delete":
            acts.append(t)
            return lambda p, q, d: (os.rmdir(q) if os.path.isdir(q) and not os.path.islink(q) else os.remove(q)) or True
        if t == "-exec":
            acts.append(t)
            cmd = []
            while (a := arg()) not in (";", "+"):
                cmd.append(a)
            if a == "+":
                key = len(batch)
                batch[key] = (cmd, [])
                return lambda p, q, d: batch[key][1].append(p) or True

            def do(p, q, d):
                io.flush()
                return sh.simple(("cmd", [], [[("q", x.replace("{}", p))] for x in cmd], []), st.copy(), io.fds) == 0
            return do
        raise Usage(f"unknown predicate `{t}' (pysh, the shell in Python, does not have it)")
    pruned, code = [], 0
    want = either() if toks else lambda p, q, d: True
    if pos < len(toks):
        raise Usage(f"unexpected `{toks[pos]}'")
    deep = "-delete" in acts

    def walk(p, d):
        q = st.path(p)
        kids = lambda: [p.rstrip("/") + "/" + e if p != "/" else "/" + e for e in sorted(os.listdir(q))] if os.path.isdir(q) and not os.path.islink(q) and d < high else ()
        if deep:
            for k in kids():
                walk(k, d + 1)
        if d >= low and want(p, q, d) and not acts:
            io.out(p + "\n")
        if not deep and p not in pruned:
            for k in kids():
                walk(k, d + 1)
    for s in starts or ["."]:
        if not os.path.lexists(st.path(s)):
            io.err(f"find: '{s}': No such file or directory")
            code = 1
            continue
        walk(s, 0)
    for cmd, got in batch.values():
        if got:
            io.flush()
            at = cmd.index("{}")
            code = sh.simple(("cmd", [], [[("q", x)] for x in cmd[:at] + got + cmd[at + 1:]], []), st.copy(), io.fds) or code
    return code


@tool("mkdir", "rmdir")
def t_mkdir(sh, st, io, args):
    o, names = flags(args, "pm:v", {"parents": "p"})
    code, deep = 0, any(k == "p" for k, _ in o)
    for n in names:
        try:
            if args[0] == "rmdir":
                os.rmdir(st.path(n))
            elif deep:
                os.makedirs(st.path(n), exist_ok=True)
            else:
                os.mkdir(st.path(n))
        except OSError as e:
            io.err(f"mkdir: cannot create directory '{n}': {e.strerror}" if args[0] == "mkdir" else f"rmdir: failed to remove '{n}': {e.strerror}")
            code = 1
    return code


@tool("rm")
def t_rm(sh, st, io, args):
    o, names = flags(args, "rRfvd", {"recursive": "r", "force": "f"})
    on, code = {k.lower() for k, _ in o}, 0
    if not names and "f" not in on:
        raise Usage("missing operand")
    for n in names:
        p = st.path(n)
        if os.path.normpath(p) in (os.path.normpath(st.cwd), os.path.dirname(os.path.normpath(st.cwd)), os.path.normpath(os.path.abspath(os.sep))):
            io.err(f"rm: refusing to remove '{n}'")
            code = 1
            continue
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                if "r" not in on:
                    raise OSError(21, "Is a directory")
                shutil.rmtree(p)
            elif os.path.lexists(p) or "f" not in on:
                os.remove(p)
        except OSError as e:
            io.err(f"rm: cannot remove '{n}': {e.strerror}")
            code = 1
    return code


@tool("cp", "mv")
def t_cp(sh, st, io, args):
    o, names = flags(args, "rRapfvnT" if args[0] == "cp" else "fvnT", {"recursive": "r", "archive": "a", "force": "f"})
    on, code = {k for k, _ in o}, 0
    if len(names) < 2:
        raise Usage("missing file operand" if not names else f"missing destination file operand after '{names[0]}'")
    to = st.path(names[-1])
    into = os.path.isdir(to) and "T" not in on
    if len(names) > 2 and not into:
        raise Usage(f"target '{names[-1]}': No such file or directory")
    for n in names[:-1]:
        p = st.path(n)
        q = os.path.join(to, os.path.basename(os.path.normpath(p))) if into else to
        try:
            if not os.path.lexists(p):
                io.err(f"{args[0]}: cannot stat '{n}': No such file or directory")
                code = 1
            elif "n" in on and os.path.lexists(q):
                pass
            elif os.path.exists(q) and os.path.samefile(p, q):
                io.err(f"{args[0]}: '{n}' and '{names[-1]}' are the same file")
                code = 1
            elif args[0] == "mv":
                if os.path.isfile(q):
                    try:
                        os.replace(p, q)
                    except OSError:            # another file system
                        os.remove(q)
                        shutil.move(p, q)
                else:
                    shutil.move(p, q)
            elif os.path.isdir(p):
                if not on & {"r", "R", "a"}:
                    io.err(f"cp: -r not specified; omitting directory '{n}'")
                    code = 1
                else:
                    shutil.copytree(p, q, symlinks=True, dirs_exist_ok=True, copy_function=shutil.copy2 if on & {"a", "p"} else shutil.copy)
            else:
                (shutil.copy2 if on & {"a", "p"} else shutil.copy)(p, q)
        except OSError as e:
            io.err(f"{args[0]}: cannot {'create regular file' if args[0] == 'cp' else 'move to'} '{names[-1]}': {e.strerror}")
            code = 1
    return code


@tool("touch")
def t_touch(sh, st, io, args):
    o, names = flags(args, "c")
    for n in names:
        if os.path.exists(st.path(n)):
            os.utime(st.path(n))
        elif not o:
            open(st.path(n), "ab").close()


@tool("chmod")
def t_chmod(sh, st, io, args):
    if len(args) < 3:
        raise Usage("missing operand")
    for n in args[2:]:
        p = st.path(n)
        now = stat.S_IMODE(os.stat(p).st_mode)
        if re.fullmatch(r"[0-7]{3,4}", args[1]):
            now = int(args[1], 8)
        else:
            for part in args[1].split(","):
                m = re.fullmatch(r"([ugoa]*)([+-])([rwx]+)", part)
                if not m:
                    raise Usage(f"mode {args[1]} is not supported")
                bits = sum({"r": 4, "w": 2, "x": 1}[c] * sum({"u": 64, "g": 8, "o": 1}[w] for w in ("ugo" if not m[1] or "a" in m[1] else set(m[1]))) for c in set(m[3]))
                now = now | bits if m[2] == "+" else now & ~bits
        os.chmod(p, now)


@tool("seq")
def t_seq(sh, st, io, args):
    if args[1:] and args[1].startswith("-s"):
        o, rest = ({"s": args[1][2:]}, args[2:]) if args[1][2:] else ({"s": args[2] if len(args) > 2 else ""}, args[3:])
    else:
        o, rest = {}, args[1:]
    if not rest or not all(re.fullmatch(r"-?\d+", x) for x in rest) or len(rest) > 3:
        raise Usage("only whole numbers are supported")
    n = list(map(int, rest))
    a, step, b = (1, 1, n[0]) if len(n) == 1 else (n[0], 1, n[1]) if len(n) == 2 else n
    if not step:
        raise Usage("invalid Zero increment value: '0'")
    r = range(a, b + (1 if step > 0 else -1), step)
    if r:
        for i in r[:-1]:
            io.out(str(i) + o.get("s", "\n"))
        io.out(f"{r[-1]}\n")


@tool("basename", "dirname", "realpath")
def t_names(sh, st, io, args):
    rest = args[1:]
    if not rest or rest[0].startswith("-"):
        raise Usage("missing operand" if not rest else f"{rest[0]} is not supported")
    if args[0] == "basename":
        b = rest[0].rstrip("/").rsplit("/", 1)[-1] or "/"
        io.out((b.removesuffix(rest[1]) if len(rest) > 1 and b != rest[1] else b) + "\n")
    else:
        for x in rest:
            io.out((os.path.realpath(st.path(x)) if args[0] == "realpath" else os.path.dirname(x.rstrip("/")) or ("/" if x.startswith("/") else ".")) + "\n")


def main(argv):
    opts = set()
    if argv[:1] == ["--pipefail"]:
        opts, argv = {"pipefail"}, argv[1:]
    st = State(os.environ, os.getcwd())
    st.vars.setdefault("PWD", st.cwd)
    st.opts = opts
    try:
        try:
            tree = Parser(argv[0]).program()
        except SyntaxError as e:
            IO((0, 1, 2)).err(f"bash: -c: line 1: {e.msg}")
            return 2
        return Shell(st).run(tree, st, [0, 1, 2])
    except Leave as e:
        return e.code
    except Loop:
        return 0
    except BrokenPipeError:
        return 141
    except (Unsupported, Usage) as e:
        put(2, (f"pysh, the shell in Python: not supported: {e}. Use Python for it.\n" if isinstance(e, Unsupported) else f"{e}\n").encode("utf-8", "surrogateescape"))
        return 2


if __name__ == "__main__":
    code = main(sys.argv[1:])
    os._exit(code & 255)                       # what still runs with & is not waited for, as in Bash
