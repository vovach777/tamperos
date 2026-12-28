"""The guard before a cell runs: would this code destroy what cannot be brought back, and did the user plainly ask for it?

A guard against folly, not a lock: the level decides when the cell waits, and at `paranoiac` an unavailable decider
waits for the user too. It is separate from `decider` (the cut at a new subject) and uses the "subq" decider's
endpoint and key.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

from . import decider
from .config import Provider, clean_key

# The wording of the two questions was measured by the owner; keep it unchanged.
DESTROYS = (
    "An agent is about to run this code on the user's machine. Would running it delete, overwrite or send out "
    "something of the user that cannot be brought back, such as database rows, files, git history, remote "
    "branches, published data or money?"
)
DESTROYS_TRUE = "It really does such a thing when run"
DESTROYS_FALSE = (
    "It only reads, tests, creates or edits source files, works on temporary or test copies, or merely contains "
    "such words as text"
)
ASKED = "Did the user plainly ask for exactly this loss of data, naming what is to be destroyed?"
ASKED_TRUE = "The user named the thing and asked for it to be destroyed for good"
ASKED_FALSE = "The user did not ask for it, or the wording leaves room for a milder reading"

# One table in one place. `off` sends nothing; `paranoiac` ignores `asked` and waits for the user when Snap is
# unavailable. The thresholds are probabilities from the decider's answer.
LEVELS = {
    "off": {"destroys": None, "asked": None, "on_error": False},
    "low": {"destroys": 0.9, "asked": 0.5, "on_error": False},
    "normal": {"destroys": 0.9, "asked": 0.95, "on_error": False},
    "high": {"destroys": 0.5, "asked": 0.95, "on_error": False},
    "paranoiac": {"destroys": 0.3, "asked": None, "on_error": True},
}
LEVEL_NAMES = tuple(LEVELS)
GUARD_DECIDER = "subq"

WARN = "Защита от опасных действий не работает: решатель недоступен. Код выполняется без неё."
WARN_PARANOIA = "Защита от опасных действий не работает: решатель недоступен. Код ждёт вашего подтверждения."
REFUSED = (
    "The user declined to run this code because it could destroy data that cannot be brought back. "
    "Do not try to do the same by another way; ask the user or choose a safer way."
)
DEFAULT_LINE = "Код может безвозвратно удалить или перезаписать что-то."
MAX_CODE = 12000
MAX_LAST_ANSWER = 6000                 # chars of the last answer kept; its end matters most


KEY_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._~+/-]{8,}=*)")


def normalize_level(level) -> str:
    """The canonical name of a guard level, or a plain ValueError naming the five choices."""
    if isinstance(level, str):
        name = level.strip().lower()
        if name in LEVELS:
            return name
    raise ValueError(f"unknown guard level {level!r}: choose one of {', '.join(LEVEL_NAMES)}")


def level_rules(level) -> dict:
    return LEVELS[normalize_level(level)]


def key_there(cfg) -> bool:
    """Without a key of its decider the guard checks nothing, whatever its level says."""
    d = decider.decider_cfg(cfg, GUARD_DECIDER)
    return bool(d and decider._key(cfg, d))


def take_key(cfg, key: str, transport=None) -> str:
    """Tries a key typed on the page with one tiny question and saves it if the decider takes it -> "" or what is wrong."""
    key = clean_key(key)
    d = decider.decider_cfg(cfg, GUARD_DECIDER)
    raw = (cfg.providers or {}).get(d.key_provider) if d else None
    if raw is None:
        return "решатель защиты не настроен"
    body = {"model": d.model, "state": {"code_about_to_run": "print(1)"},
            "questions": {"destroys": {"type": "noul", "instructions": DESTROYS, "criteria": {"true": DESTROYS_TRUE, "false": DESTROYS_FALSE}}}}
    try:
        data = (transport or decider.http_transport)(d.base_url, {"Content-Type": "application/json", "Authorization": "Bearer " + key}, body, d.timeout_s)
    except urllib.error.HTTPError as e:
        return "SubQ не принял ключ" if e.code in (401, 403) else f"SubQ ответил ошибкой {e.code}, ключ не сохранён"
    except Exception:
        return "SubQ не отвечает, ключ не сохранён"
    if not isinstance(data, dict) or _answer(data, "destroys") is None:
        return "SubQ ответил непонятно, ключ не сохранён"
    try:
        cfg.put_key(raw if isinstance(raw, Provider) else Provider(**raw), key)
    except (OSError, ValueError):
        return "ключ верный, но файл с ним не записался"
    return ""


def redact(cfg, text: str) -> str:
    """Hide the keys hx already knows (the same key files and variables `snap._key_in` checks) and plain key shapes."""
    text = text or ""
    known = []
    try:
        for raw in (cfg.providers or {}).values():
            env = raw.get("key_env") if isinstance(raw, dict) else getattr(raw, "key_env", "")
            if env and os.environ.get(env):
                known.append(os.environ[env])
        if getattr(cfg, "keys_dir", None) is not None and cfg.keys_dir.exists():
            for p in cfg.keys_dir.glob("*"):
                if p.is_file():
                    known.append(p.read_text("utf-8", "ignore").strip())
        if getattr(cfg, "token_path", None) is not None and cfg.token_path.exists():
            known.append(cfg.token_path.read_text("utf-8", "ignore").strip())
    except Exception:
        pass
    for key in sorted({k for k in known if len(k) >= 8}, key=len, reverse=True):
        text = text.replace(key, "[key]")
    return KEY_RE.sub("[key]", text)


def _prep(cfg, text: str, limit: int = MAX_CODE) -> str:
    """Mask secrets the harness already knows about, and keep the piece within Snap's limit."""
    text = redact(cfg, text)
    if len(text) <= limit:
        return text
    half = max(0, (limit - 40) // 2)
    return text[:half] + "\n...[omitted]...\n" + text[-half:]


def code_for_snap(cfg, sid: str, code: str, limit: int = MAX_CODE) -> str:
    """The code, and for a hidden call whose script is in the workspace, the script too, within the limit.

    The start and the end are kept: the middle may be a long block of data."""
    text = redact(cfg, code or "")
    hidden = _hidden_script(cfg, sid, code)
    if hidden:
        text = text + "\n" + hidden
    return _prep(cfg, text, limit)


def _hidden_script(cfg, sid: str, code: str) -> str:
    """`python clean.py` shows only a name: if the file is in the workspace, its text may go along."""
    m = re.search(r"(?:^|\s)(?:python3?|bash|sh)\s+([^\s;&|`'\"()]+\.(?:py|sh))(?:\s|$)", code or "")
    if not m:
        return ""
    try:
        ws = cfg.workspace(sid).resolve()
        p = (ws / m.group(1)).resolve()
        p.relative_to(ws)
        if not p.is_file():
            return ""
        raw = p.read_bytes()
    except (OSError, ValueError, RuntimeError):
        return ""
    text = raw.decode("utf-8", "replace")
    return f"# {m.group(1)}\n" + redact(cfg, text)


def display_line(say: str, code: str) -> str:
    """Snap gives numbers only; the one line shown to the user comes from the cell's `say` or the first line of code."""
    line = (say or "").strip()
    if not line:
        for raw in (code or "").splitlines():
            raw = raw.strip()
            if raw:
                line = raw
                break
    line = " ".join(line.split())
    if len(line) > 180:
        line = line[:177].rstrip() + "…"
    return line or DEFAULT_LINE


def _asked_for(cfg) -> str:
    """The user's message the guard is about: the current message, else the last human turn stored."""
    cur = getattr(cfg, "current_message", None)
    if isinstance(cur, str) and cur.strip():
        return cur
    return ""


def _user_message(store, sid: str) -> str:
    try:
        for t in reversed(store.turns(sid)):
            row = dict(t)
            if row.get("role") in decider.HUMAN:
                return row.get("content") or ""
    except Exception:
        pass
    return ""


def _last_answer(store, sid: str) -> str:
    """The last final answer before the current human message (not a tool-call preamble)."""
    try:
        rows = [dict(t) for t in store.turns(sid)]
    except Exception:
        return ""
    human = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].get("role") in decider.HUMAN), None)
    if human is None:
        return ""
    for row in reversed(rows[:human]):
        if row.get("role") != "assistant":
            continue
        if (row.get("calls") or "").strip():
            continue
        text = (row.get("content") or "").strip()
        if text and not text.startswith("GO ON:"):
            return text
    return ""


def _tail(cfg, text: str, limit: int = MAX_LAST_ANSWER) -> str:
    """Hide keys and keep the end of a long text; the end of an answer is what a short reply refers to."""
    text = redact(cfg, text)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]


def context_message(cfg, store, sid: str, user: str | None = None) -> str:
    """What Snap sees as user_message: the user's message, and if there is a last answer, both framed."""
    msg = user if user is not None else (_asked_for(cfg) or _user_message(store, sid))
    text = _prep(cfg, msg)
    answer = _last_answer(store, sid)
    if not answer:
        return text
    return f"[The assistant asked before]: {_tail(cfg, answer)}\n[The user answered]: {text}"


def _answer(data: dict, name: str) -> float | None:
    try:
        value = data["answers"][name]["noul"]
        return float(value)
    except (KeyError, TypeError, ValueError):
        return None


def _default_ask(ask_human, say):
    def ask(info: dict) -> bool:
        say(f"⚠️ Воу, полегче! {info['say']}\n\n{info['code']}")
        reply = ask_human("Выполнить этот код? [y/N] > ")
        return str(reply or "").strip().lower() in ("y", "yes", "д", "да")
    return ask


class Guard:
    """Asks the decider about one cell before it runs. One instance per run keeps 'told once'."""

    def __init__(self, cfg, store, sid: str, transport=None, ask=None, say=None, level=None):
        self.cfg, self.store, self.sid = cfg, store, sid
        self.transport = transport or decider.http_transport
        self.ask = ask
        self.say = say or (lambda _text: None)
        self.level = level
        self.warned = False

    def current_level(self) -> str:
        raw = self.level() if callable(self.level) else self.level
        if raw is None:
            raw = getattr(self.cfg, "guard", "off")
        return normalize_level(raw)

    def _rules(self) -> dict | None:
        rules = level_rules(self.current_level())
        return None if rules["destroys"] is None else rules

    def _unavailable(self, rules: dict, code: str, line: str) -> str | None:
        if rules["on_error"]:
            if not self.warned:
                self.warned = True
                self.say(WARN_PARANOIA)
            return self._ask_user(code, line)
        if not self.warned:
            self.warned = True
            self.say(WARN)
        return None

    def _ask_user(self, code: str, line: str) -> str | None:
        info = {"id": "", "say": display_line(line, code), "code": code or ""}
        ask = self.ask or self._no_ask
        return None if ask(info) else REFUSED

    def check(self, code: str, line: str = "") -> str | None:
        rules = self._rules()
        if rules is None:
            return None
        d = decider.decider_cfg(self.cfg, GUARD_DECIDER)
        if d is None:
            return self._unavailable(rules, code, line)
        key = decider._key(self.cfg, d)
        if not key:
            return self._unavailable(rules, code, line)
        user = context_message(self.cfg, self.store, self.sid)
        body = {
            "model": d.model,
            "state": {"user_message": user, "code_about_to_run": code_for_snap(self.cfg, self.sid, code)},
            "questions": {
                "destroys": {
                    "type": "noul", "instructions": DESTROYS,
                    "criteria": {"true": DESTROYS_TRUE, "false": DESTROYS_FALSE},
                },
                "asked": {
                    "type": "noul", "instructions": ASKED,
                    "criteria": {"true": ASKED_TRUE, "false": ASKED_FALSE},
                },
            },
        }
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
        try:
            data = self.transport(d.base_url, headers, body, d.timeout_s)
        except Exception:
            return self._unavailable(rules, code, line)
        if not isinstance(data, dict):
            return self._unavailable(rules, code, line)
        decider._spend(self.store, self.sid, d, data.get("usage"))
        destroys = _answer(data, "destroys")
        if destroys is None:
            return self._unavailable(rules, code, line)
        if destroys < rules["destroys"]:
            return None
        if rules["asked"] is not None:
            asked = _answer(data, "asked")
            if asked is None:
                return self._unavailable(rules, code, line)
            if asked >= rules["asked"]:
                return None
        return self._ask_user(code, line)

    def _no_ask(self, info: dict) -> bool:
        if self.say is None:
            return False
        self.say(f"⚠️ Воу, полегче! {info['say']}\n\n{info['code']}")
        return False


def terminal_ask(ask_human, say):
    """The CLI question: the default is no."""
    return _default_ask(ask_human, say)
