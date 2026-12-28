"""The contract Qwen4 35B wrote for itself, asked from nothing for fewer steps and fewer tokens (research/v3/ask_contract.py, qwen4_contract/final.md).
contract_ops.md is its text word for word; here is its part for the programmer. On with "v3_try": ["ops"]. One reply is a batch: one command a line, bodies up to a line EOF.
Files, checks and records are those of v3; the model is shown the sections ##N and nothing else."""
import fnmatch
import json
import os
import re
from pathlib import Path

from . import blocks

OPS = ("LS", "RD", "GR", "WR", "ED", "RP", "PY", "RUN", "CHK", "DONE")
BODY = ("WR", "ED", "PY")
FLAGS = {"LS": (), "RD": (), "GR": ("max", "ctx", "count"), "WR": ("app",), "ED": (), "RP": ("dry", "n"), "PY": ("to", "out"), "RUN": ("to", "out"), "CHK": ("to", "out")}
NEED = {"RD": 1, "GR": 1, "WR": 1, "ED": 1, "RP": 3, "RUN": 1}
SECTION, HEAD, TAIL, REPLY, LIMIT, WIDTH = 3700, 3000, 700, 20000, 40, 200
OWN = re.compile(r"_o\d+\.txt$|_p\.py$")

# Qwen4 sends these commands through its native tool channel, and a server that was given no tools drops them without a word (12 replies of 32 came empty).
# One declared tool keeps them; text() turns them back into lines.
TOOLS = [{"type": "function", "function": {"name": "batch", "description": "Выполнить пачку команд контракта", "parameters": {
    "type": "object", "properties": {"text": {"type": "string", "description": "команды, по одной на строку, как в контракте"}}, "required": ["text"]}}}]


def from_calls(calls: list) -> str:
    out = []
    for c in calls:
        f = c.get("function") or {}
        name, args = f.get("name") or "", f.get("arguments") or "{}"
        try:
            args = json.loads(args) if isinstance(args, str) else args
        except ValueError:
            args = {"text": args}
        args = args if isinstance(args, dict) else {"text": str(args)}
        body = str(args.pop("text", ""))
        head = " ".join([name] * (name != "batch") + [" ".join(x for x in (re.sub(r"\s*</?parameter.*", "", k, flags=re.S).strip(), str(v).strip()) if x) for k, v in args.items()]).strip()
        if head.split(" ")[0] in BODY and body and body.rstrip("\n").split("\n")[-1] != "EOF":
            body = body.rstrip("\n") + "\nEOF"
        out.append("\n".join(x for x in (head, body) if x))
    return "\n".join(out)


def contract() -> str:
    return (Path(__file__).parent / "contract_ops.md").read_text(encoding="utf-8").strip()


def commands(reply: str) -> tuple[list, bool]:
    """([(name, the rest of the line, body or None, error)], whether DONE is there)."""
    out, lines, i = [], reply.replace("\r\n", "\n").split("\n"), 0
    while i < len(lines):
        name, _, rest = lines[i].strip().partition(" ")
        i += 1
        if name == "DONE":
            return out, True
        if name in BODY:
            end = next((j for j in range(i, len(lines)) if lines[j] == "EOF"), None)
            out.append((name, rest, lines[i:end], "" if end is not None else f"E EOF op={name}"))
            i = len(lines) if end is None else end + 1
        elif name in OPS:
            out.append((name, rest, None, ""))
        elif re.fullmatch(r"[A-Z]{2,8}", name) and not re.search("[а-яё]", rest):     # a word of the talk around the commands is passed over
            out.append((name, rest, None, f"E PARSE msg=unknown-op:{name}"))
    return out, False


def parse(reply: str) -> tuple[list, str]:
    """As v3.parse: the whole batch is one block."""
    cmds, done = commands(reply)
    b = blocks._Block("OPS", {})
    b.body, b.closed = [reply], True
    return [b] if cmds else [], "DONE" if done else ""


def _tokens(line: str) -> list:
    """[(text, was it quoted)]"""
    out, cur, quoted, inside, i = [], "", False, False, 0
    while i < len(line):
        c = line[i]
        if inside and c == "\\" and line[i + 1:i + 2] in ('"', "\\"):
            cur += line[i + 1]
            i += 1
        elif c == '"':
            inside, quoted = not inside, True
        elif c.isspace() and not inside:
            if cur or quoted:
                out.append((cur, quoted))
            cur, quoted = "", False
        else:
            cur += c
        i += 1
    return out + ([(cur, quoted)] if cur or quoted else [])


class _Err(Exception):
    pass


def _args(name: str, rest: str) -> tuple[list, dict]:
    pos, opt = [], {}
    for text, quoted in _tokens(rest):
        m = None if quoted and not text.startswith("--") else re.match(r"--(\w+)(?:=(.*))?$", text, re.S)
        if m and m[1] in FLAGS[name]:
            opt[m[1]] = m[2] if m[2] is not None else True
        elif m and name not in ("RUN", "CHK"):
            raise _Err(f"E PARSE msg=key:{m[1]}")
        elif name == "GR" and not quoted and text in ("-i", "-l"):
            opt[text[1]] = True
        else:
            pos.append(text)
    for k in ("max", "ctx", "to", "n"):
        if k in opt:
            if not str(opt[k]).isdigit():
                raise _Err(f"E PARSE msg=value:{k}")
            opt[k] = int(opt[k])
    if len(pos) < NEED.get(name, 0):
        raise _Err("E PARSE msg=args")
    return pos, opt


class Batch:
    def __init__(self, ws: Path, run, check, names, human: str):
        """run(source, timeout) -> (output, exit code); check() -> the record of v3; names() -> the files of the workspace"""
        self.ws, self.run, self.check, self.names, self.human, self.failed = ws, run, check, names, human, ""

    def path(self, rel: str, write: bool = False, exists: bool = True) -> Path:
        p, bad = blocks._safe_path(self.ws, rel)
        if bad:
            raise _Err(f"E PATH p={rel}")
        if write and p.name == self.human:
            raise _Err("E PROTECT")
        if p.is_dir():
            raise _Err("E TYPE")
        if exists and not p.is_file():
            raise _Err(f"E NOFILE f={rel}")
        return p

    @staticmethod
    def text(p: Path) -> str:
        with open(p, encoding="utf-8", errors="surrogateescape", newline="") as f:
            return f.read()

    @staticmethod
    def save(p: Path, text: str) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".hxtmp")
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write(text)
        os.replace(tmp, p)

    def files(self, masks: list) -> list:
        every = sorted(f for f in self.names() if not OWN.search(f))
        return [f for f in every if not masks or any(fnmatch.fnmatch(f, m.removeprefix("./")) or fnmatch.fnmatch(f.rsplit("/", 1)[-1], m) for m in masks)]

    def ls(self, pos, opt, body):
        rows = []
        for f in self.files(pos):
            n = (self.ws / f).stat().st_size
            rows.append(f"{f} {n} {(self.ws / f).read_bytes().count(10) if n <= 20 << 20 else '-'}")
        return "", "\n".join(rows[:200] + ([f"[+{len(rows) - 200} more]"] if len(rows) > 200 else []))

    @staticmethod
    def cut(x: str) -> str:
        return x if len(x) <= WIDTH else f"{x[:WIDTH]}|+{len(x) - WIDTH}"

    def rd(self, pos, opt, body):
        rows = self.text(self.path(pos[0])).split("\n")
        rows = rows[:-1] if rows and rows[-1] == "" else rows
        a, b = 1, 100
        if len(pos) > 1:
            m = re.fullmatch(r"(-?\d+)(?:-(\d+))?", pos[1])
            if not m:
                raise _Err(f"E PARSE msg=range:{pos[1]}")
            a, b = int(m[1]), int(m[2] or m[1])
            if a < 0:
                a, b = len(rows) + a + 1, len(rows)
        a, last = max(1, a), min(b, len(rows))
        b = min(last, a + 399)
        return "", "\n".join([f"{i}:{self.cut(rows[i - 1].rstrip(chr(13)))}" for i in range(a, b + 1)] + ([f"[+{last - b} more]"] if b < last else []))

    def gr(self, pos, opt, body):
        try:
            rx = re.compile(re.escape(pos[0]) if opt.get("l") else pos[0], re.I if opt.get("i") else 0)
        except re.error as e:
            raise _Err(f"E REGEX msg={e}") from None
        top, ctx, out, total, shown, binary, big = opt.get("max", 30), opt.get("ctx", 0), [], 0, 0, 0, 0
        for f in self.files(pos[1:]):
            p = self.ws / f
            if p.stat().st_size > 32 << 20:
                big += 1
                continue
            with open(p, "rb") as h:
                if b"\0" in h.read(8192):
                    binary += 1
                    continue
            rows = self.text(p).split("\n")
            hits = [i for i, x in enumerate(rows) if rx.search(x)]
            total += len(hits)
            if opt.get("count"):
                out += [f"{f}: {len(hits)}"] if hits else []
                shown = total
                continue
            hits = hits[:max(0, top - shown)]
            shown += len(hits)
            out += [f"{f}:{i + 1}:{self.cut(rows[i].rstrip(chr(13)))}" for i in sorted({j for i in hits for j in range(max(0, i - ctx), min(len(rows), i + ctx + 1))})]
        return "", "\n".join(out + ([f"skip bin={binary} big={big}"] if binary or big else []) + [f"total={total} shown={shown}"])

    def wr(self, pos, opt, body):
        p = self.path(pos[0], write=True, exists=False)
        text = "".join(x + "\n" for x in body)
        self.save(p, (self.text(p) if opt.get("app") and p.is_file() else "") + text)
        return "", f"bytes={p.stat().st_size} lines={p.read_bytes().count(10)}"

    def ed(self, pos, opt, body):
        p = self.path(pos[0], write=True)
        text, pairs, at, state = self.text(p), [], [], ""
        for x in body:
            if x == "==OLD" and state == "":
                pairs.append(([], []))
                state = "OLD"
            elif x == "==NEW" and state == "OLD":
                state = "NEW"
            elif x == "==END" and state == "NEW":
                state = ""
            elif state:
                pairs[-1][state == "NEW"].append(x)
            elif x.strip():
                raise _Err("E PARSE msg=pairs")
        if state or not pairs:
            raise _Err("E PARSE msg=pairs")
        nl = "\r\n" if "\r\n" in text[:4096] else "\n"
        for old, new in pairs:
            old, new = nl.join(old), nl.join(new)
            k = text.count(old) if old else 0
            if k != 1:
                raise _Err(f"E EDIT got={k}")
            i = text.index(old)
            at.append(text.count("\n", 0, i) + 1)
            text = text[:i] + new + text[i + len(old):]
        self.save(p, text)
        return "", f"applied={len(pairs)}" + (f" lines={','.join(map(str, at))}" if len(at) <= 10 else "")

    def rp(self, pos, opt, body):
        out, reps, old, new = [], 0, pos[1], pos[2]
        if not old:
            raise _Err("E PARSE msg=args")
        for f in self.files([pos[0]]):
            text = self.text(self.ws / f)
            k = min(text.count(old), opt.get("n") or 1 << 60)
            if not k:
                continue
            if not opt.get("dry"):
                self.save(self.path(f, write=True), text.replace(old, new, k))
            out.append(f"{f}: {k}")
            reps += k
        return "", "\n".join(out + [f"files={len(out)} reps={reps}"])

    def process(self, src: str, opt: dict) -> tuple[str, str]:
        to = opt.get("to", 60)
        out, code = self.run(src, to)
        late = f"\nTIMEOUT: остановлено через {to} с\n"
        mark = f"TO t={to}" if late in out else f"rc={code}" if code else ""
        return self.away(mark, out.replace(late, ""), code, opt)

    def away(self, mark, out, code, opt):
        if not isinstance(opt.get("out"), str):
            return mark, out
        self.save(self.path(opt["out"], write=True, exists=False), out)
        return f"rc={code} written={len(out.encode('utf-8', 'replace'))}" + (" " + mark if mark.startswith("TO") else ""), out.encode("utf-8", "replace")[:200].decode("utf-8", "ignore")

    def py(self, pos, opt, body):
        self.save(self.ws / "_p.py", "\n".join(body) + "\n")
        return self.process("\n".join(body) + "\n", opt)

    def go(self, pos, opt, body):
        exe = pos[0]
        if exe in ("python", "python3") and len(pos) > 1:
            pos = pos[1:]
            exe = pos[0]
        if exe == self.human:
            return self.chk(pos[1:], opt, body)
        if exe.endswith(".py"):
            p = self.path(exe)
            return self.process(f"import runpy, sys\nsys.argv = {pos!r}\nrunpy.run_path({str(p)!r}, run_name='__main__')\n", opt)
        if exe not in ("gcc", "cc"):
            p = self.path(exe)
            pos = [str(p), *pos[1:]]
        return self.process("import subprocess, sys\ntry:\n    r = subprocess.run(" + repr(pos) + ", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)\n"
                            f"except OSError:\n    print('E NOEXEC exe=' + {exe!r}); sys.exit(127)\nsys.stdout.buffer.write(r.stdout); sys.stdout.flush()\nif r.returncode < 0: print('signal', -r.returncode)\n"
                            "sys.exit(r.returncode if r.returncode >= 0 else 128 - r.returncode)\n", opt)

    def chk(self, pos, opt, body):
        r = self.check(True)
        if r is None:
            raise _Err(f"E NOFILE f={self.human}")
        mark, out = self.away(f"rc={r['code']}" if r["code"] else "", r["out"], r["code"], opt)
        return mark, out.rstrip("\n") + f"\nVERDICT {'PASS' if r['ok'] else 'FAIL'}"

    def do(self, reply: str) -> str:
        cmds, _ = commands(reply)
        book = self.ws / ".hx" / "ops.json"
        n = json.loads(book.read_text())["n"] if book.is_file() else 0
        out, used = [], 0
        for i, (name, rest, body, bad) in enumerate(cmds):
            if used >= REPLY:
                out.append(f"STOP done={i} m={len(cmds)}")
                break
            n += 1
            mark, text = bad, ""
            if i >= LIMIT:
                mark = "E LIMIT"
            elif not bad:
                try:
                    pos, opt = _args(name, rest)
                    mark, text = getattr(self, {"RUN": "go"}.get(name, name.lower()))(pos, opt, body)
                except _Err as e:
                    mark = str(e)
                except OSError as e:
                    mark = f"E IOERR msg={e.strerror}"
            if mark.startswith(("E ", "rc=", "TO")) and not mark.startswith("rc=0") and name != "CHK":
                self.failed = f"{name} {mark}"
            text = text.encode("utf-8", "replace").decode("utf-8").rstrip("\n")
            raw = text.encode("utf-8")
            if len(raw) > SECTION:
                self.save(self.ws / f"_o{n}.txt", text + "\n")
                head, tail = raw[:HEAD].decode("utf-8", "ignore"), raw[-TAIL:].decode("utf-8", "ignore")
                head, tail = head.rsplit("\n", 1)[0], tail.split("\n", 1)[-1]
                mark = (mark + " " if mark else "") + f"cut={len(raw)}->_o{n}.txt"
                text = f"{head}\n…({len(raw) - len(head.encode()) - len(tail.encode())} B)…\n{tail}"
            part = f"##{n}" + (f" {mark}" if mark else "") + (f"\n{text}" if text else "")
            used += len(part.encode("utf-8"))
            out.append(part)
        book.parent.mkdir(exist_ok=True)
        book.write_text(json.dumps({"n": n}))
        return "\n".join(out)


def show(text: str) -> str:
    """An answer of v3 as the contract has it: sections only."""
    from . import v3
    text = re.sub(r"\A\[HARNESS\][^\n]*\n?", "", text).replace(v3.NO_BLOCKS, "E PARSE msg=no-commands")
    text = re.sub(r"(?m)^\[exit (\d+)\]\nПроверка не прошла, VERIFIED не выдан\.$", r"VERDICT FAIL", text)
    return text.rstrip("\n") or "(пусто)"
