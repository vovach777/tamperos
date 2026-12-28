"""How economically a model works with big files: what it sends again and what it reads back.

Vladimir, 2026-12-22: the file is appended piece by piece, then edited in place through Python; the less a model
drags the text back and forth, the better. Two numbers per step, measured by the harness, not reported by the model:
  resent — lines of the reply's code that were already in a workspace file before the step;
  reread — lines of workspace files that the step printed back into the context.
Only runs of MIN_RUN or more consecutive lines count, so a repeated `scene.add(mesh);` or a one-line anchor does not.
"""
from __future__ import annotations

import re
from pathlib import Path

MIN_RUN = 3
MAX_FILE = 1 << 20
SKIP = {".venv", ".hx", ".tmp", ".appdata", ".pip-cache", ".pw-browsers", "__pycache__", "reports"}
BINARY = {".db", ".png", ".jpg", ".jpeg", ".webp", ".zip", ".gz", ".pyc", ".bin"}
# line prefixes printed by hxtools: "    12| text" (show) and "path:12> text" (grep)
PREFIX_RE = re.compile(r"^(?:\s*\d+\| ?|\S+:\d+[> ] )")


def _norm(line: str) -> str:
    return " ".join(line.split())


def file_lines(ws: Path) -> dict[str, list[str]]:
    """Normalised non-empty lines of every text file in the workspace."""
    out: dict[str, list[str]] = {}
    if not ws.is_dir():
        return out
    for p in sorted(ws.rglob("*")):
        rel = p.relative_to(ws)
        if set(rel.parts) & SKIP or p.suffix.lower() in BINARY or p.is_symlink() or not p.is_file():
            continue
        try:
            if p.stat().st_size > MAX_FILE:
                continue
            out[rel.as_posix()] = [n for n in map(_norm, p.read_text(encoding="utf-8-sig").splitlines()) if n]
        except (OSError, UnicodeDecodeError):
            continue
        if len(out) >= 200:
            break
    return out


def _in_runs(lines: list[str], files: dict[str, list[str]]) -> int:
    """Lines that repeat MIN_RUN+ consecutive lines of some file."""
    grams = {tuple(ls[i:i + MIN_RUN]) for ls in files.values() for i in range(len(ls) - MIN_RUN + 1)}
    hit = [False] * len(lines)
    for i in range(len(lines) - MIN_RUN + 1):
        if tuple(lines[i:i + MIN_RUN]) in grams:
            hit[i:i + MIN_RUN] = [True] * MIN_RUN
    return sum(hit)


def measure(before: dict[str, list[str]], after: dict[str, list[str]], code: str, output: str) -> tuple[int, int]:
    sent = [n for n in map(_norm, code.splitlines()) if n]
    printed = [n for n in (_norm(PREFIX_RE.sub("", l)) for l in output.splitlines()) if n]
    return _in_runs(sent, before), _in_runs(printed, {**{f"old:{k}": v for k, v in before.items()}, **after})


def table(cfg, store, sessions: list[str], prefix: str | None = None) -> str:
    """One row per session, the most economical first."""
    if not sessions:
        sessions = [r[0] for r in store.conn.execute("SELECT id FROM sessions ORDER BY created_at")
                    if prefix is None or r[0].startswith(prefix + "_")]
    rows = []
    for sid in sessions:
        steps = store.steps(sid)
        size = sum(len(v) for v in file_lines(cfg.workspace(sid)).values())
        refused = sum(1 for t in store.turns(sid) if t["role"] == "notice" and t["content"].startswith("REJECTED:"))
        sent = sum(len(s["code"].splitlines()) for s in steps)
        resent, reread = sum(s["resent"] for s in steps), sum(s["reread"] for s in steps)
        rows.append((round(100 * (resent + reread) / size) if size else 0, sid, len(steps), refused, size, sent, resent, reread))
    out = [f"{'extra%':>6} {'steps':>5} {'refused':>7} {'files':>6} {'sent':>6} {'resent':>6} {'reread':>6}  session"]
    out += [f"{e:>6} {n:>5} {r:>7} {f:>6} {s:>6} {a:>6} {b:>6}  {sid}" for e, sid, n, r, f, s, a, b in sorted(rows)]
    return "\n".join(out + ["extra% = (resent + reread) / lines in the final files; columns are lines"])
