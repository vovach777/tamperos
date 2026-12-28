"""ТамперОС ⇄ hx: харнесс hx работает в браузере, внутри Pyodide, без сервера.

Пакет hx/ лежит рядом без изменений (копия vovach777/hx, коммит в hx/VENDORED). Здесь только то, без чего
в браузере нельзя:
  * hx.sandbox.run_step — вместо отдельного процесса Python код шага выполняется в этом же интерпретаторе,
    в постоянном неймспейсе сессии (как ячейки IPython): переменные живут между шагами. check.py и
    check_task.py идут в свежем неймспейсе, чтобы проверка не видела состояния шагов.
    Таймаут: хост (worker.js) получает срок через js.tos_slot_begin и по нему останавливает шаг
    (прерывание или перезапуск воркера, как у ТВП).
  * ensure_venv — не нужен: у всех сессий один Pyodide. pip внутри шага не работает.
  * HX_HOME = /home/hx (IndexedDB машины): БД, воркспейсы, логи переживают перезагрузку страницы.
API для worker.js: new_session, resume, step, user, go_on, sessions.
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from hx import config as _config, context, engine, sandbox  # noqa: E402
from hx.store import Store  # noqa: E402

HOME = Path(os.environ.get("TOS_HX_HOME", "/home/hx"))
_NS: dict[str, dict] = {}          # неймспейсы сессий: «ядро» живёт между шагами
_TIMER = None                      # (start(timeout_s, name), stop() -> bool срок вышел) от хоста


def set_timer(start, stop):
    global _TIMER
    _TIMER = None if start is None else (start, stop)


def _fresh(script_name: str) -> bool:
    return "check" in (script_name or "")


def run_step(code: str, ws: Path, home: Path, python: str, step_no: int, *, timeout_s: int = 180, script_name: str | None = None,
             read_only: bool = False, protected: tuple = (), **_ignored) -> sandbox.StepResult:
    """Замена hx.sandbox.run_step: тот же ответ (StepResult), но в этом процессе."""
    ws = Path(ws).resolve()
    (ws / ".hx").mkdir(parents=True, exist_ok=True)
    name = script_name or f"step_{step_no:04d}.py"
    (ws / ".hx" / name).write_text(code, encoding="utf-8")       # как в hx: текст шага лежит в .hx
    ns = {"__name__": "__main__"} if _fresh(name) else _NS.setdefault(str(ws), {"__name__": "__main__"})
    libs = [str(p) for p in sandbox.library_dirs(Path(home))]
    out, err = io.StringIO(), io.StringIO()
    old_cwd, old_path = os.getcwd(), list(sys.path)
    code_exit, timed_out, t0 = 0, False, time.monotonic()
    if _TIMER:
        _TIMER[0](timeout_s, name)
    try:
        os.chdir(ws)
        for p in [str(ws)] + libs:
            if p not in sys.path:
                sys.path.insert(0, p)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                exec(compile(code, name, "exec"), ns)
            except SystemExit as e:
                c = e.code
                if c is None:
                    code_exit = 0
                elif isinstance(c, int):
                    code_exit = c
                else:
                    print(c, file=sys.stderr)
                    code_exit = 1
            except KeyboardInterrupt:
                timed_out, code_exit = True, 1
            except BaseException:
                traceback.print_exc()
                code_exit = 1
    finally:
        expired = _TIMER[1]() if _TIMER else False
        os.chdir(old_cwd)
        sys.path[:] = old_path
    if expired and not timed_out:
        timed_out, code_exit = True, code_exit or 1
    return sandbox.StepResult(code_exit, out.getvalue(), err.getvalue(), int((time.monotonic() - t0) * 1000), timed_out)


def _no_venv(ws, name=".venv"):
    return Path(sys.executable)


# подмена во всех модулях, которые взяли run_step / ensure_venv себе по имени
sandbox.run_step = run_step
sandbox.ensure_venv = _no_venv
for _m in list(sys.modules.values()):
    if getattr(_m, "__name__", "").startswith("hx.") and hasattr(_m, "run_step"):
        _m.run_step = run_step
    if getattr(_m, "__name__", "").startswith("hx.") and hasattr(_m, "ensure_venv"):
        _m.ensure_venv = _no_venv

_cfg = None
_store = None


def cfg_store():
    global _cfg, _store
    if _cfg is None:
        HOME.mkdir(parents=True, exist_ok=True)
        _cfg = _config.load_config(HOME)
        _cfg.use_session_venv = False
        _store = Store(_cfg.db_path)
    return _cfg, _store


def _import_contract_modules():
    """v3 и blocks подтягиваются лениво: подменить run_step и в них."""
    from hx import blocks_mode, v3  # noqa: F401
    for _m in list(sys.modules.values()):
        if getattr(_m, "__name__", "").startswith("hx.") and hasattr(_m, "run_step"):
            _m.run_step = run_step


def new_session(sid: str, goal: str = "", contract: str = "v3") -> str:
    """Как кнопка New моста hx: сессия + стартовый текст (контракт, цель), который вставляется в новый чат."""
    cfg, store = cfg_store()
    _import_contract_modules()
    engine.open_session(cfg, store, sid, goal or None, contract)
    return resume(sid)


def resume(sid: str) -> str:
    cfg, store = cfg_store()
    if engine.at_limit(cfg, store, sid) or engine.stopped(store, sid):
        engine.go_on(store, sid)
    return context.resume_pack(store, sid, cfg.workspace(sid), cfg.context_tokens - cfg.reserve_output_tokens,
                               max_code_lines=cfg.max_code_lines, browser=cfg.allow_browser, out_chars=cfg.blocks_out_chars)


def step(sid: str, reply: str, again: bool = False) -> dict:
    """Как POST /step моста hx: ответ модели → выполнение → наблюдение для вставки в чат."""
    cfg, store = cfg_store()
    _import_contract_modules()
    out = engine.handle_reply(cfg, store, sid, reply, "bridge", again=again)
    return out.to_dict()


def user(sid: str, text: str) -> None:
    cfg, store = cfg_store()
    engine.human_message(store, sid, text)


def go_on(sid: str) -> None:
    cfg, store = cfg_store()
    engine.go_on(store, sid)


def sessions() -> list:
    cfg, store = cfg_store()
    return [dict(r) for r in store.conn.execute("SELECT id, goal, contract FROM sessions ORDER BY rowid DESC LIMIT 50")]
