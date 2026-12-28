"""API mode: the harness talks to an OpenAI-compatible /chat/completions endpoint itself.

Works with Tinker's OpenAI-compatible API (key in TINKER_API_KEY, model
thinkingmachines/Inkling-2-Mini:peft:65536:free or a tinker checkpoint of yours) and with Groq.
Stdlib only (urllib), so the harness has no dependencies.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import re
import random
import secrets
import time
import urllib.error
import urllib.request
from typing import Callable

from . import context, engine
from .prompt import HELP
from .config import Config, NoKey, Provider
from .store import Store

Transport = Callable[[str, dict, dict, int], dict]
MAX_TRUNCATIONS = 3
MAX_TOOL_CALLS = 3          # native tool-call attempts in a row before the session is stopped


def http_transport(url: str, headers: dict, body: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = from_stream(r) if body.get("stream") else json.loads(r.read().decode("utf-8"))
        data["_http"] = {"status": r.status, "headers": dict(r.headers)}
        return data


def pieces(content) -> tuple[str, str]:
    """(text, thought) of a `content`: a string, or Mistral's list of pieces"""
    if not isinstance(content, list):
        return content if isinstance(content, str) else "", ""
    content = [p for p in content if isinstance(p, dict)]
    return ("".join(p.get("text") or "" for p in content if p.get("type") == "text"),
            "".join(q.get("text") or "" for p in content if p.get("type") == "thinking" for q in p.get("thinking") or [] if isinstance(q, dict)))


def in_pieces(m: dict) -> dict:
    """A message of ours with the earlier thought as a piece of its content"""
    thought = "\n\n".join(m[k] for k in ("reasoning", "thinking") if m.get(k))
    m = {k: v for k, v in m.items() if k not in ("reasoning", "thinking")}
    if thought:
        m["content"] = [{"type": "thinking", "thinking": [{"type": "text", "text": thought}]}] + ([{"type": "text", "text": m["content"]}] if m.get("content") else [])
    return m


def from_stream(lines) -> dict:
    """A streamed answer put together into the usual one. For servers that think longer than a gateway keeps a silent connection open:
    `"extra": {"stream": true, "stream_options": {"include_usage": true}}` in the provider's config."""
    msg, calls, finish, out = {"role": "assistant", "content": ""}, {}, None, {}
    try:
        for raw in lines:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            d = json.loads(line[5:])
            if d.get("error"):
                raise ConnectionError(f"error in the stream: {str(d['error'])[:300]}")
            out.update({k: d[k] for k in ("id", "model", "usage") if d.get(k)})
            for ch in (d.get("choices") or [])[:1]:
                delta, finish = ch.get("delta") or {}, ch.get("finish_reason") or finish
                if isinstance(delta.get("content"), list):
                    text, thought = pieces(delta["content"])
                    delta = {**delta, "content": text, **({"reasoning": thought} if thought else {})}
                for k in ("content", "reasoning", "reasoning_content"):
                    if isinstance(delta.get(k), str):
                        msg[k] = msg.get(k, "") + delta[k]
                for c in delta.get("tool_calls") or []:
                    f = calls.setdefault(c.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    f["id"] = c.get("id") or f["id"]
                    for k in ("name", "arguments"):
                        f["function"][k] += (c.get("function") or {}).get(k) or ""
    except (http.client.HTTPException, ValueError) as e:
        raise ConnectionError(f"the stream broke: {type(e).__name__}") from None
    if finish is None:                                         # a half of an answer is not an answer: ask again
        raise ConnectionError("the stream ended before the answer did")
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {**out, "choices": [{"index": 0, "message": msg, "finish_reason": finish}]}


class ProviderError(RuntimeError):
    code = 0                                                   # of HTTP, if the server has answered


class KeyRejected(ProviderError):
    """HTTP 401: the key is wrong, expired or revoked, or the server is out of order: it does not tell which"""
    code = 401


DOUBT = (3, 10)            # seconds: a key that has worked may be refused by a server in trouble, so it is tried again after these


class ModelToolCallError(ProviderError):
    """The model emitted a native tool call (Tinker answers 422 "model called a tool when tool_choice='none'").
    It is the model's fault in this one sample, not the provider's: the session gets a notice and a retry."""


class SessionStopped(RuntimeError):
    pass


THINK_RE = re.compile(r"<think>.*?(</think>|\Z)", re.S)


class BudgetExceeded(ProviderError):
    """Spend on a paid model reached its budget_usd: the whole batch stops."""


LENGTH_WORDS = ("context length", "context_length", "too long", "too many tokens", "token limit",
                 "maximum context", "max context", "prompt is too long", "input is too long",
                 "reduce the length", "exceeds the context", "context window", "request size")


def is_length_refusal(err: Exception) -> bool:
    """The provider refused the request because the context is too long for the model."""
    if not isinstance(err, ProviderError):
        return False
    text = str(err).lower()
    return err.code in (400, 413, 422) and any(w in text for w in LENGTH_WORDS) or any(
        w in text for w in ("context length", "maximum context", "too many tokens", "prompt is too long"))


def chat(prov: Provider, key: str, messages: list[dict], transport: Transport = http_transport,
         max_retries: int = 6, sleep=time.sleep, usage_out: dict | None = None, doubt: tuple = (),
         timeout: float = 300) -> tuple[str, str]:
    """Returns (text, finish_reason). Retries 429/5xx/network with backoff, honouring Retry-After.
    usage_out, if given, receives the response's prompt/completion token counts."""
    if not prov.base_url:
        raise ProviderError("provider base_url is empty: set it in HOME/config.json")
    url = prov.base_url.rstrip("/") + "/chat/completions"
    if prov.thought_key == "thinking":
        messages = [in_pieces(m) for m in messages]
    body = {"model": prov.model, "messages": messages, "temperature": prov.temperature,
            **({"max_tokens": prov.max_completion_tokens} if prov.max_completion_tokens > 0 else {}), **(prov.extra or {})}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "User-Agent": prov.user_agent or "hx-harness"}
    max_retries += len(doubt)
    for attempt in range(max_retries + 1):
        try:
            data = transport(url, headers, body, timeout)
            if usage_out is not None:
                u = data.get("usage") or {}
                usage_out["prompt"] = int(u.get("prompt_tokens") or 0)
                usage_out["completion"] = int(u.get("completion_tokens") or 0)
                usage_out["cached"] = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or u.get("cached_tokens") or 0)
            ch = data["choices"][0]
            text, thought = pieces(ch["message"].get("content"))
            if usage_out is not None:
                x = ch["message"].get("reasoning") or ch["message"].get("reasoning_content") or thought
                usage_out["thought"] = x if isinstance(x, str) else ""
                usage_out["calls"] = ch["message"].get("tool_calls") or []
            if body.get("tools") and ch["message"].get("tool_calls") and body["tools"][0]["function"]["name"] != "ipython":
                from . import ops
                text = "\n".join(x for x in (text, ops.from_calls(ch["message"]["tool_calls"])) if x)
            return text, ch.get("finish_reason") or ""
        except urllib.error.HTTPError as e:
            if e.code not in (408, 409, 429, 500, 502, 503, 504, 520, 522, 524) or attempt == max_retries:
                detail = e.read()[:500].decode("utf-8", "replace") if hasattr(e, "read") and e.fp else ""
                if e.code == 422 and "called a tool" in detail:
                    raise ModelToolCallError(f"HTTP 422: {detail}") from None
                if e.code == 401 and doubt:
                    sleep(doubt[0])
                    doubt = doubt[1:]
                    continue
                if e.code == 401:
                    raise KeyRejected("HTTP 401: the server does not accept the key") from None      # without its words: some servers quote the key
                err = ProviderError(f"HTTP {e.code}: {detail}")
                err.code = e.code
                raise err from None
            ra = e.headers.get("Retry-After") if e.headers else None
            wait = float(ra) if ra and ra.replace(".", "", 1).isdigit() else min(60, 2 ** attempt) + random.random()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == max_retries:
                raise ProviderError(f"network: {e}") from None
            wait = min(30, 2 ** attempt) + random.random()
        sleep(wait)
    raise ProviderError("unreachable")


def run(cfg: Config, store: Store, sid: str, *, provider: str | None = None,
        ask_human: Callable[[str], str] = input, say: Callable[[str], None] = print,
        transport: Transport = http_transport, stop=None, ask_key: Callable | None = None,
        restore_transport: Transport | None = None, guard_transport=None,
        ask_guard: Callable | None = None, guard_level: Callable | None = None) -> None:
    """stop: an event that ends the work of the contract rlm with rlm.Stopped
    ask_key(prov, bad) -> a key from the user, "" if there is none; `bad`: those the server has refused, the last one may be given again. Without it the work ends with an error"""
    prov = cfg.provider_cfg(provider)
    if prov.max_code_lines > 0:
        cfg = dataclasses.replace(cfg, max_code_lines=prov.max_code_lines)
    if prov.context_tokens > cfg.context_tokens:                   # a large window: the history is cut at the size set for it, or when the window itself is nearly full
        cfg = dataclasses.replace(cfg, context_tokens=prov.context_tokens, blocks_history_tokens=prov.history_tokens or prov.context_tokens)
    elif prov.context_tokens > 0:
        cfg = dataclasses.replace(cfg, context_tokens=prov.context_tokens)
    if "ops" in store.v3_try and store.session(sid)["contract"] == "v3":
        from . import ops
        prov = dataclasses.replace(prov, extra={**(prov.extra or {}), "tools": ops.TOOLS})
    kernel = None
    if store.session(sid)["contract"] == "rlm":
        from . import rlm, versions
        from . import cycles as cycles_mod
        versions.warn(say)
        cfg, prov, kernel = rlm.limits(cfg, prov), rlm.provider(prov, cfg.rlm_say), rlm.Kernel(cfg, sid, stop)
        kernel.ask = lambda ask: cycles_mod.answer(cfg, store, sid, ask)
    if ask_key is None:
        cfg.api_key(prov)                                      # no key, no work
    budget = cfg.context_tokens - max(cfg.reserve_output_tokens, prov.max_completion_tokens)
    vision = cfg.vision(provider)
    # the policy that wrote a reply is kept with it: "api" for Inkling itself, "api:<model>" for any other model
    source = "api" if "Inkling-2-Mini" in prov.model else f"api:{prov.model}"
    trace = None
    if cfg.trace:
        from . import __version__
        from .trace import Trace
        trace = Trace(cfg.home, sid, cfg.workspace(sid), {"hx": __version__, "provider": dataclasses.asdict(prov), "contract_note": cfg.contract_note, "v3_try": list(store.v3_try), "context_budget": budget,
                                                          "blocks_history_tokens": cfg.blocks_history_tokens, "max_steps": cfg.max_steps, "allow_browser": cfg.allow_browser})
        transport = trace.wrap(transport)
        if restore_transport is not None:
            restore_transport = trace.wrap(restore_transport)
    failure = None
    try:
        _loop(cfg, store, sid, prov, ask_key, budget, vision, source, ask_human, say, transport, trace, kernel, stop,
              restore_transport=restore_transport, guard_transport=guard_transport, ask_guard=ask_guard,
              guard_level=guard_level)
    except BaseException as e:
        failure = e
        raise
    finally:
        if kernel is not None:
            kernel.close()
            from . import cycles, rlm
            try:
                cycles.finish(cfg, store, sid, "stopped" if isinstance(failure, rlm.Stopped) else "error" if failure is not None else "done")
            except Exception:
                pass                  # the answer must not be lost because the history of the workspace failed
        n, p, c, out, usd = store.conn.execute("SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(cached_tokens),0), COALESCE(SUM(completion_tokens),0), "
                                               "COALESCE(SUM(usd),0) FROM usage WHERE session_id=?", (sid,)).fetchone()
        t = store.task_at(sid)
        say(f"[hx] {sid}: task {t['status'] if t else 'not set'}, {n} requests, {p} prompt tokens ({c} from cache) + {out} completion, ${usd:.4f}")
        try:
            from . import transcript
            transcript.save(cfg.home, store, sid)
        except (OSError, KeyError):
            pass


def _loop(cfg, store, sid, prov, ask_key, budget, vision, source, ask_human, say, transport, trace=None, kernel=None, stop=None,
          restore_transport=None, guard_transport=None, ask_guard=None, guard_level=None) -> None:
    truncations = 0
    tool_calls = 0
    fit_tries = 0
    fit_ceiling = None
    bad, refused, new, kept = [], None, "", False           # keys: refused by the server, its last refusal, one just typed by the user, was there a try to save it
    is_blocks = store.is_blocks(sid)
    announced = None
    owner = secrets.token_hex(8)
    if kernel is not None:
        from . import rlm, versions, cycles
        kernel.start()                                         # before the first request: without a jail there is nothing to pay for
        cycles.reconcile(cfg, store, sid, owner)                # a cycle left open by a dead run gets its exit snapshot
        task = store.task_at(sid)
        announced = task["id"] if task is not None else None
        if any(t["role"] == "observation" for t in store.turns(sid)):
            lost = store.kernel_state(sid)
            store.add_turn(sid, "notice", rlm.event("recovery", rlm.restarted("was stopped", "", lost)), "harness")
        store.save_kernel_state(sid, [])                       # this kernel starts empty; the notice above named what is gone
    guard = None
    if kernel is not None:
        from . import guard as guard_mod
        guard = guard_mod.Guard(cfg, store, sid, transport=guard_transport,
                                 ask=ask_guard or guard_mod.terminal_ask(ask_human, say), say=say,
                                 level=guard_level)
    while True:
        if store.task_at(sid) is not None and store.task_at(sid)["status"] != "closed" and (engine.at_limit(cfg, store, sid) or engine.stopped(store, sid)):
            # asked before the request: a reply that may not run is not worth paying for
            if kernel is not None:
                cycles.finish(cfg, store, sid, "limit")                # the cycle ends at the limit, before the question
            answer = ask_human(("Лимит шагов" if engine.at_limit(cfg, store, sid) else "Остановка, причина выше") + ". Enter — продолжить, exit — выйти > ").strip()
            if answer.lower() in ("exit", "quit"):
                return
            engine.human_message(store, sid, answer) if answer else engine.go_on(store, sid)
        if kernel is not None:
            from . import rlm
            cycles.start(cfg, store, sid, owner)                # the entry snapshot of this message's cycle
            task = store.task_at(sid)
            here = task["id"] if task is not None else None
            if here != announced:                              # a new task in the same live kernel: the model must not take it for the old one
                announced = here
                alive = kernel.names
                store.add_turn(sid, "notice", rlm.event("kernel", "A new task has begun in this session." + (
                    f" The kernel is still alive and holds what earlier work left: {rlm._names(alive, 60)}." if alive else
                    " The kernel is alive and holds no variables of yours.")), "harness")
            high = min(cfg.blocks_history_tokens, budget * 3 // 4)
            low = min(cfg.rlm_digest_cold_tokens, high) if cfg.rlm_digest_cold_tokens else high
            cold, decide = False, None
            if cfg.rlm_digest:
                from . import decider
                cold = decider.surely_cold(store, sid, prov)
                if cfg.decider:
                    decide = lambda size: decider.consider(cfg, store, sid)
            msgs, used, cut = rlm.messages(store, sid, rlm.shown(cfg, sid), high, prov.thought_key, rlm.rules(cfg, sid), kernel.names, cfg.rlm_task, cfg.rlm_digest, low, cold, decide, model=prov.model, window=cfg.context_tokens, fit_to=fit_ceiling)
            built = context.Built(msgs, used, "", cut)
        elif is_blocks:
            from . import blocks_mode, v3
            msgs, used, cut = (v3 if store.session(sid)["contract"] == "v3" else blocks_mode).messages(store, sid, cfg.workspace(sid), min(cfg.blocks_history_tokens, budget * 3 // 4), cfg.allow_browser, cfg.contract_note, cfg.blocks_out_chars, prov.thoughts)
            built = context.Built(msgs, used, "", cut)
        else:
            built = context.build(store, sid, cfg.workspace(sid), budget, vision=vision, max_code_lines=cfg.max_code_lines,
                                  browser=cfg.allow_browser)
        say(f"[hx] context {built.used_tokens}/{budget} tok, digest {built.evicted_steps} steps")
        human = store.conn.execute("SELECT id FROM turns WHERE session_id=? AND role IN ('goal','goal_edit','user') ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        human_id = human["id"] if human is not None else None
        if prov.budget_usd > 0 and store.spent(prov.model) >= prov.budget_usd:
            raise BudgetExceeded(f"budget ${prov.budget_usd:.2f} for {prov.model} is used up "
                                 f"(spent ${store.spent(prov.model):.4f})")
        usage: dict = {}
        try:
            key = new or cfg.api_key(prov, bad)
        except NoKey as no:
            new = ask_key(prov, bad) if ask_key is not None else ""
            if not new:
                raise refused or no from None
            key, kept = new, False
        try:
            text, finish = chat(prov, key, built.messages, transport, usage_out=usage, doubt=() if new else DOUBT, **({"sleep": stop.wait} if stop is not None else {}))
        except KeyRejected as e:                               # nothing is lost: the same request goes again with another key
            bad = [x for x in bad if x != key] + [key]
            refused, new = e, ""
            continue
        except ModelToolCallError:
            tool_calls += 1
            say(f"[hx] model tried a native tool call ({tool_calls}/{MAX_TOOL_CALLS})")
            if tool_calls >= MAX_TOOL_CALLS:
                store.add_turn(sid, "notice", "session stopped: the model kept emitting native tool calls.", "harness")
                raise SessionStopped("native tool calls") from None
            store.add_turn(sid, "notice", "REJECTED: [HARNESS]\nВстроенные вызовы инструментов здесь выключены. Действуй блоками <<<...>>> в тексте ответа." if is_blocks else
                           "native tool calls are disabled here. Your only action is ONE ```python block in the text of your reply.", "harness")
            continue
        except ProviderError as e:
            if cfg.rlm_digest and kernel is not None and fit_tries < 3 and is_length_refusal(e):
                fit_tries += 1
                target = max(1000, int(built.used_tokens * 0.8))
                fit_ceiling = target if fit_ceiling is None else min(fit_ceiling, target)
                msgs, used, cut = rlm.messages(store, sid, rlm.shown(cfg, sid), high, prov.thought_key,
                                                 rlm.rules(cfg, sid), kernel.names, cfg.rlm_task, cfg.rlm_digest,
                                                 low, cold, decide, model=prov.model,
                                                 window=cfg.context_tokens, fit_to=fit_ceiling)
                built = context.Built(msgs, used, "", cut)
                say(f"[hx] provider refused the request as too long; fitted to {used} tok and retrying")
                continue
            raise
        if new in bad:
            bad.remove(new)                                    # the server had been wrong
        if new and new in cfg.stored_keys(prov):
            new = ""
        if new and not kept:                                   # it works: only now does it take the place of the old one
            kept = True
            try:
                cfg.put_key(prov, new)
                new = ""
            except (OSError, ValueError) as e:
                say(f"Ключ работает, но сохранить его не удалось, он забудется после этой работы: {e}")
        tool_calls = 0
        # some servers inline a reasoning model's thinking as <think>…</think>; it is not part of the policy's reply
        text = THINK_RE.sub("", text).strip()
        # account for every request; if the server gives no usage, charge the harness estimate
        p_tok = usage.get("prompt") or built.used_tokens
        c_tok = usage.get("completion") or max(1, len(text.encode("utf-8")) // 3)
        hit = min(usage.get("cached") or 0, p_tok)
        usd = ((p_tok - hit) * prov.price_prefill + hit * (prov.price_cached if prov.price_cached >= 0 else prov.price_prefill) + c_tok * prov.price_sample) / 1e6
        store.add_usage(sid, prov.model, p_tok, c_tok, usd, hit)
        if finish == "length" and not is_blocks and kernel is None:               # the block contract keeps the whole lines of a cut reply itself
            truncations += 1
            store.add_turn(sid, "assistant", text, source)
            store.add_turn(sid, "notice", f"your reply was cut by the output limit, nothing of it was run or saved. Do not continue it: send only the first finished piece "
                           f"(at most {cfg.max_code_lines} lines) that creates the file, then add pieces one per reply with hxtools.append(path, text).", "harness")
            say(f"[hx] reply truncated ({truncations}/{MAX_TRUNCATIONS}), asked the model to split")
            if truncations < MAX_TRUNCATIONS:
                continue
            # the model is looping (seen live in REQ-003): stop burning requests, hand over to the human
            truncations = 0
            answer = ask_human("Модель раз за разом упирается в лимит ответа. Подсказка / exit > ").strip()
            if answer.lower() in ("exit", "quit"):
                return
            engine.human_message(store, sid, answer or "Сделай один маленький шаг, не больше 40 строк кода.")
            continue
        truncations = 0
        if kernel is not None:
            calls = usage.get("calls") or []
            out = rlm.handle(cfg, store, sid, text, usage.get("thought") or "", calls, source, kernel, finish == "length", guard=guard, model=prov.model)
            text = "\n".join([text] + ["[ipython] " + str(c["function"].get("arguments")) for c in calls])
            if out.kind in ("talk", "done"):
                cycles.finish(cfg, store, sid, "done")           # the answer: the exit snapshot and its artifacts
        else:
            before = max((t["id"] for t in store.turns(sid)), default=0)
            out = engine.handle_reply(cfg, store, sid, text, source, built)
            if usage.get("thought"):
                store.set_thought(sid, before, usage["thought"])
        if trace is not None:
            trace.files()
        say(f"\n[model]\n{text}\n")
        if out.kind == "done" and out.observation:
            say(out.observation)
        if kernel is not None and out.kind in ("talk", "done") and cfg.rlm_digest:
            # after the answer is shown: one more warm request for a technical restore point, not a turn
            try:
                from . import restore, volumes
                volumes.clear_preps(store, sid, human_id)
                restore.schedule(cfg, store, sid, prov, key, built.messages, text,
                                  transport=restore_transport or transport, human_turn_id=human_id)
            except Exception:
                pass
        if out.kind in ("ran", "rejected") or out.kind == "limit" and out.step_id:
            say(out.observation)
            if kernel is not None and cfg.rlm_digest and out.kind == "ran":
                try:
                    from . import volumes
                    here = store.conn.execute("SELECT MAX(id) FROM turns WHERE session_id=?", (sid,)).fetchone()[0]
                    high2 = min(cfg.blocks_history_tokens, budget * 3 // 4)
                    low2 = min(cfg.rlm_digest_cold_tokens, high2) if cfg.rlm_digest_cold_tokens else high2
                    limit2 = low2 if (cold and low2) else high2
                    last_part = volumes.last_part_turn(store, sid, human_id or 0)
                    if volumes.latest_prep(store, sid, human_id or 0, last_part) is None:
                        msgs2, used2, _ = rlm.messages(store, sid, rlm.shown(cfg, sid), high, prov.thought_key,
                                                        rlm.rules(cfg, sid), kernel.names, cfg.rlm_task,
                                                        True, low, cold, None, model=prov.model,
                                                        window=cfg.context_tokens, fit_to=fit_ceiling,
                                                        record=False)
                        if used2 >= volumes.prepare_at(limit2) and here:
                            num = store.conn.execute(
                                "SELECT COUNT(*) FROM turns WHERE session_id=? AND id<=? "
                                "AND role IN ('goal','goal_edit','user')", (sid, int(human_id or 0))).fetchone()[0]
                            volumes.schedule_learned(cfg, store, sid, prov, key, msgs2, int(human_id or 0),
                                                      int(here), human_number=int(num or 1),
                                                      transport=restore_transport or transport,
                                                      timeout=cfg.rlm_learned_timeout_s,
                                                      after_turn_id=last_part)
                except Exception:
                    pass
            continue
        if out.kind == "limit":
            say(out.observation)
            if kernel is not None:
                cycles.finish(cfg, store, sid, "limit")
        prompt = {"done": "Задача закрыта, отчёт сохранён. Следующая цель / exit > ",
                  "talk": "Модель спрашивает. Ответ / exit > ",
                  "limit": "Лимит шагов. Enter — продолжить, exit — выйти > "}.get(out.kind, "> ")
        no_goal = store.task_at(sid) is None
        if no_goal:
            prompt = "Цель / exit > "
        answer = ask_human(prompt).strip()
        while answer == "/help" or (no_goal and not answer):
            say(HELP)
            answer = ask_human(prompt).strip()
        if answer.lower() in ("exit", "quit"):
            return
        if out.kind == "limit" and not answer:
            answer = "Продолжай."
        engine.human_message(store, sid, answer or "Продолжай.")
