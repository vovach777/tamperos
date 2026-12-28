"""One step of the loop, shared by both modes: model reply in -> observation out, all logged."""
from __future__ import annotations

from dataclasses import dataclass, asdict

from . import context, economy, tasks, transcript
from .config import Config, check_session_name
from .protocol import parse_reply
import re
import hashlib
import json
import shutil

from .sandbox import ensure_venv, run_step

PREVIEW_NAMES = ("preview.png", "preview.jpg", "preview.jpeg", "preview.webp")
MAX_IMAGE_BYTES = 8 << 20


def _preview_state(ws) -> dict:
    out = {}
    for n in PREVIEW_NAMES:
        p = ws / n
        if p.is_file() and not p.is_symlink():
            out[n] = (p.stat().st_mtime_ns, p.stat().st_size)
    return out


def capture_preview(cfg: Config, sid: str, before: dict) -> str | None:
    """If the step created/updated ./preview.*, keep an immutable copy in HOME/images and return its name.
    The copy (not the workspace file) is what the model sees next and what goes into training data."""
    ws = cfg.workspace(sid)
    after = _preview_state(ws)
    changed = [n for n, st in after.items() if before.get(n) != st]
    if not changed:
        return None
    name = max(changed, key=lambda n: after[n][0])
    src = ws / name
    if src.stat().st_size > MAX_IMAGE_BYTES:
        return None
    data = src.read_bytes()
    magic = {b"\x89PNG": ".png", b"\xff\xd8\xff": ".jpg", b"RIFF": ".webp"}
    ext = next((e for m, e in magic.items() if data.startswith(m)), None)
    if ext is None:
        return None
    images = cfg.home / "images"
    images.mkdir(exist_ok=True)
    if ext == ".png":
        # show the model a small picture; detail comes from crops it makes itself (hximg.crop)
        try:
            hximg = _hximg()
            im = hximg.read_png(str(src))
            if max(im["w"], im["h"]) > cfg.preview_max_side:
                tmp = images / ".thumb.png"
                import contextlib, io
                with contextlib.redirect_stdout(io.StringIO()):
                    hximg.thumb(im, cfg.preview_max_side, out=str(tmp))
                data = tmp.read_bytes()
                tmp.unlink()
        except (ValueError, OSError, KeyError, IndexError, __import__("zlib").error):
            pass   # unusual PNG flavour: send as is
    fname = hashlib.sha256(data).hexdigest()[:24] + ext
    (images / fname).write_bytes(data)
    return fname


def _hximg():
    import importlib.util
    from .sandbox import STDLIB_DIR
    spec = importlib.util.spec_from_file_location("hx_hximg", STDLIB_DIR / "hximg.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
from .store import Store, sha


@dataclass
class Outcome:
    kind: str                 # ran | done (task closed) | talk | rejected | limit | duplicate
    observation: str = ""     # text to feed back to the model (empty for done/talk)
    step_id: int | None = None
    exit_code: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def open_session(cfg: Config, store: Store, sid: str, goal: str | None, contract: str = "") -> None:
    check_session_name(sid)
    ws = cfg.workspace(sid)
    ws.mkdir(parents=True, exist_ok=True)
    row = store.session(sid)
    if cfg.use_session_venv and (row["contract"] if row else contract) != "rlm":      # rlm has one environment for all sessions: cfg.env
        ensure_venv(ws)
    if row is None:
        store.create_session(sid, goal or "", contract)      # no goal: the model greets the user and asks for one
    elif goal and goal.strip() != row["goal"].strip():
        store.set_goal(sid, goal)
    if (row["contract"] if row else contract) == "rlm":
        from . import versions
        versions.commit(cfg, sid, "start of the session")     # so the first answer has something to compare with
        if goal:
            _message_refs(store, sid, goal)


GO_ON = "GO ON:"


def go_on(store: Store, sid: str) -> None:
    """The user lets the model work on after the step limit without saying anything to it."""
    store.add_turn(sid, "notice", GO_ON + " the user lifted the step limit", "harness")


def at_limit(cfg: Config, store: Store, sid: str) -> bool:
    """The last step this goal may take has just been made: its result is kept and shown, the next request waits for the user."""
    return steps_since_goal(store, sid) >= cfg.max_steps


CACHED = ("\n[ПОВТОР] Этот шаг слово в слово повторяет предыдущий, поэтому второй раз он не выполнялся: выше прежний ответ. "
          "Продолжай с него. Если шаг и правда нужно выполнить ещё раз, измени код.")
LOOPED = ("\n[ПОВТОР] Ты зациклился: этот же шаг просишь уже {n}-й раз, и ответ каждый раз тот же. Ещё один повтор ничего не изменит. "
          "Скажи одной фразой, чего ты ждал от него и что оказалось не так, и сделай другой шаг: другой инструмент, другое место в файле или проверка самого "
          "предположения. Если не знаешь, что делать дальше, задай вопрос человеку, без блоков и со знаком вопроса.")
MAX_ASKED = 6                 # the same text this many times in a row: the user is asked
_asked: dict = {}             # (session, assistant turn, last word of the user) -> times asked; kept in memory only, it is noise and not history


def last_word(store: Store, sid: str) -> int:
    """The last time the user spoke or pressed "go on"."""
    return max((t["id"] for t in store.turns(sid) if t["role"] in ("user", "goal", "goal_edit") or t["role"] == "notice" and t["content"].startswith(GO_ON)), default=0)


def stopped(store: Store, sid: str) -> bool:
    """The trajectory rules stopped the work, and the user has not spoken since."""
    row = store.trajectory(sid)
    if row is None:
        return False
    st = json.loads(row["state"])
    return bool(st.get("stopped")) and last_word(store, sid) <= st.get("word", 0)


def _asked_again(store: Store, sid: str, turn_id: int) -> int:
    word = last_word(store, sid)
    k = (str(store.path) if hasattr(store, "path") else id(store), sid, turn_id, word)
    _asked[k] = _asked.get(k, 1) + 1
    return _asked[k]


def steps_since_goal(store: Store, sid: str) -> int:
    turns = store.turns(sid)
    # the budget resets whenever a human speaks (new goal or a "continue") or presses "go on" (a notice, see go_on)
    last_goal = max((t["id"] for t in turns if t["role"] in ("goal", "goal_edit", "user") or (t["role"] == "notice" and t["content"].startswith(GO_ON))), default=0)
    return sum(1 for s in store.steps(sid) if s["assistant_turn_id"] > last_goal)


def rejections_in_a_row(store: Store, sid: str) -> int:
    """Refused replies since the last executed step or human message. They do not count as steps,
    so without this a model stuck on a refused form would burn requests forever."""
    n = 0
    for t in reversed(store.turns(sid)):
        if t["role"] in ("goal", "goal_edit", "user", "observation"):
            break
        if t["role"] == "notice" and t["content"].startswith("REJECTED:"):
            n += 1
    return n


def _user_asked(store: Store, sid: str) -> bool:
    """The model is answering the user's own question (or /help), not a goal, an observation or a note like "go on"."""
    t = next((t for t in reversed(store.turns(sid)) if t["role"] not in ("assistant", "notice")), None)
    return t is not None and t["role"] == "user" and ("?" in t["content"] or t["content"].strip() == "/help")


def handle_reply(cfg: Config, store: Store, sid: str, reply: str, source: str,
                 snapshot: context.Built | None = None, again: bool = False) -> Outcome:
    """Log the model's reply, run its step if there is one, log the observation.
    Also refreshes the human-readable log HX_HOME/logs/<session>.md."""
    out = _handle_reply(cfg, store, sid, reply, source, snapshot, again)
    try:
        transcript.save(cfg.home, store, sid)
    except OSError:
        pass        # the readable log is a convenience; the DB is the record
    return out


def _handle_reply(cfg: Config, store: Store, sid: str, reply: str, source: str,
                  snapshot: context.Built | None = None, again: bool = False) -> Outcome:
    if store.session(sid) is None:
        raise KeyError(f"no session {sid!r}")
    last = store.last_assistant(sid)
    # The same text as the last reply is a retransmission (Vladimir's rule): the model did not get our answer, was told to go on and sent its
    # step again. It gets the same answer from the DB; nothing is run twice and nothing is written. `again`: the bridge saw a new message,
    # not the same one twice. A step that failed is tried anew then (a network error may pass), and so is one that was never run.
    if source == "bridge" and last is not None and last["content_sha"] == sha(reply):
        st = store.step_for_assistant(last["id"])
        obs = ""
        if st is not None and st["observation_turn_id"]:
            obs = store.conn.execute("SELECT content FROM turns WHERE id=?", (st["observation_turn_id"],)).fetchone()[0]
        if not again or (obs and st["exit_code"] == 0):
            task = store.task_at(sid)                      # the same question gets the same answer, the wait at the limit included
            wait = bool(obs) and task is not None and task["status"] == "open" and at_limit(cfg, store, sid)
            if again:
                n = _asked_again(store, sid, last["id"])
                obs += CACHED if n < 3 else LOOPED.format(n=n)
                wait = wait or n >= MAX_ASKED              # these cost requests and are not steps: the step limit would never see them
            return Outcome("limit" if wait else "duplicate", obs, st["id"] if st else None, st["exit_code"] if st else None)

    task = store.task_at(sid)
    if store.is_blocks(sid) and stopped(store, sid):
        return Outcome("limit", "[HARNESS]\nSTOP: работа остановлена. Человек должен сказать «продолжай».")      # nothing is written here either
    if task is not None and task["status"] == "open" and at_limit(cfg, store, sid):
        # reached earlier and not lifted: nothing is written, so that the very same reply can be made once the user lets it
        return Outcome("limit", f"[HARNESS]\nstep limit {cfg.max_steps} reached for this goal; waiting for the user.")

    if store.is_blocks(sid):
        from . import blocks_mode, v3
        return Outcome(*(v3 if store.session(sid)["contract"] == "v3" else blocks_mode).handle(cfg, store, sid, reply, source))

    turn_id = store.add_turn(sid, "assistant", reply, source)
    # Remember what the workspace looked like when this reply was written; export_sft rebuilds
    # the training context from it (bridge mode has no Built, so take the snapshot now).
    if snapshot is not None:
        store.save_context(turn_id, snapshot.snapshot, cfg.context_tokens, snapshot.used_tokens, cfg.max_code_lines, cfg.allow_browser)
    else:
        store.save_context(turn_id, context.full_snapshot(store, sid, cfg.workspace(sid)), cfg.context_tokens, 0, cfg.max_code_lines, cfg.allow_browser)
    p = parse_reply(reply, cfg.max_code_lines)
    task = store.task_at(sid)

    if task is None and p.kind == "code":
        p.kind, p.error = "error", ("there is no goal yet, so nothing was run. Reply with one <ask>...</ask>: greet the user, invite them "
                                    "to set a goal and give the list from <user_commands>.")
    if p.kind == "talk" and not p.options and not re.search(r"[?？]", reply) and task is not None and task["status"] != "closed" \
            and not _user_asked(store, sid):
        # "<ask>Got it, starting now.</ask>": both sides would wait for each other. Only a question of the user's own gets a plain answer
        p.kind, p.error = "error", ("your <ask> has no question, and <ask> stops the work until the user answers. The goal is set: "
                                    "reply now with a status sentence, without <ask> tags, and one ```python block, the next step. Nothing was run.")
    if p.kind == "error":
        msg = f"REJECTED: {p.error}"
        store.add_turn(sid, "notice", msg, "harness")
        n = rejections_in_a_row(store, sid)
        if n >= cfg.max_rejections:
            stop = f"{n} refused replies in a row; waiting for the user."
            store.add_turn(sid, "notice", stop, "harness")
            return Outcome("limit", f"[HARNESS NOTICE] {msg}\n{stop}")
        return Outcome("rejected", f"[HARNESS NOTICE] {msg}")
    if p.kind == "done":
        # 0.1.8: the model cannot declare a task done; the harness does, from the checks in its DB
        msg = ("<DONE> does nothing here: the harness closes a task when every node of its graph passes "
               "its check and the report is written. Declare nodes with hxplan.node(...) and keep working.\n"
               + tasks.graph_view(store, sid, task, with_closed=False))
        store.add_turn(sid, "notice", msg, "harness")
        return Outcome("rejected", f"[HARNESS NOTICE] {msg}")
    if task is not None and task["status"] == "closed" and p.kind == "code":
        msg = f"task-{task['num']:04d} is closed; nothing was run. Wait for the user's next goal."
        store.add_turn(sid, "notice", msg, "harness")
        return Outcome("done", f"[HARNESS NOTICE] {msg}")
    if p.kind == "talk":
        return Outcome("talk")

    if steps_since_goal(store, sid) >= cfg.max_steps:
        msg = f"step limit {cfg.max_steps} reached for this goal; waiting for the user."
        store.add_turn(sid, "notice", msg, "harness")
        return Outcome("limit", f"[HARNESS NOTICE] {msg}")

    step_id = store.add_step(sid, turn_id, p.code, p.status_line)
    before = _preview_state(cfg.workspace(sid))
    files = economy.file_lines(cfg.workspace(sid))
    report_before = tasks.before_step(cfg, store, sid)
    res = run_step(p.code, cfg.workspace(sid), cfg.home, cfg.step_python(sid), step_id,
                   timeout_s=cfg.step_timeout_s, allow_pip=cfg.allow_pip, deny_ctypes=cfg.deny_ctypes,
                   allow_browser=cfg.allow_browser, browser=cfg.browser)
    obs = res.observation(cfg.max_output_chars)
    store.set_economy(step_id, *economy.measure(files, economy.file_lines(cfg.workspace(sid)), p.code, obs))
    graph_text, closed = tasks.after_step(cfg, store, sid, step_id, report_before, clean=res.exit_code == 0 and not res.timed_out)
    obs += graph_text
    image = capture_preview(cfg, sid, before) if cfg.send_images else None
    if image and cfg.vision():
        obs += "\n[harness: обновлённый ./preview приложен к этому сообщению как картинка — посмотри на результат]"
    obs_id = store.add_turn(sid, "observation", obs, "harness")
    if image:
        store.set_turn_image(obs_id, image)
    store.finish_step(step_id, res.exit_code, obs_id, res.duration_ms)
    return Outcome("done" if closed else "limit" if at_limit(cfg, store, sid) else "ran", obs, step_id, res.exit_code)


def _message_refs(store: Store, sid: str, text: str) -> None:
    """If the user points at a message by id (#3 or <session> · 3), put a short resolved note after the message."""
    sess = store.session(sid)
    if sess is None or sess["contract"] != "rlm" or not text:
        return
    from . import cycles
    notice = cycles.reference_notice(store, sid, text)
    if notice:
        store.add_turn(sid, "notice", notice, "harness")


def human_message(store: Store, sid: str, text: str) -> None:
    """/goal X starts a new numbered task, /goal edit X changes the goal of the current one. With no goal, or after a
    closed task, any other message starts the next task; otherwise it is a note to the model within the current task."""
    task = store.task_at(sid)
    last = store.turns(sid)[-1] if store.turns(sid) else None
    if text.strip().isdigit() and last is not None and last["role"] == "assistant":
        opts = parse_reply(last["content"]).options      # the human picked a numbered <opt>
        if 1 <= int(text) <= len(opts):
            text = opts[int(text) - 1]
    cmd = text.strip()
    if cmd.split(maxsplit=2)[:2] == ["/goal", "edit"]:
        new = cmd[cmd.index("edit") + 4:].strip()
        if not new:
            return
        if task is None or task["status"] == "closed":    # nothing to change (a closed task is never reopened): a new goal
            store.set_goal(sid, new)
        else:
            store.edit_goal(sid, task["id"], new)
    elif cmd.split(maxsplit=1)[:1] == ["/goal"]:
        if cmd[5:].strip():
            store.set_goal(sid, cmd[5:].strip())
    elif cmd != "/help" and (task is None or task["status"] == "closed"):
        store.set_goal(sid, text)
    else:
        store.add_turn(sid, "user", text, "human")
        store.set_status(sid, "active")
    if cmd != "/help":
        _message_refs(store, sid, text)
