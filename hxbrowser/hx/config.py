"""Harness configuration. Everything trusted lives in HOME, workspaces live in HOME/workspaces/<session>.

The sandboxed step may NOT read anything under HOME except its own workspace, so keys, the token
and harness.db are out of reach of model code (see sandbox.py for what that guarantee is worth).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

SESSION_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def default_home() -> Path:
    env = os.environ.get("HX_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".hx_harness").resolve()


class NoKey(RuntimeError):
    pass


def clean_key(key) -> str:
    """A key goes into a header: one word of printable ASCII. What is wrong is said without the key"""
    key = key.strip() if isinstance(key, str) else ""
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise ValueError("a key is one word of Latin letters, digits and signs")
    return key


def _private(folder: Path) -> None:
    """The keys are not encrypted: at least no other user of the machine reads them"""
    try:
        for p, mode in ((folder, 0o700), *((x, 0o600) for x in folder.iterdir() if x.is_file() and not x.is_symlink())):
            if p.stat().st_mode & 0o077:
                p.chmod(mode)
    except OSError:
        pass                                                   # a disk of Windows, or a folder of another user


@dataclass
class Provider:
    base_url: str = ""
    model: str = ""
    key_file: str = ""          # path relative to HOME/keys, e.g. "tinker.key"
    key_env: str = ""           # alternative: env var name
    max_completion_tokens: int = 4096     # 0 = do not send a limit
    temperature: float = 0.6
    # Tinker sits behind Cloudflare, which rejects the default "Python-urllib/x.y" signature
    # with 403 / error 1010 (found by vibe in REQ-002). An honest client name is enough.
    user_agent: str = "hx-harness/0.1.15"
    max_code_lines: int = 0               # lines of code per reply for this model; 0 = the common max_code_lines
    context_tokens: int = 0               # window of this model, 0 = the common context_tokens; a larger one also lifts blocks_history_tokens
    history_tokens: int = 0               # with a larger window: the size at which the old history is told in short, 0 = when the window is nearly full
    thoughts: bool = False                # give the model its own earlier reasoning back, in the field `reasoning` of its messages (block contracts)
    thought_key: str = "reasoning"        # the field in which this server reads the earlier reasoning back (rlm); a wrong one is ignored without an error. "thinking": not a field but a piece of `content` (Mistral, which refuses unknown fields)
    vision: bool = False                  # does this model take image input? (free Inkling 2 Mini: no)
    price_prefill: float = 0.0            # USD per 1M prompt tokens (for the budget guard)
    price_cached: float = -1.0            # USD per 1M prompt tokens the provider took from its cache; -1 = unknown, counted at the full price
    price_sample: float = 0.0             # USD per 1M completion tokens
    budget_usd: float = 0.0               # hard cap on total spend for this model id, summed over all runs; 0 = free model
    cache_ttl_s: int = 0                  # seconds the provider keeps the prompt cache; 0 = unknown (a pause alone never means a cold cache)
    extra: dict = field(default_factory=dict)   # sent at top level of the JSON body


@dataclass
class Decider:
    """An optional decision model that says whether a new user message begins a new subject."""
    base_url: str = "https://api.subq.ai/v1/systemone"
    model: str = "subq-snap-1.3"
    key_provider: str = "subq"             # whose key is used (the same key as the SubQ model)
    timeout_s: float = 5.0
    threshold: float = 0.5                # probability of "yes" at or above which a new subject is taken
    price_input: float = 0.04              # USD per 1M input tokens
    price_output: float = 0.0              # USD per 1M output tokens (free)


@dataclass
class Config:
    home: Path
    context_tokens: int = 65536          # model window (Inkling 2 Mini free tier: 64K)
    reserve_output_tokens: int = 4096
    step_timeout_s: int = 180
    max_output_chars: int = 3200
    max_steps: int = 70
    max_code_lines: int = 200
    check_timeout_s: int = 30            # each node check of the task graph
    max_nodes: int = 24                  # nodes per task
    report_max_bytes: int = 65536        # the done-report copied into the DB             # one reply may carry at most this much code
    send_images: bool = True              # ./preview.png from a step goes to the next request (vision self-check)
    image_tokens: int = 1500              # budget reserved per attached image (estimate)
    preview_max_side: int = 768           # PNG previews are shrunk to this before they reach the model
    blocks_out_chars: int = 4000          # output of one RUN the model gets (`--out-chars`); more for a model with a large context
    blocks_history_tokens: int = 32000    # block contract over the API: the history grows to this size, then is cut to about half
    trace: bool = False                   # keep every request, answer and changed file in HOME/trace (`hx run --trace`)
    contract_note: str = ""               # a line added to the end of the block contract (to compare two wordings)
    v3_try: list = field(default_factory=list)     # rules of v3 on trial (v3.TRY): "done", "steps", "short"; empty = v3 as agreed
    rlm_shell: str = "bash"               # rlm: what runs the shell commands of the model, the real Bash or "python": hx/pysh.py, a small Linux shell in Python
    rlm_jail: str = "linux"               # rlm: "linux", the namespaces, "docker": a container of rlm_image with the workspace as /home/user, or "python": hx/vroot.py, any system, the workspace is /home/user; weaker, a fence against mistakes
    rlm_image: str = "python:3.13"        # rlm_jail "docker": an image with python3 (3.11 or later) and bash; this one has gcc, make and git too
    rlm_fresh_import: bool = False        # rlm: an import in the kernel loads a module of the workspace again if its file has changed (IPython does not)
    rlm_page: bool = False                # rlm: the user reads the replies on the page of `hx web`, which shows pictures by itself; set by hx web, not by hand
    rlm_say: bool = False                 # rlm: the tool gets a second required field, `say`: one short line for the user with every call, shown above the code
    rlm_task: bool = False               # rlm: the kernel gets `task` (finished cycles and their workspace snapshots) and the prompt lines about it
    rlm_digest: bool = False             # rlm: older history is a programmatic digest (questions, say lines, answers); the kernel gets history()
    rlm_digest_cold_tokens: int = 32000   # rlm_digest: the lower size when the cache is surely cold; 0 = same as the normal threshold
    rlm_volume_min_tokens: int = 8000    # rlm_digest: a volume smaller than this is not closed by size
    rlm_volumes_keep: int = 2            # rlm_digest: newest volumes kept in full
    rlm_volumes_fold_at: int = 5         # rlm_digest: from this many volumes, the older ones become one line of the table of contents
    rlm_volume_diff_chars: int = 12000   # rlm_digest: diff characters shown inside a volume (the rest is history("V1.diff"))
    rlm_volume_tail_tokens: int = 15000  # rlm_digest: live tail kept after a volume with the model's learned text
    rlm_learned_timeout_s: float = 20.0  # rlm_digest: seconds given to the model to write what it learned before a cut
    decider: str = ""                     # the decider for a new subject between the two sizes: "" = off, or a name from deciders
    deciders: dict = field(default_factory=lambda: {"subq": asdict(Decider())})   # named deciders (the endpoint, model, key provider, limits)
    guard: str = "off"                    # the guard before a dangerous cell: off, low, normal, high or paranoiac; uses the "subq" decider's endpoint and key
    allow_browser: bool = False           # let steps and checks run Chromium (weakens the sandbox: keep API keys in env only)
    browser: str = ""                     # "" = find one; or "chrome", "msedge", or a path to the executable
    browser_check_timeout_s: int = 90     # for a check that opens a page
    allow_pip: bool = True
    allow_gcc: bool = False               # let steps and checks run gcc and what it built (a built program has no audit hook: weakens the sandbox)
    max_rejections: int = 8              # refused replies in a row before the session waits for a human
    deny_ctypes: bool = True
    use_session_venv: bool = True
    python: str = ""                     # interpreter for steps when no venv (default: sys.executable)
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 8765
    web_port: int = 8770                 # hx web: the page; the files of the sessions are on the next port
    web_public: str = ""                 # the name of the page in a tunnel, as hx.example.com; "": this machine only
    files_public: str = ""               # the name of the files there: another one, a page made by the model must not share the origin of the chat
    web_page: str = "~/hx-playground/dist/index.html"
    provider: str = "tinker"
    allow_paid: bool = False             # refuse Tinker model ids without ":free" unless set to true
    providers: dict = field(default_factory=lambda: {
        # Tinker's OpenAI-compatible endpoint. The docs page shows only a placeholder; this URL is the
        # one used in thinking-machines-lab/tinker-cookbook issue #684. Check it in your console.
        "tinker": asdict(Provider(base_url="https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1",
                                  model="thinkingmachines/Inkling-2-Mini:peft:65536:free",
                                  key_env="TINKER_API_KEY", key_file="tinker.key")),
        # full Inkling 2 Mini takes images; it is a paid id, so it also needs allow_paid=true
        "tinker_vision": asdict(Provider(base_url="https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1",
                                         model="thinkingmachines/Inkling-2-Mini", key_env="TINKER_API_KEY",
                                         key_file="tinker.key", vision=True)),
        # teacher candidate on the same Tinker key (Apache 2.0 per release news). Paid: needs allow_paid=true
        # and a budget_usd in config.json. Prices: Tinker models & pricing page, 2026-12-21.
        "tinker_qwen4": asdict(Provider(base_url="https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1",
                                        model="Qwen/Qwen4-35B-A3B", key_env="TINKER_API_KEY", key_file="tinker.key",
                                        price_prefill=0.12, price_sample=0.96, budget_usd=0.0,
                                        # thinking is on by default and billed as sample tokens; it comes in a
                                        # separate reasoning field, so the reply text stays clean. "off" disables it.
                                        max_completion_tokens=8192, extra={"reasoning_effort": "low"})),
        # Together AI: the same models as in the playground. Names, switches and prices: Qwen's llm.py, 2026-12-22.
        "together_free": asdict(Provider(base_url="https://api.together.xyz/v1", model="Prism-ML/Ternary-Bonsai-27B",
                                         key_env="TOGETHER_API_KEY", key_file="together.key", max_completion_tokens=16384, thought_key="reasoning_content",
                                         extra={"chat_template_kwargs": {"thinking": False}})),
        # Prime Intellect: INTELLECT-4 for nothing (price 0 and "is_free" in GET /models, 2026-12-23; the free one is not ZDR: what is sent may be kept)
        "prime_free": asdict(Provider(base_url="https://api.pinference.ai/api/v1", model="PrimeIntellect/INTELLECT-4-free",
                                      key_env="PRIME_API_KEY", key_file="prime.key", max_completion_tokens=16384, thoughts=True,
                                      extra={"reasoning_effort": "low"})),
        # paid: needs a budget (`hx run --budget 0.10`, or budget_usd in config.json)
        "together_spot": asdict(Provider(base_url="https://api.together.xyz/v1", model="deepseek-ai/DeepSeek-V4.1-Flash-1214-spot",
                                         key_env="TOGETHER_API_KEY", key_file="together.key", max_completion_tokens=16384,
                                         price_prefill=0.06, price_sample=0.24, extra={"reasoning_effort": "none"})),
        # Qwen4 35B A3B at half price, requests may wait. Prices: GET /models, 2026-12-24
        "prime_qwen4": asdict(Provider(base_url="https://api.pinference.ai/api/v1", model="qwen/qwen4-35b-a3b-flex",
                                       key_env="PRIME_API_KEY", key_file="prime.key", max_completion_tokens=16384,
                                       price_prefill=0.03, price_cached=0.0015, price_sample=0.18, extra={"reasoning_effort": "low"})),
        # Mistral 5 Nano, preview, 95B MoE, window 1M. It takes temperature 1 only; without a low effort it can think up to the limit of the reply. Prices: docs.mistral.ai/inference/pricing, 2026-12-26
        "mistral": asdict(Provider(base_url="https://api.mistral.ai/v1", model="mistral-5-nano",
                                   key_env="MISTRAL_API_KEY", key_file="mistral.key", max_completion_tokens=16384, temperature=1.0, context_tokens=1_048_576, history_tokens=128_000,
                                   thoughts=True, thought_key="thinking", price_prefill=0.105, price_cached=0.0125, price_sample=0.30, extra={"reasoning_effort": "low"})),
        # SubQ Savant 1.5, early access, window 4M, so the history is not cut and summed up as for the small models. It always reasons and takes temperature 1 only: any other is HTTP 400.
        # No limit on the reply: its reasoning counts in it, and a limited request came back with 32000 tokens of thoughts and no answer
        # The list prices, https://subq.ai/pricing, 2026-12-24: half of them is charged through December 27, so until then the budget guard counts double
        "subq": asdict(Provider(base_url="https://api.subq.ai/v1", model="subq-savant-1.5",
                                key_env="SUBQ_API_KEY", key_file="subq.key", max_completion_tokens=0, temperature=1.0, context_tokens=4_000_000, history_tokens=1_000_000,
                                price_prefill=0.10, price_cached=0.01, price_sample=0.50, cache_ttl_s=1800, extra={"reasoning_effort": "low"})),
        "groq": asdict(Provider(base_url="https://api.groq.com/openai/v1",
                                model="qwen/qwen3.8-27b", key_file="groq.key",
                                extra={"reasoning_effort": "low", "top_p": 0.95})),
    })

    # ---- derived paths
    @property
    def db_path(self) -> Path:
        return self.home / "harness.db"

    @property
    def workspaces(self) -> Path:
        return self.home / "workspaces"

    @property
    def versions(self) -> Path:
        """Git histories of the workspaces of the sessions, one repository each: HX_HOME/versions/<session>.git"""
        return self.home / "versions"

    @property
    def keys_dir(self) -> Path:
        return self.home / "keys"

    @property
    def token_path(self) -> Path:
        return self.home / "bridge.token"

    def workspace(self, session: str) -> Path:
        check_session_name(session)
        return (self.workspaces / session).resolve()

    def step_python(self, session: str) -> str:
        if self.use_session_venv:
            ws = self.workspace(session)
            exe = ws / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if exe.exists():
                return str(exe)
        return self.python or sys.executable

    @property
    def env(self) -> Path:
        """The one environment of all sessions of the contract rlm, filled by the user with `hx pip install`"""
        return self.home / "env"

    def rlm_python(self) -> str:
        exe = self.env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return self.python or (str(exe) if (self.env / ".hx_ok").exists() and exe.exists() else sys.executable)

    def vision(self, name: str | None = None) -> bool:
        """Images reach the model only if the provider can see and send_images is on."""
        raw = self.providers.get(name or self.provider) or {}
        return bool(self.send_images and raw.get("vision"))

    def provider_cfg(self, name: str | None = None) -> Provider:
        name = name or self.provider
        raw = self.providers.get(name)
        if raw is None:
            raise KeyError(f"unknown provider {name!r}")
        prov = Provider(**raw)
        if "thinkingmachines" in prov.base_url and not prov.model.endswith(":free"):
            if not self.allow_paid:
                raise RuntimeError(f"{prov.model} is a paid Tinker id; set allow_paid=true in config.json to use it")
            if prov.budget_usd <= 0 or (prov.price_prefill <= 0 and prov.price_sample <= 0):
                raise RuntimeError(f"{prov.model} is paid: set its price_prefill, price_sample and budget_usd in config.json")
        elif prov.price_prefill + prov.price_sample > 0 and prov.budget_usd <= 0:
            raise RuntimeError(f"{prov.model} is paid: give it a limit in dollars, `hx run ... --budget 0.10` or budget_usd in config.json")
        return prov

    def stored_keys(self, prov: Provider) -> list[str]:
        """The environment first, then the file"""
        out = [os.environ.get(prov.key_env, "")] if prov.key_env else []
        if prov.key_file:
            try:
                out.append((self.keys_dir / prov.key_file).read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                pass
        return [k.strip() for k in out if k.strip()]

    def api_key(self, prov: Provider, bad=()) -> str:
        """`bad`: those the server has refused. Asked for before each request, so a new key is in use at once"""
        for key in self.stored_keys(prov):
            if key not in bad:
                return key
        raise NoKey(f"no API key{' that the server accepts' if bad else ''}: set {prov.key_env or '<env>'} or put it into {self.keys_dir / (prov.key_file or '<file>')}, or run `hx key`")

    def put_key(self, prov: Provider, key: str) -> None:
        """The other half of the store: whole or not at all, and readable by the user only"""
        key = clean_key(key)
        if not prov.key_file:
            raise ValueError("this provider has no key_file in the config")
        path = self.keys_dir / prov.key_file
        part = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
        try:
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)

    def bridge_token(self) -> str:
        """Random token for the local runner, created once, readable only by the user."""
        self.home.mkdir(parents=True, exist_ok=True)
        if self.token_path.exists():
            tok = self.token_path.read_text(encoding="utf-8").strip()
            if len(tok) >= 32:
                return tok
        tok = secrets.token_urlsafe(32)
        self.token_path.write_text(tok, encoding="utf-8")
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass
        return tok


def check_session_name(name: str) -> str:
    if not SESSION_RE.match(name or ""):
        raise ValueError("session name: 1-64 chars of [A-Za-z0-9_-]")
    return name


def load_config(home: Path | None = None) -> Config:
    home = (home or default_home()).resolve()
    cfg = Config(home=home)
    path = home / "config.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        for k, v in data.items():
            if k == "providers" and isinstance(v, dict):
                merged = dict(cfg.providers)
                for pname, pv in v.items():
                    base = dict(merged.get(pname, asdict(Provider())))
                    base.update(pv)
                    merged[pname] = base
                cfg.providers = merged
            elif k == "deciders" and isinstance(v, dict):
                merged = dict(cfg.deciders)
                for dname, dv in v.items():
                    base = dict(merged.get(dname, asdict(Decider())))
                    base.update(dv)
                    merged[dname] = base
                cfg.deciders = merged
            elif k != "home" and hasattr(cfg, k):
                setattr(cfg, k, v)
    from . import guard as guard_mod
    cfg.guard = guard_mod.normalize_level(cfg.guard)
    for d in (home, cfg.workspaces, cfg.keys_dir):
        d.mkdir(parents=True, exist_ok=True)
    _private(cfg.keys_dir)
    return cfg
