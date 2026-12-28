"""CLI.  python -m hx <command>

  new    <session> [--goal TEXT | --goal-file F]   create a session; without a goal the model asks you for one
  run    <session> [--provider tinker|groq]        API mode loop
  serve                                             bridge mode: local runner for Tampermonkey
  say    <session> TEXT                             add a human message (/goal TEXT: new goal, /goal edit TEXT: change it)
  resume <session>                                  print a paste-able resume pack for a fresh chat
  show   <session>                                  dump the session log as JSON
  export <out.jsonl> [--all] [--include-failed]     SFT samples for Tinker
  token                                             print the bridge token
  ping   [--provider P]                             one tiny live request to check key, URL and model
  spent                                             USD spent per model (from the usage log)
  tasks  <session>                                  numbered tasks, their graphs and reports
  log    <session> [--out FILE]                     readable log: conversation verbatim, steps as goal -> ok/fail
  report <session> [--num N]                        print the done-report of a task (default: newest)
  batch  <goals.jsonl> --prefix P [--provider P]    one API session per goal, each closed task verified
  economy [<session>...] [--prefix P]            how much each session re-sent and re-read instead of editing in place
  context <session> [--json]                        teacher mode: the exact context the harness builds now
  step   <session> --reply-file F                   teacher mode: feed a reply, run its step, print the outcome
  check  <session> --goals goals.jsonl --id ID      run the goal's verifier, mark verified / check_failed
  lib    list | add <session> <file.py> | rm <name> the shared read-only helper library (human-curated)
  rollback <session> <cycle> [--dry-run]            go back to the end of a cycle (0: before cycle 1), files and DB together
  rollback <session> --undo [--id ID] [--dry-run]   put back what a rollback cut
  fork   <session> [<cycle>] [--dry-run] [--yes]     a new session with the history up to the end of a cycle (no cycle: the whole chat)
  feedback                                           list the feedback kept when a message named an id of another chat
"""
from __future__ import annotations

import argparse
import dataclasses
import getpass
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import json

from . import api_loop, batch, context, engine, export_sft, server
from .prompt import HELP
from .config import Provider, clean_key, load_config
from .store import Store


def _message_target(session: str, value) -> tuple[str, int]:
    """(session, message number) from '<session> · <N>', '<session> #<N>', '#<N>' or '<N>'.
    A non-empty session in the id must be the session the command is about."""
    from . import cycles
    parsed = cycles.parse_message_id(value)
    if parsed is None:
        raise ValueError(f"a message id like '<session> · <N>' or a number is needed, not {value!r}")
    sid, num = parsed
    if sid and sid != session:
        raise ValueError(f"this id belongs to another chat ({sid}), not {session}")
    return session, num


def lib_cmd(cfg, op: str, args: list[str]) -> int:
    import ast
    import re
    import shutil
    from .sandbox import STDLIB_DIR, library_dirs
    lib = library_dirs(cfg.home)[1]
    if op == "list":
        print(context.library_summary(cfg.home) or "(empty)")
        return 0
    if op == "add":
        if len(args) != 2:
            print("usage: hx lib add <session> <file.py>")
            return 2
        src = (cfg.workspace(args[0]) / args[1]).resolve()
        if not src.is_file() or src.suffix != ".py" or cfg.workspace(args[0]) not in src.parents:
            print(f"not a .py file inside the workspace: {src}")
            return 2
        name = src.stem
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", name) or (STDLIB_DIR / src.name).exists() or name in sys.stdlib_module_names:
            print(f"refusing module name {name!r} (must be a fresh lowercase name, not shadowing stdlib/hxtools)")
            return 2
        ast.parse(src.read_text(encoding="utf-8-sig"))
        shutil.copyfile(src, lib / src.name)
        print(f"added {name} to {lib}  (review it: every future session can import it)")
        return 0
    if op == "rm":
        for n in args:
            (lib / f"{n}.py").unlink(missing_ok=True)
            print(f"removed {n}")
        return 0
    return 2


def type_key(prov, bad=()) -> str:
    """Asks for a key in the terminal; what is typed is not shown"""
    print(f"[hx] {prov.model}: " + ("the server does not accept the key: it is wrong, expired or revoked, or the server is out of order" if bad else "there is no key"))
    try:
        key = getpass.getpass("New key (not shown; Enter: " + ("the same key again, exit: stop) > " if bad else "stop) > ")).strip()
        return "" if key.lower() in ("exit", "quit") else key or (bad[-1] if bad else "")
    except EOFError:
        return ""


def key_cmd(cfg, name: str | None, unchecked: bool = False) -> int:
    known = {n: Provider(**p) for n, p in cfg.providers.items()}
    if name is None:
        for n, p in known.items():
            there = "in " + p.key_env if p.key_env and os.environ.get(p.key_env) else "in a file" if p.key_file and (cfg.keys_dir / p.key_file).exists() else "-"
            print(f"{n:16}{there:24}{p.model}")
        return 0
    if name not in known:
        print(f"no provider {name!r}: {', '.join(known)}")
        return 2
    prov = known[name]
    try:
        there = sys.stdin.isatty()
        key = clean_key(getpass.getpass(f"Key for {name} (not shown) > ") if there else sys.stdin.readline())
        if not unchecked:
            try:                                               # one tiny request: the old key goes only for one that works
                api_loop.chat(dataclasses.replace(prov, max_completion_tokens=64), key, [{"role": "user", "content": "Say: ok"}], max_retries=1)
            except api_loop.ProviderError as e:
                print(f"the check failed: {e}")
                if not there or input("Save it all the same? The old one will be gone [y/N] > ").strip().lower() not in ("y", "yes"):
                    print("not saved, what was there stays")
                    return 1
                unchecked = True
        cfg.put_key(prov, key)
    except (EOFError, ValueError, OSError) as e:
        print(f"not saved: {e}")
        return 1
    print(f"saved in {cfg.keys_dir / prov.key_file}{', not checked' if unchecked else ', it works'}" + (f"; {prov.key_env} is set and goes first" if prov.key_env and os.environ.get(prov.key_env) else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="hx", description="Python-only agent harness")
    ap.add_argument("--home", type=Path, default=None, help="harness home (default $HX_HOME or ~/.hx_harness)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new"); p.add_argument("session"); p.add_argument("--goal"); p.add_argument("--goal-file", type=Path)
    p.add_argument("--contract", choices=["blocks", "forecast", "v3", "rlm"], default="", help="rlm: the native harness of INTELLECT-4, a persistent Python with a shell in a jail (Linux, only `hx run`); the others: the block contract instead of one python step per reply; forecast: the same with a forecast of the way instead of TRACE; v3: READ, FIND, CHECK, ROLLBACK and ПЛАН")
    p = sub.add_parser("run"); p.add_argument("session"); p.add_argument("--provider")
    p.add_argument("--unattended", action="store_true", help="nobody is at the keyboard: stop where a human would be asked")
    p.add_argument("--browser", action="store_true", help="as in serve"); p.add_argument("--budget", type=float, help="dollars, for all runs of this model together")
    p.add_argument("--trace", action="store_true", help="keep every request, raw answer, response header and changed file in HOME/trace/<session>")
    p.add_argument("--out-chars", type=int, help="as in serve")
    p.add_argument("--note", help="a line added to the end of the block contract, to compare two wordings")
    p.add_argument("--digest", dest="digest", action="store_true", default=None, help="use the programmatic digest of older history (rlm_digest)")
    p.add_argument("--no-digest", dest="digest", action="store_false", help="do not use the digest")
    p.add_argument("--decider", help="the decider for a new subject at a new message (a name from config.json deciders, e.g. subq; empty = off)")
    p.add_argument("--no-decider", action="store_true", help="do not use a decider")
    p.add_argument("--guard", help="the guard before a dangerous cell: off, low, normal, high, paranoiac (default off; uses the subq decider)")
    p = sub.add_parser("serve"); p.add_argument("--contract", choices=["blocks", "forecast", "v3"], default="", help="contract of the sessions created here")
    p.add_argument("--browser", action="store_true", help="let steps and checks open pages in a browser (as allow_browser in the config)")
    p.add_argument("--out-chars", type=int, help="block contract: how much output of one RUN the model gets (4000)")
    p.add_argument("--max-steps", type=int, help="steps per goal before the user is asked (max_steps of the config, 70)")
    p.add_argument("--context", type=int, help="the model's window in tokens (65536): Resume brings back as much of the session as fits into two thirds of it")
    p = sub.add_parser("web", help="the agent (contract rlm) behind a chat page in the browser"); p.add_argument("--port", type=int); p.add_argument("--provider", help="the model offered first")
    p.add_argument("--page", type=Path, help="index.html of hx-playground (~/hx-playground/dist/index.html)"); p.add_argument("--max-steps", type=int, help="as in serve")
    p.add_argument("--digest", dest="digest", action="store_true", default=None, help="use the programmatic digest of older history (rlm_digest)")
    p.add_argument("--no-digest", dest="digest", action="store_false", help="do not use the digest")
    p.add_argument("--decider", help="the decider for a new subject at a new message (a name from config.json deciders, e.g. subq; empty = off)")
    p.add_argument("--no-decider", action="store_true", help="do not use a decider")
    p.add_argument("--guard", help="the guard before a dangerous cell: off, low, normal, high, paranoiac (default off; uses the subq decider)")
    p = sub.add_parser("say"); p.add_argument("session"); p.add_argument("text")
    p = sub.add_parser("resume"); p.add_argument("session")
    p = sub.add_parser("show"); p.add_argument("session")
    p = sub.add_parser("export"); p.add_argument("out", type=Path)
    p.add_argument("--all", action="store_true", help="include sessions whose task did not close")
    p.add_argument("--include-failed", action="store_true")
    p.add_argument("--verified", action="store_true", help="only sessions whose goal check passed")
    p.add_argument("--prefix", help="only sessions of this batch prefix")
    p.add_argument("--vision", choices=["auto", "on", "off"], default="auto",
                   help="include images and the vision prompt (auto: as the configured provider)")
    p = sub.add_parser("up", help="hx web that updates itself and the page from git when no chat is at work; takes the options of web"); p.add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("token")
    p = sub.add_parser("key", help="the keys of the models: which are there; with a provider: type one in"); p.add_argument("provider", nargs="?")
    p.add_argument("--unchecked", action="store_true", help="save it without the tiny request that checks it")
    p = sub.add_parser("pip", help="pip of the environment the contract rlm works in, one for all sessions: hx pip install matplotlib"); p.add_argument("args", nargs=argparse.REMAINDER)
    p = sub.add_parser("snap", help="copy the DB into one file while the runner works"); p.add_argument("session", nargs="?", help="only this session")
    p.add_argument("--out", type=Path, help="folder or file; default: here")
    p.add_argument("--zip", action="store_true", help="everything about one session: DB, log, the files the model made")
    p = sub.add_parser("lib"); p.add_argument("op", choices=["list", "add", "rm"]); p.add_argument("args", nargs="*")
    p = sub.add_parser("rollback", help="go back before a message (id or #N) or to the end of a cycle N (0 = before cycle 1)")
    p.add_argument("session"); p.add_argument("cycle", nargs="?")
    p.add_argument("--dry-run", action="store_true", help="say what will happen, change nothing")
    p.add_argument("--undo", action="store_true", help="put back what the newest rollback cut")
    p.add_argument("--id", help="the archive of a rollback, to undo that one")
    p = sub.add_parser("fork", help="a new session with the history before a message (id or number; no argument: the whole chat)")
    p.add_argument("session", help="<session>, or the message id '<session> · <N>'")
    p.add_argument("cycle", nargs="?", help="a message id, #N or N (the fork is before this message); omit for the whole chat")
    p.add_argument("--dry-run", action="store_true", help="say what will happen, change nothing")
    p.add_argument("--yes", action="store_true", help="fork even when some files cannot be brought along")
    p = sub.add_parser("ping"); p.add_argument("--provider")
    sub.add_parser("spent")
    sub.add_parser("feedback", help="list the feedback kept from ids of other chats")
    p = sub.add_parser("tasks"); p.add_argument("session")
    p = sub.add_parser("log"); p.add_argument("session"); p.add_argument("--out", type=Path)
    p = sub.add_parser("report"); p.add_argument("session"); p.add_argument("--num", type=int)
    p = sub.add_parser("economy"); p.add_argument("session", nargs="*"); p.add_argument("--prefix")
    p = sub.add_parser("batch"); p.add_argument("goals", type=Path); p.add_argument("--prefix", required=True)
    p.add_argument("--provider")
    p = sub.add_parser("context"); p.add_argument("session"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("step"); p.add_argument("session"); p.add_argument("--reply-file", type=Path, required=True)
    p.add_argument("--source", default="teacher")
    p = sub.add_parser("check"); p.add_argument("session"); p.add_argument("--goals", type=Path, required=True)
    p.add_argument("--id", required=True)
    argv, rest = list(sys.argv[1:] if argv is None else argv), []
    if "up" in argv[:3] and argv[0] in ("up", "--home"):        # argparse would take the options of web for its own
        i = argv.index("up")
        if not {"-h", "--help"} & set(argv):
            argv, rest = argv[:i + 1], argv[i + 1:]
    a = ap.parse_args(argv)

    try:
        cfg = load_config(a.home)
    except ValueError as e:
        print(f"[hx] {e}")
        return 2
    if getattr(a, "digest", None) is not None:
        cfg.rlm_digest = bool(a.digest)
    if getattr(a, "no_decider", False):
        cfg.decider = ""
    elif getattr(a, "decider", None) is not None:
        name = a.decider.strip()
        if name.lower() in ("", "off", "none", "no"):
            cfg.decider = ""
        elif name not in (cfg.deciders or {}):
            print(f"[hx] unknown decider {name!r}: choose one of {', '.join(sorted(cfg.deciders or {}))} or off")
            return 2
        else:
            cfg.decider = name
    if getattr(a, "guard", None) is not None:
        from . import guard as guard_mod
        try:
            cfg.guard = guard_mod.normalize_level(a.guard)
        except ValueError as e:
            print(f"[hx] {e}")
            return 2
    if a.cmd == "snap":                                        # before the DB is opened the usual way: that would update its schema
        from .snap import snap
        try:
            snap(cfg, a.session, a.out, a.zip)
            return 0
        except (RuntimeError, OSError, sqlite3.Error) as e:
            print(f"[hx] {e}")
            return 1
    from .v3 import TRY
    if set(cfg.v3_try) - set(TRY):
        print(f"[hx] config.json: v3_try знает только {', '.join(TRY)}")
        return 2
    store = Store(cfg.db_path)
    store.v3_try = tuple(cfg.v3_try)
    from . import rollback as rollback_mod
    for folder in rollback_mod.recover(cfg, store):
        print(f"[hx] completed an interrupted rollback: {folder}")
    from . import fork as fork_mod
    for done in fork_mod.recover(cfg, store):
        print(f"[hx] fork cleanup: {done}")
    try:
        if a.cmd == "feedback":
            from . import feedback
            rows = feedback.lines(cfg)
            if not rows:
                print("no feedback")
            else:
                print("\n".join(rows))
        elif a.cmd == "fork":
            from . import cycles as cycles_mod
            try:
                sid, num = a.session, None
                if a.cycle in (None, ""):
                    parsed = cycles_mod.parse_message_id(a.session)
                    if parsed and parsed[0]:               # hx fork "web-... · 3"
                        sid, num = parsed
                elif a.cycle in ("last", "all"):
                    pass
                else:
                    sid, num = _message_target(sid, a.cycle)
                try:
                    cyc = None if num is None else cycles_mod.before_message(store, sid, num)
                except ValueError as e:
                    print(f"[hx] fork: {e}")
                    return 1
                p = fork_mod.plan(cfg, store, sid, cyc)
                label = sid if num is None else cycles_mod.message_id(sid, num)
                print(f"Fork of {label} -> {p['name']} at " + ("the whole chat" if p["whole"] else f"the border before message {num}"))
                print(f"  workspace: {p['workspace']}")
                print(f"  inherited cycles: {p['inherited']}")
                if p["not_brought"]:
                    print("  not brought: " + "; ".join(f"{r} ({why})" for r, why in p["not_brought"]))
                if a.dry_run:
                    print("dry run: nothing changed")
                    return 0
                if p["not_brought"] and not a.yes:
                    print("[hx] some files cannot be brought along; run again with --yes to fork without them")
                    return 1
                made = fork_mod.create(cfg, store, sid, cyc, allow_warnings=a.yes, planned=p)
                print(f"session {made['session']}: workspace {made['workspace']}")
            except ValueError as e:
                print(f"[hx] fork: {e}")
                return 2
            except fork_mod.ForkError as e:
                print(f"[hx] {e}")
                return 1
        elif a.cmd == "rollback":
            try:
                if a.undo:
                    if a.cycle is not None:
                        print("usage: hx rollback <session> --undo [--id ID] [--dry-run]")
                        return 2
                    if not a.dry_run and (pid := rollback_mod.live_owner(cfg, a.session)):
                        print(f"[hx] session {a.session} is in work in process {pid}: stop it first; nothing changed")
                        return 1
                    rollback_mod.undo(cfg, store, a.session, a.id, a.dry_run)
                else:
                    from . import cycles as cycles_mod
                    sid, cyc = a.session, None
                    try:
                        if a.cycle is None:
                            parsed = cycles_mod.parse_message_id(a.session)
                            if parsed and parsed[0]:
                                sid, num = parsed
                                cyc = cycles_mod.before_message(store, sid, num)
                        elif a.cycle.strip().lstrip("-").isdigit():
                            cyc = int(a.cycle)                 # the old form: after cycle N (0 = before cycle 1)
                        else:
                            sid, num = _message_target(sid, a.cycle)
                            cyc = cycles_mod.before_message(store, sid, num)
                    except ValueError as e:
                        print(f"[hx] rollback: {e}")
                        return 2
                    if cyc is None:
                        print("usage: hx rollback <session> <cycle|message id> [--dry-run]  (cycle 0 = before cycle 1)")
                        return 2
                    if not a.dry_run and (pid := rollback_mod.live_owner(cfg, sid)):
                        print(f"[hx] session {sid} is in work in process {pid}: stop it first; nothing changed")
                        return 1
                    rollback_mod.rollback(cfg, store, sid, cyc, a.dry_run)
            except rollback_mod.RollbackError as e:
                print(f"[hx] {e}")
                return 1
        elif a.cmd == "new":
            goal = a.goal_file.read_text(encoding="utf-8-sig") if a.goal_file else a.goal
            engine.open_session(cfg, store, a.session, goal, a.contract)
            print(f"session {a.session}: workspace {cfg.workspace(a.session)}")
        elif a.cmd == "run":
            if store.session(a.session) is None:
                print(f"no session {a.session!r}: create it first with `python -m hx new {a.session} --goal ...`")
                return 2
            cfg.allow_browser = cfg.allow_browser or a.browser
            cfg.contract_note = a.note if a.note is not None else cfg.contract_note
            cfg.trace = cfg.trace or a.trace
            cfg.blocks_out_chars = max(1000, a.out_chars or cfg.blocks_out_chars)
            if a.budget is not None:
                cfg.providers.setdefault(a.provider or cfg.provider, {})["budget_usd"] = a.budget

            def nobody(prompt: str) -> str:
                print(f"[hx] stopped, a human is needed: {prompt}")
                return "exit"
            try:
                api_loop.run(cfg, store, a.session, provider=a.provider, **({"ask_human": nobody} if a.unattended else {"ask_key": type_key} if sys.stdin.isatty() else {}))
            except (api_loop.ProviderError, api_loop.SessionStopped, RuntimeError, KeyError) as e:
                print(f"[hx] stopped: {e}")
                return 1
        elif a.cmd == "serve":
            cfg.allow_browser = cfg.allow_browser or a.browser
            cfg.blocks_out_chars = max(1000, a.out_chars or cfg.blocks_out_chars)
            cfg.max_steps = a.max_steps or cfg.max_steps
            cfg.context_tokens = max(8192, a.context or cfg.context_tokens)
            server.serve(cfg, store, a.contract)
        elif a.cmd == "pip":
            from .sandbox import ensure_venv
            return subprocess.run([str(ensure_venv(cfg.home, "env")), "-I", "-m", "pip", *a.args]).returncode
        elif a.cmd == "web":
            from . import web
            cfg.max_steps = a.max_steps or cfg.max_steps
            return web.serve(cfg, (a.page or Path(cfg.web_page)).expanduser(), a.port, a.provider)
        elif a.cmd == "up":
            from . import up
            return up.main(cfg, rest)
        elif a.cmd == "say":
            if a.text.strip() == "/help":
                print(HELP)
            else:
                engine.human_message(store, a.session, a.text)
        elif a.cmd in ("resume", "step", "context") and store.session(a.session) is not None and store.session(a.session)["contract"] == "rlm":
            print(f"[hx] {a.cmd}: a session of the rlm contract lives only in `hx run`: its model calls a native tool")
            return 2
        elif a.cmd == "resume":
            print(context.resume_pack(store, a.session, cfg.workspace(a.session),
                                      cfg.context_tokens - cfg.reserve_output_tokens, max_code_lines=cfg.max_code_lines, browser=cfg.allow_browser, out_chars=cfg.blocks_out_chars))
        elif a.cmd == "show":
            print(store.to_json(a.session))
        elif a.cmd == "export":
            n = export_sft.export(cfg, store, a.out, only_done=not a.all, include_failed=a.include_failed,
                                  verified_only=a.verified,
                                  vision=None if a.vision == "auto" else a.vision == "on", prefix=a.prefix)
            print(f"{n} samples -> {a.out}")
        elif a.cmd == "lib":
            return lib_cmd(cfg, a.op, a.args)
        elif a.cmd == "token":
            print(cfg.bridge_token())
        elif a.cmd == "key":
            return key_cmd(cfg, a.provider, a.unchecked)
        elif a.cmd == "batch":
            rep = batch.run_batch(cfg, store, a.goals, a.prefix, provider=a.provider)
            for r in rep:
                print(json.dumps(r, ensure_ascii=False))
        elif a.cmd in ("context", "step", "check"):
            if store.session(a.session) is None:
                print(f"no session {a.session!r}: create it first with `python -m hx new`")
                return 2
            budget = cfg.context_tokens - cfg.reserve_output_tokens
            if a.cmd == "context":
                b = context.build(store, a.session, cfg.workspace(a.session), budget, vision=cfg.vision(),
                                  max_code_lines=cfg.max_code_lines, browser=cfg.allow_browser)
                if a.json:
                    print(json.dumps(b.messages, ensure_ascii=False, indent=1))
                else:
                    for m in b.messages:
                        c = m["content"]
                        if isinstance(c, list):
                            img = next((t["image"] for t in reversed(store.turns(a.session))
                                        if t["role"] == "observation" and t["image"]), "")
                            c = "".join(x["text"] if x.get("type") == "text"
                                        else f"\n[IMAGE attached: {cfg.home / 'images' / img}]" for x in c)
                        print(f"===== {m['role'].upper()} =====\n{c}\n")
                    print(f"===== [{b.used_tokens}/{budget} tok] write your reply as the model =====")
            elif a.cmd == "step":
                b = context.build(store, a.session, cfg.workspace(a.session), budget, vision=cfg.vision(),
                                  max_code_lines=cfg.max_code_lines, browser=cfg.allow_browser)
                reply = a.reply_file.read_text(encoding="utf-8-sig")
                out = engine.handle_reply(cfg, store, a.session, reply, a.source, b)
                print(f"[{out.kind}]")
                if out.observation:
                    print(out.observation)
            else:
                g = next((x for x in batch.load_goals(a.goals) if x["id"] == a.id), None)
                if g is None or not g.get("check"):
                    print(f"no goal {a.id!r} with a check in {a.goals}")
                    return 2
                if store.session(a.session)["status"] != "done":
                    print(f"session is {store.session(a.session)['status']!r}, not done: nothing to verify")
                    return 1
                ok, detail = batch.verify(cfg, a.session, g["check"])
                store.set_status(a.session, "verified" if ok else "check_failed")
                print("verified" if ok else "check_failed\n" + detail)
        elif a.cmd == "log":
            from . import transcript
            text = transcript.render(store, a.session)
            if a.out:
                a.out.write_text(text, encoding="utf-8")
            else:
                print(text, end="")
        elif a.cmd == "economy":
            from . import economy
            print(economy.table(cfg, store, a.session, a.prefix))
        elif a.cmd == "tasks":
            from . import tasks as T
            for t in store.tasks(a.session):
                print(T.graph_view(store, a.session, t, with_closed=False))
                r = store.report(t["id"])
                print(f"  report: {r['path'] if r else '-'}\n")
        elif a.cmd == "report":
            ts = [t for t in store.tasks(a.session) if store.report(t["id"])]
            if a.num is not None:
                ts = [t for t in ts if t["num"] == a.num]
            if not ts:
                print("no report", file=sys.stderr)
                return 1
            print(store.report(ts[-1]["id"])["content"])
        elif a.cmd == "spent":
            for model, n, pt, ct, usd, hit in store.conn.execute(
                    "SELECT model, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens), SUM(usd), SUM(cached_tokens) FROM usage GROUP BY model"):
                print(f"{model}: {n} requests, {pt} prompt ({hit} from cache) + {ct} completion tokens, ${usd:.4f}")
        elif a.cmd == "ping":
            prov = cfg.provider_cfg(a.provider)
            text, fin = api_loop.chat(prov, cfg.api_key(prov),
                                      [{"role": "user", "content": "Ответь одним словом: работает?"}], max_retries=1)
            print(f"{prov.model} @ {prov.base_url}\n-> {text!r} (finish={fin})")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
