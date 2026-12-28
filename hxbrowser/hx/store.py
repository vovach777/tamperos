"""SQLite session store — the single source of truth for a session.

Both modes (API loop and the Tampermonkey bridge) write the same tables, so a session can be
started in one mode and continued in the other, or rebuilt into a fresh 64K context at any time.
The workspace's own agent_memory.db belongs to the model; this DB lives outside the workspace.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',      -- active | done | stopped
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    contract TEXT NOT NULL DEFAULT '',          -- "" python steps, "blocks", "v3", "rlm"
    parent_id TEXT NOT NULL DEFAULT '',         -- session this one was forked from, '' for the root
    fork_cycle INTEGER                           -- cycle of the parent at which the fork was taken, NULL if not a fork
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,          -- goal | user | assistant | observation | notice
    content TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',   -- api | bridge | human | harness
    content_sha TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',     -- the model that wrote this turn (assistant turns); '' = unknown
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_session ON turns(session_id, id);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    assistant_turn_id INTEGER NOT NULL REFERENCES turns(id),
    observation_turn_id INTEGER REFERENCES turns(id),
    code TEXT NOT NULL,
    exit_code INTEGER,
    status_line TEXT NOT NULL DEFAULT '',   -- the model's one-sentence status before the code
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS steps_session ON steps(session_id, id);
CREATE TABLE IF NOT EXISTS tasks (        -- one numbered task per goal; its turns start at goal_turn_id
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    num INTEGER NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    goal_turn_id INTEGER NOT NULL REFERENCES turns(id),
    status TEXT NOT NULL DEFAULT 'open',      -- open | reporting | closed
    report_base_sha TEXT,                     -- report file as it was when reporting began (must change)
    created_at TEXT NOT NULL,
    closed_at TEXT,
    UNIQUE(session_id, num)
);
CREATE TABLE IF NOT EXISTS nodes (        -- the task graph; status is written by the harness only
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    key TEXT NOT NULL,
    title TEXT NOT NULL,
    check_code TEXT NOT NULL,
    deps TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | pass | fail | blocked | cancelled
    reason TEXT NOT NULL DEFAULT '',          -- why it was cancelled
    last_output TEXT NOT NULL DEFAULT '',
    checked_at_step INTEGER,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, key)
);
CREATE TABLE IF NOT EXISTS reports (      -- the model's done-report, copied out of the workspace
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
    path TEXT NOT NULL,                       -- copy under HX_HOME/reports/<session>/
    sha TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (       -- every paid or free request, for the budget guard
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    usd REAL NOT NULL,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contexts (     -- what the model was shown when it wrote an assistant turn
    assistant_turn_id INTEGER PRIMARY KEY REFERENCES turns(id),
    snapshot TEXT NOT NULL,
    budget_tokens INTEGER NOT NULL,
    used_tokens INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trajectory (   -- 0.2.20: where the current task stands (trajectory.py); every TRACE itself is in the turns
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    task_id INTEGER,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kernel_state (  -- what the kernel of the rlm contract held after its last cell, JSON list of short names
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    names TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cycles (        -- one word of the user and everything until the answer; the index of the file history
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    num INTEGER NOT NULL,                 -- 1, 2, 3... in the session
    task_id INTEGER,                      -- the goal (tasks.id) of the cycle, NULL before any goal
    in_turn_id INTEGER,                   -- the turn of the user's message
    out_turn_id INTEGER,                  -- the turn of the answer
    snapshot_in TEXT NOT NULL DEFAULT '', -- commit of HX_HOME/versions/<session>.git at entry
    snapshot_out TEXT NOT NULL DEFAULT '',-- commit at exit
    changed TEXT NOT NULL DEFAULT '[]',   -- JSON list of paths new, changed or deleted between the two
    status TEXT NOT NULL DEFAULT 'open',  -- open | done | limit | stopped | error | killed
    owner TEXT NOT NULL DEFAULT '',       -- the run that opened it; another run closes it as killed
    state_out TEXT NOT NULL DEFAULT '{}', -- JSON: the session and its latest task at the exit border
    created_at TEXT NOT NULL,
    closed_at TEXT,
    UNIQUE(session_id, num)
);
CREATE INDEX IF NOT EXISTS cycles_session ON cycles(session_id, num);
CREATE TABLE IF NOT EXISTS digest_cuts (   -- every border of the digest and every decider answer; the last cut row is the border
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id INTEGER NOT NULL REFERENCES turns(id),   -- cut=1: first live turn; cut=0: the human turn the decider answered for
    message_no INTEGER NOT NULL DEFAULT 0,
    cut INTEGER NOT NULL DEFAULT 0,        -- 1: a border before this turn; 0: a decider no/error/no_key (no border)
    reason TEXT NOT NULL DEFAULT '',       -- cold | size | decider | size_decided
    budget INTEGER NOT NULL DEFAULT 0,     -- digest token budget at this border (0 = derive from the size)
    probability REAL,                      -- the decider's probability of "yes", NULL without an answer
    model TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',      -- yes | no | error | no_key | decided
    points_upto INTEGER NOT NULL DEFAULT -1, -- the newest restore point this border may show (-1: all, for old rows)
    owner_model TEXT NOT NULL DEFAULT '',   -- the model whose border is kept here (reason model is its first arrival)
    view INTEGER NOT NULL DEFAULT 0,        -- how much of the digest is hidden to fit a small window (0: all)
    window_tokens INTEGER NOT NULL DEFAULT 0, -- the model window this fit was made for (0: unknown)
    fit TEXT NOT NULL DEFAULT '',            -- JSON: gradual hiding chosen for this border and window
    created_at TEXT NOT NULL,
    UNIQUE(session_id, turn_id, owner_model, window_tokens)
);
CREATE INDEX IF NOT EXISTS digest_cuts_session ON digest_cuts(session_id, turn_id, id);
CREATE TABLE IF NOT EXISTS restore_points (  -- harness's technical mark of a finished message: the clean want and the material it has
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id INTEGER NOT NULL REFERENCES turns(id),   -- the human message this point belongs to
    message_no INTEGER NOT NULL DEFAULT 0,         -- its #N
    want TEXT NOT NULL DEFAULT '',                -- what the user wants, precise, with every ban and wish
    have TEXT NOT NULL DEFAULT '[]',              -- JSON: [{"what": ..., "where": "message: lines A-B" | "file: relative/path"}]
    model TEXT NOT NULL DEFAULT '',               -- the model that wrote this point
    created_at TEXT NOT NULL,
    UNIQUE(session_id, turn_id)
);
CREATE INDEX IF NOT EXISTS restore_points_session ON restore_points(session_id, turn_id);
CREATE TABLE IF NOT EXISTS volumes (        -- closed, immutable rolls of the older history (rlm_digest)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    num INTEGER NOT NULL,                 -- V1, V2, ... in the session
    kind TEXT NOT NULL DEFAULT 'messages', -- messages: whole messages; part: a part of an unfinished message
    first_turn_id INTEGER NOT NULL REFERENCES turns(id),
    last_turn_id INTEGER NOT NULL REFERENCES turns(id),
    first_message INTEGER NOT NULL DEFAULT 0,
    last_message INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,                   -- the exact text shown for this volume; never rewritten
    diff TEXT NOT NULL DEFAULT '',         -- full diff at its closing, opened with history("V1.diff")
    learned TEXT NOT NULL DEFAULT '',      -- what the model wrote when it closed it itself
    changed TEXT NOT NULL DEFAULT '[]',    -- JSON list of changed paths
    closed_by TEXT NOT NULL DEFAULT '',    -- model | decider | size
    reason TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(session_id, num)
);
CREATE INDEX IF NOT EXISTS volumes_session ON volumes(session_id, num);
CREATE TABLE IF NOT EXISTS volume_preps (    -- model-written text for a volume, prepared before a cut (rlm_digest)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    human_turn_id INTEGER NOT NULL REFERENCES turns(id),
    upto_turn_id INTEGER NOT NULL REFERENCES turns(id),
    text TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS volume_preps_session ON volume_preps(session_id, human_turn_id, id);
CREATE TABLE IF NOT EXISTS answer_images (   -- thumbnails of pictures shown in answers; they go with the session
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    name TEXT NOT NULL,
    rev TEXT NOT NULL DEFAULT '',
    thumb BLOB NOT NULL,
    thumb_type TEXT NOT NULL DEFAULT 'image/webp',
    size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, turn_id, name)
);
CREATE INDEX IF NOT EXISTS answer_images_by_name ON answer_images(session_id, name, rev, id);
-- 0.3.0, the v3 contract (tables: vibe's)
CREATE TABLE IF NOT EXISTS blobs (        -- file contents for ROLLBACK, each once; zlib
    sha256 TEXT PRIMARY KEY,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS file_snapshots (   -- what a file was before the step that changed it
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    step_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT,                              -- NULL: it wasn't there
    UNIQUE(session_id, step_id, path)
);
CREATE TABLE IF NOT EXISTS artifacts (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    path TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'work',        -- target | check | work
    sha256 TEXT NOT NULL,
    lines INTEGER NOT NULL,
    last_step_id INTEGER NOT NULL,
    check_status TEXT NOT NULL DEFAULT 'unknown',   -- pass | fail | unknown
    PRIMARY KEY (session_id, path)
);
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    task_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                       -- fact | gap | dead_end
    key TEXT NOT NULL,
    summary TEXT NOT NULL,
    step_id INTEGER NOT NULL,
    artifact_path TEXT,                       -- NULL: about the task or the data, never stale
    artifact_sha TEXT,
    status TEXT NOT NULL DEFAULT 'active'     -- active | stale | closed
);
CREATE INDEX IF NOT EXISTS knowledge_active ON knowledge(session_id, task_id, status, kind);
CREATE TABLE IF NOT EXISTS milestones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    task_id INTEGER NOT NULL,
    step_id INTEGER NOT NULL,
    event TEXT NOT NULL,                      -- check_progress | artifact_new | gap_open | gap_close | dead_end | plan
    summary TEXT NOT NULL
);
"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def slugify(text: str, max_len: int = 40) -> str:
    """ASCII slug for report file names: transliterated Cyrillic, [a-z0-9-]."""
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    t = "".join(_TR.get(ch, ch) for ch in first.lower())
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    t = t[:max_len].rstrip("-")
    return t or "task"


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(sessions)")}
        if "contract" not in cols:   # 0.2.0: "" python steps, "blocks" the block contract
            self.conn.execute("ALTER TABLE sessions ADD COLUMN contract TEXT NOT NULL DEFAULT ''")
        if "parent_id" not in cols:  # fork: the session it came from, and its cycle
            self.conn.execute("ALTER TABLE sessions ADD COLUMN parent_id TEXT NOT NULL DEFAULT ''")
        if "fork_cycle" not in cols:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN fork_cycle INTEGER")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(turns)")}
        if "image" not in cols:   # 0.1.5: preview image attached to an observation
            self.conn.execute("ALTER TABLE turns ADD COLUMN image TEXT")
        if "thought" not in cols:  # 0.3.12: the reasoning that came with a reply over the API; never parsed, never a part of the reply
            self.conn.execute("ALTER TABLE turns ADD COLUMN thought TEXT NOT NULL DEFAULT ''")
        if "calls" not in cols:    # 0.4.0, the rlm contract: the native tool calls of a reply, JSON as they came
            self.conn.execute("ALTER TABLE turns ADD COLUMN calls TEXT NOT NULL DEFAULT ''")
        if "model" not in cols:    # author of a reply, for model changes inside one chat
            self.conn.execute("ALTER TABLE turns ADD COLUMN model TEXT NOT NULL DEFAULT ''")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(contexts)")}
        if "max_code_lines" not in cols:   # 0.1.12: the limit named in the prompt of that request
            self.conn.execute("ALTER TABLE contexts ADD COLUMN max_code_lines INTEGER NOT NULL DEFAULT 200")
        if "browser" not in cols:          # 0.1.15: whether that prompt had the browser section
            self.conn.execute("ALTER TABLE contexts ADD COLUMN browser INTEGER NOT NULL DEFAULT 0")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        if "replan" not in cols:           # 0.1.13: the goal was edited and the graph not yet revised
            self.conn.execute("ALTER TABLE tasks ADD COLUMN replan INTEGER NOT NULL DEFAULT 0")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(steps)")}
        for c in ("resent", "reread"):     # 0.1.12: lines of existing files sent again / printed back (economy.py)
            if c not in cols:
                self.conn.execute(f"ALTER TABLE steps ADD COLUMN {c} INTEGER NOT NULL DEFAULT 0")
        for c, kind in (("workspace_sha", "TEXT NOT NULL DEFAULT ''"), ("stdout_sha", "TEXT NOT NULL DEFAULT ''"), ("had_progress", "INTEGER NOT NULL DEFAULT 0")):
            if c not in cols:              # 0.3.0
                self.conn.execute(f"ALTER TABLE steps ADD COLUMN {c} {kind}")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(usage)")}
        if "cached_tokens" not in cols:    # 0.2.9: how much of the prompt the provider had in its cache
            self.conn.execute("ALTER TABLE usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(cycles)")}
        if cols and "state_out" not in cols:
            self.conn.execute("ALTER TABLE cycles ADD COLUMN state_out TEXT NOT NULL DEFAULT '{}'")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(digest_cuts)")}
        if cols and "points_upto" not in cols:  # rlm_digest: the border keeps the points it was made with
            self.conn.execute("ALTER TABLE digest_cuts ADD COLUMN points_upto INTEGER NOT NULL DEFAULT -1")
        if cols and "owner_model" not in cols:  # rlm_digest: a border belongs to the model that made it
            self.conn.execute("ALTER TABLE digest_cuts ADD COLUMN owner_model TEXT NOT NULL DEFAULT ''")
        if cols and "view" not in cols:         # rlm_digest: the border keeps how much it hides for a small window
            self.conn.execute("ALTER TABLE digest_cuts ADD COLUMN view INTEGER NOT NULL DEFAULT 0")
        if cols and "window_tokens" not in cols:
            self.conn.execute("ALTER TABLE digest_cuts ADD COLUMN window_tokens INTEGER NOT NULL DEFAULT 0")
        if cols and "fit" not in cols:
            self.conn.execute("ALTER TABLE digest_cuts ADD COLUMN fit TEXT NOT NULL DEFAULT ''")
        # An older digest_cuts had one row per turn only; one border now belongs to a model and a window.
        uniques = []
        for ix in self.conn.execute("PRAGMA index_list(digest_cuts)").fetchall():
            if ix[2]:
                uniques.append([r[2] for r in self.conn.execute(f"PRAGMA index_info('{ix[1]}')").fetchall()])
        if cols and ["session_id", "turn_id"] in uniques:
            self.conn.commit()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self._rebuild_digest_cuts()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                self.conn.close()
                raise
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(restore_points)")}
        if cols and not {"want", "have"} <= cols:  # the first form (intent/task/rules/input/guessed) is dropped: not released
            self.conn.execute("DROP TABLE restore_points")
            self.conn.execute("CREATE TABLE restore_points ("
                               "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), "
                               "turn_id INTEGER NOT NULL REFERENCES turns(id), message_no INTEGER NOT NULL DEFAULT 0, "
                               "want TEXT NOT NULL DEFAULT '', have TEXT NOT NULL DEFAULT '[]', "
                               "model TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
                               "UNIQUE(session_id, turn_id))")
            self.conn.execute("CREATE INDEX IF NOT EXISTS restore_points_session ON restore_points(session_id, turn_id)")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(restore_points)")}
        if cols and "model" not in cols:
            self.conn.execute("ALTER TABLE restore_points ADD COLUMN model TEXT NOT NULL DEFAULT ''")
        self._attribute_old_models()
        self.conn.commit()

    def _rebuild_digest_cuts(self) -> None:
        """Rebuild the old one-border-per-turn table inside a transaction; a failure leaves the old table whole."""
        self.conn.execute("ALTER TABLE digest_cuts RENAME TO digest_cuts_old")
        self.conn.execute("""CREATE TABLE digest_cuts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id),
            turn_id INTEGER NOT NULL REFERENCES turns(id),
            message_no INTEGER NOT NULL DEFAULT 0,
            cut INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            budget INTEGER NOT NULL DEFAULT 0,
            probability REAL,
            model TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT '',
            points_upto INTEGER NOT NULL DEFAULT -1,
            owner_model TEXT NOT NULL DEFAULT '',
            view INTEGER NOT NULL DEFAULT 0,
            window_tokens INTEGER NOT NULL DEFAULT 0,
            fit TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(session_id, turn_id, owner_model, window_tokens)
        )""")
        self.conn.execute("INSERT INTO digest_cuts (id, session_id, turn_id, message_no, cut, reason, budget, probability, model, outcome, points_upto, owner_model, view, window_tokens, fit, created_at) "
                           "SELECT id, session_id, turn_id, message_no, cut, reason, budget, probability, model, outcome, points_upto, owner_model, view, window_tokens, fit, created_at FROM digest_cuts_old")
        self.conn.execute("DROP TABLE digest_cuts_old")
        self.conn.execute("CREATE INDEX IF NOT EXISTS digest_cuts_session ON digest_cuts(session_id, turn_id, id)")

    def _attribute_old_models(self) -> None:
        """Old rows: a session whose usage names exactly one model gets it on its assistant turns,
        cut borders and points. More than one model, or none, stays unknown ('') and its thought is
        never sent to another model."""
        rows = self.conn.execute(
            "SELECT DISTINCT u.session_id, u.model FROM usage u JOIN turns t ON t.session_id=u.session_id "
            "WHERE u.model<>'' AND t.role='assistant' AND t.model=''").fetchall()
        by: dict = {}
        for r in rows:
            by.setdefault(r["session_id"], set()).add(r["model"])
        for sid, models in by.items():
            if len(models) != 1:
                continue
            model = next(iter(models))
            self.conn.execute("UPDATE turns SET model=? WHERE session_id=? AND role='assistant' AND model=''", (model, sid))
            self.conn.execute("UPDATE digest_cuts SET owner_model=? WHERE session_id=? AND cut=1 AND owner_model=''", (model, sid))
            self.conn.execute("UPDATE restore_points SET model=? WHERE session_id=? AND model=''", (model, sid))

    def close(self):
        self.conn.close()

    @contextmanager
    def tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    # ---- sessions
    v3_try: tuple = ()                    # Config.v3_try of the program that opened the DB

    def is_blocks(self, sid: str) -> bool:
        """The block contract, with TRACE ("blocks"), with a forecast ("forecast") or with ПЛАН ("v3")."""
        return self.session(sid)["contract"] in ("blocks", "forecast", "v3")

    def create_session(self, sid: str, goal: str, contract: str = "") -> None:
        with self.tx() as c:
            c.execute("INSERT INTO sessions(id, goal, status, created_at, updated_at, contract) VALUES (?,?,?,?,?,?)",
                      (sid, goal, "active", now(), now(), contract))
            if not goal.strip():
                return              # 0.1.13: an empty start, the first goal comes from the user later
            cur = c.execute("INSERT INTO turns(session_id, role, content, source, content_sha, created_at) VALUES (?,?,?,?,?,?)",
                            (sid, "goal", goal, "human", sha(goal), now()))
            self._new_task(c, sid, int(cur.lastrowid), goal)

    def edit_goal(self, sid: str, task_id: int, goal: str) -> None:
        """Change the goal of an unfinished task. The old wording stays in the log (earlier contexts showed it);
        the task cannot close until the model has gone over its graph again."""
        with self.tx() as c:
            c.execute("UPDATE sessions SET goal=?, status='active', updated_at=? WHERE id=?", (goal, now(), sid))
            c.execute("INSERT INTO turns(session_id, role, content, source, content_sha, created_at) VALUES (?,?,?,?,?,?)",
                      (sid, "goal_edit", goal, "human", sha(goal), now()))
            c.execute("UPDATE tasks SET title=?, status='open', report_base_sha=NULL, replan=1 WHERE id=?",
                      (goal.strip().splitlines()[0][:200], task_id))

    def clear_replan(self, task_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET replan=0 WHERE id=?", (task_id,))

    def session(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()

    def set_goal(self, sid: str, goal: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE sessions SET goal=?, status='active', updated_at=? WHERE id=?", (goal, now(), sid))
            cur = c.execute("INSERT INTO turns(session_id, role, content, source, content_sha, created_at) VALUES (?,?,?,?,?,?)",
                            (sid, "goal", goal, "human", sha(goal), now()))
            self._new_task(c, sid, int(cur.lastrowid), goal)

    def set_status(self, sid: str, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE sessions SET status=?, updated_at=? WHERE id=?", (status, now(), sid))

    # ---- turns
    def add_turn(self, sid: str, role: str, content: str, source: str = "", model: str = "") -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO turns(session_id, role, content, source, content_sha, model, created_at) VALUES (?,?,?,?,?,?,?)",
                            (sid, role, content, source, sha(content), model or "", now()))
            c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now(), sid))
            return int(cur.lastrowid)

    def set_turn_model(self, turn_id: int, model: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE turns SET model=? WHERE id=?", (model or "", turn_id))

    def set_turn_image(self, turn_id: int, image: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE turns SET image=? WHERE id=?", (image, turn_id))

    def set_thought(self, sid: str, after_id: int, thought: str) -> None:
        """For the reply logged after turn `after_id`, if it was logged at all."""
        with self.tx() as c:
            c.execute("UPDATE turns SET thought=? WHERE id=(SELECT MIN(id) FROM turns WHERE session_id=? AND role='assistant' AND id>?)", (thought, sid, after_id))

    def set_calls(self, turn_id: int, calls: str, thought: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE turns SET calls=?, thought=? WHERE id=?", (calls, thought, turn_id))

    def turns(self, sid: str, upto_id: int | None = None) -> list[sqlite3.Row]:
        if upto_id is None:
            return self.conn.execute("SELECT * FROM turns WHERE session_id=? ORDER BY id", (sid,)).fetchall()
        return self.conn.execute("SELECT * FROM turns WHERE session_id=? AND id<=? ORDER BY id", (sid, upto_id)).fetchall()

    def last_assistant(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM turns WHERE session_id=? AND role='assistant' ORDER BY id DESC LIMIT 1", (sid,)).fetchone()

    # ---- steps
    def add_step(self, sid: str, assistant_turn_id: int, code: str, status_line: str) -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO steps(session_id, assistant_turn_id, code, status_line, created_at) VALUES (?,?,?,?,?)",
                            (sid, assistant_turn_id, code, status_line[:300], now()))
            return int(cur.lastrowid)

    def finish_step(self, step_id: int, exit_code: int, observation_turn_id: int, duration_ms: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE steps SET exit_code=?, observation_turn_id=?, duration_ms=? WHERE id=?",
                      (exit_code, observation_turn_id, duration_ms, step_id))

    def set_economy(self, step_id: int, resent: int, reread: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE steps SET resent=?, reread=? WHERE id=?", (resent, reread, step_id))

    def steps(self, sid: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM steps WHERE session_id=? ORDER BY id", (sid,)).fetchall()

    def step_for_assistant(self, assistant_turn_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM steps WHERE assistant_turn_id=?", (assistant_turn_id,)).fetchone()

    def step_count(self, sid: str) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM steps WHERE session_id=?", (sid,)).fetchone()[0])

    # ---- the trajectory of the current task
    def trajectory(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM trajectory WHERE session_id=?", (sid,)).fetchone()

    def save_trajectory(self, sid: str, task_id: int | None, state: dict) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO trajectory(session_id, task_id, state, updated_at) VALUES (?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                      "task_id=excluded.task_id, state=excluded.state, updated_at=excluded.updated_at", (sid, task_id, json.dumps(state, ensure_ascii=False), now()))

    # ---- cycles of the rlm contract: the index of the history of the workspace
    def add_cycle(self, sid: str, task_id, in_turn_id, snapshot_in: str, owner: str = "") -> int:
        with self.tx() as c:
            num = int(c.execute("SELECT COALESCE(MAX(num),0)+1 FROM cycles WHERE session_id=?", (sid,)).fetchone()[0])
            cur = c.execute("INSERT INTO cycles(session_id, num, task_id, in_turn_id, snapshot_in, owner, created_at) VALUES (?,?,?,?,?,?,?)",
                             (sid, num, task_id, in_turn_id, snapshot_in, owner, now()))
            return int(cur.lastrowid)

    def cycle(self, cid: int):
        return self.conn.execute("SELECT * FROM cycles WHERE id=?", (cid,)).fetchone()

    def cycles(self, sid: str):
        return self.conn.execute("SELECT * FROM cycles WHERE session_id=? ORDER BY num", (sid,)).fetchall()

    def open_cycles(self, sid: str):
        return self.conn.execute("SELECT * FROM cycles WHERE session_id=? AND status='open' ORDER BY num", (sid,)).fetchall()

    def open_cycle(self, sid: str):
        return self.conn.execute("SELECT * FROM cycles WHERE session_id=? AND status='open' ORDER BY num DESC LIMIT 1", (sid,)).fetchone()

    def latest_closed_cycle(self, sid: str, after_num: int = 0):
        return self.conn.execute("SELECT * FROM cycles WHERE session_id=? AND status<>'open' AND num>? ORDER BY num DESC LIMIT 1", (sid, after_num)).fetchone()

    def reopen_cycle(self, cid: int, owner: str = "", task_id=None) -> None:
        """A new try of the same message goes on in its cycle: open it again at the same entry."""
        with self.tx() as c:
            c.execute("UPDATE cycles SET status='open', out_turn_id=NULL, snapshot_out='', changed='[]', state_out='{}', closed_at=NULL, owner=?, task_id=COALESCE(?, task_id) WHERE id=?",
                      (owner, task_id, cid))

    def finish_cycle(self, cid: int, status: str, out_turn_id, snapshot_out: str, changed: str, state_out: str = "{}") -> None:
        with self.tx() as c:
            c.execute("UPDATE cycles SET status=?, out_turn_id=?, snapshot_out=?, changed=?, state_out=?, closed_at=? WHERE id=?",
                      (status, out_turn_id, snapshot_out, changed, state_out, now(), cid))

    def next_cycle_num(self, sid: str) -> int:
        return int(self.conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM cycles WHERE session_id=?", (sid,)).fetchone()[0])

    # ---- the kept cuts and decider answers of rlm_digest
    def add_digest_cut(self, sid: str, turn_id: int, cut: bool = True, reason: str = "", message_no: int = 0,
                        budget: int = 0, probability=None, model: str = "", outcome: str = "",
                        points_upto: int | None = None, owner_model: str = "", force: bool = False,
                        view: int = 0, window_tokens: int = 0, fit: str = "") -> None:
        with self.tx() as c:
            if points_upto is None:
                points_upto = int(c.execute("SELECT COALESCE(MAX(id),0) FROM restore_points WHERE session_id=?", (sid,)).fetchone()[0])
            if force:
                c.execute("DELETE FROM digest_cuts WHERE session_id=? AND turn_id=? AND owner_model=? AND window_tokens=?",
                          (sid, int(turn_id), owner_model or "", int(window_tokens or 0)))
            c.execute("INSERT INTO digest_cuts(session_id, turn_id, message_no, cut, reason, budget, probability, model, outcome, points_upto, owner_model, view, window_tokens, fit, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id, turn_id, owner_model, window_tokens) DO UPDATE SET "
                      "budget=CASE WHEN digest_cuts.budget=0 AND excluded.budget>0 THEN excluded.budget ELSE digest_cuts.budget END, "
                      "owner_model=CASE WHEN digest_cuts.owner_model='' THEN excluded.owner_model ELSE digest_cuts.owner_model END, "
                      "view=CASE WHEN excluded.view>digest_cuts.view THEN excluded.view ELSE digest_cuts.view END, "
                      "window_tokens=CASE WHEN excluded.window_tokens>0 THEN excluded.window_tokens ELSE digest_cuts.window_tokens END, "
                      "fit=CASE WHEN excluded.fit<>'' THEN excluded.fit ELSE digest_cuts.fit END",
                      (sid, turn_id, message_no, 1 if cut else 0, reason, int(budget or 0), probability, model, outcome,
                       int(points_upto), owner_model or "", int(view or 0), int(window_tokens or 0), fit or "", now()))

    def digest_cuts(self, sid: str):
        return self.conn.execute("SELECT * FROM digest_cuts WHERE session_id=? ORDER BY turn_id, id", (sid,)).fetchall()

    def digest_cut(self, sid: str, turn_id: int):
        return self.conn.execute("SELECT * FROM digest_cuts WHERE session_id=? AND turn_id=? ORDER BY id DESC LIMIT 1", (sid, turn_id)).fetchone()

    def last_digest_cut(self, sid: str):
        return self.conn.execute("SELECT * FROM digest_cuts WHERE session_id=? AND cut=1 ORDER BY turn_id DESC, id DESC LIMIT 1", (sid,)).fetchone()

    def last_usage(self, sid: str, model: str):
        return self.conn.execute("SELECT * FROM usage WHERE session_id=? AND model=? ORDER BY id DESC LIMIT 1", (sid, model)).fetchone()

    def usage_rows(self, model: str):
        """Every call of one provider's model in this home, oldest first within each session."""
        return self.conn.execute(
            "SELECT session_id, model, prompt_tokens, cached_tokens, created_at FROM usage WHERE model=? "
            "ORDER BY session_id, id", (model,)).fetchall()

    # ---- the restore points of rlm_digest: one technical mark per finished human message, never rewritten
    def add_restore_point(self, sid: str, turn_id: int, message_no: int, want: str, have: list, model: str = "") -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO restore_points(session_id, turn_id, message_no, want, have, model, created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (sid, int(turn_id), int(message_no), want or "",
                       json.dumps(list(have or []), ensure_ascii=False), model or "", now()))

    def restore_points(self, sid: str):
        return self.conn.execute("SELECT * FROM restore_points WHERE session_id=? ORDER BY turn_id, id", (sid,)).fetchall()

    def restore_point(self, sid: str, turn_id: int):
        return self.conn.execute("SELECT * FROM restore_points WHERE session_id=? AND turn_id=?", (sid, int(turn_id))).fetchone()

    # ---- closed volumes of rlm_digest: immutable rolls of finished work
    def add_volume(self, sid: str, kind: str, first_turn_id: int, last_turn_id: int, text: str,
                    first_message: int = 0, last_message: int = 0, diff: str = "", learned: str = "",
                    changed: list | None = None, closed_by: str = "", reason: str = "", model: str = "") -> int:
        with self.tx() as c:
            num = int(c.execute("SELECT COALESCE(MAX(num),0)+1 FROM volumes WHERE session_id=?", (sid,)).fetchone()[0])
            cur = c.execute(
                "INSERT INTO volumes(session_id, num, kind, first_turn_id, last_turn_id, first_message, last_message, "
                "text, diff, learned, changed, closed_by, reason, model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, num, kind, int(first_turn_id), int(last_turn_id), int(first_message or 0), int(last_message or 0),
                 text or "", diff or "", learned or "", json.dumps(list(changed or []), ensure_ascii=False),
                 closed_by or "", reason or "", model or "", now()))
            return int(cur.lastrowid)

    def volumes(self, sid: str):
        return self.conn.execute("SELECT * FROM volumes WHERE session_id=? ORDER BY num, id", (sid,)).fetchall()

    def volume(self, sid: str, num: int):
        return self.conn.execute("SELECT * FROM volumes WHERE session_id=? AND num=?", (sid, int(num))).fetchone()

    def last_volume(self, sid: str):
        return self.conn.execute("SELECT * FROM volumes WHERE session_id=? ORDER BY num DESC, id DESC LIMIT 1", (sid,)).fetchone()

    # ---- learned text prepared ahead for the next part volume (rlm_digest)
    def add_volume_prep(self, sid: str, human_turn_id: int, upto_turn_id: int, text: str, model: str = "") -> int:
        with self.tx() as c:
            c.execute("DELETE FROM volume_preps WHERE session_id=? AND human_turn_id=?", (sid, int(human_turn_id)))
            cur = c.execute("INSERT INTO volume_preps(session_id, human_turn_id, upto_turn_id, text, model, created_at) "
                             "VALUES (?,?,?,?,?,?)",
                             (sid, int(human_turn_id), int(upto_turn_id), text or "", model or "", now()))
            return int(cur.lastrowid)

    def volume_preps(self, sid: str, human_turn_id: int | None = None):
        if human_turn_id is None:
            return self.conn.execute("SELECT * FROM volume_preps WHERE session_id=? ORDER BY id", (sid,)).fetchall()
        return self.conn.execute("SELECT * FROM volume_preps WHERE session_id=? AND human_turn_id=? ORDER BY id",
                                  (sid, int(human_turn_id))).fetchall()

    def latest_volume_prep(self, sid: str, human_turn_id: int, upto_after: int = 0):
        return self.conn.execute(
            "SELECT * FROM volume_preps WHERE session_id=? AND human_turn_id=? AND upto_turn_id>? "
            "ORDER BY id DESC LIMIT 1", (sid, int(human_turn_id), int(upto_after or 0))).fetchone()

    def delete_volume_preps(self, sid: str, human_turn_id: int | None = None) -> None:
        with self.tx() as c:
            if human_turn_id is None:
                c.execute("DELETE FROM volume_preps WHERE session_id=?", (sid,))
            else:
                c.execute("DELETE FROM volume_preps WHERE session_id=? AND human_turn_id=?", (sid, int(human_turn_id)))

    # ---- thumbnails of pictures shown in answers
    def add_answer_image(self, sid: str, turn_id: int, name: str, rev: str, thumb: bytes,
                          thumb_type: str = "image/webp", size: int = 0) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO answer_images(session_id, turn_id, name, rev, thumb, thumb_type, size, created_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id, turn_id, name) DO UPDATE SET "
                "rev=excluded.rev, thumb=excluded.thumb, thumb_type=excluded.thumb_type, size=excluded.size, "
                "created_at=excluded.created_at",
                (sid, int(turn_id), name, rev or "", sqlite3.Binary(thumb), thumb_type or "image/webp",
                 int(size or 0), now()))
            return int(cur.lastrowid or 0)

    def answer_image(self, sid: str, name: str, rev: str = ""):
        return self.conn.execute(
            "SELECT * FROM answer_images WHERE session_id=? AND name=? "
            "ORDER BY (rev=? AND rev<>'') DESC, id DESC LIMIT 1", (sid, name, rev or "")).fetchone()

    def answer_images(self, sid: str):
        return self.conn.execute("SELECT * FROM answer_images WHERE session_id=? ORDER BY id", (sid,)).fetchall()

    # ---- what the kernel held (the rlm contract)
    def save_kernel_state(self, sid: str, names: list[str]) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO kernel_state(session_id, names, updated_at) VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE SET names=excluded.names, updated_at=excluded.updated_at",
                      (sid, json.dumps(list(names), ensure_ascii=False), now()))

    def kernel_state(self, sid: str) -> list[str]:
        row = self.conn.execute("SELECT names FROM kernel_state WHERE session_id=?", (sid,)).fetchone()
        try:
            return json.loads(row[0]) if row else []
        except ValueError:
            return []

    # ---- tasks / graph / reports
    @staticmethod
    def _new_task(c, sid: str, goal_turn_id: int, goal: str) -> int:
        num = int(c.execute("SELECT COALESCE(MAX(num),0)+1 FROM tasks WHERE session_id=?", (sid,)).fetchone()[0])
        title = (goal.strip().splitlines() or [""])[0][:200]
        cur = c.execute("INSERT INTO tasks(session_id, num, slug, title, goal_turn_id, status, created_at) VALUES (?,?,?,?,?,?,?)",
                        (sid, num, slugify(goal), title, goal_turn_id, "open", now()))
        return int(cur.lastrowid)

    def ensure_tasks(self, sid: str) -> None:
        """Sessions made before 0.1.8 have goal turns but no tasks: give every goal its task."""
        have = {r[0] for r in self.conn.execute("SELECT goal_turn_id FROM tasks WHERE session_id=?", (sid,))}
        goals = self.conn.execute("SELECT id, content FROM turns WHERE session_id=? AND role='goal' ORDER BY id", (sid,)).fetchall()
        missing = [g for g in goals if g["id"] not in have]
        if missing:
            with self.tx() as c:
                for g in missing:
                    self._new_task(c, sid, g["id"], g["content"])

    def tasks(self, sid: str) -> list[sqlite3.Row]:
        self.ensure_tasks(sid)
        return self.conn.execute("SELECT * FROM tasks WHERE session_id=? ORDER BY num", (sid,)).fetchall()

    def task(self, task_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def task_at(self, sid: str, turn_id: int | None = None) -> sqlite3.Row | None:
        """The task a turn belongs to: the newest task whose goal turn is at or before it."""
        self.ensure_tasks(sid)
        if turn_id is None:
            return self.conn.execute("SELECT * FROM tasks WHERE session_id=? ORDER BY num DESC LIMIT 1", (sid,)).fetchone()
        return self.conn.execute("SELECT * FROM tasks WHERE session_id=? AND goal_turn_id<=? ORDER BY num DESC LIMIT 1",
                                 (sid, turn_id)).fetchone()

    def set_task_status(self, task_id: int, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET status=?, closed_at=? WHERE id=?",
                      (status, now() if status == "closed" else None, task_id))

    def set_report_base(self, task_id: int, base: str | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET report_base_sha=? WHERE id=?", (base, task_id))

    def nodes(self, task_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM nodes WHERE task_id=? ORDER BY id", (task_id,)).fetchall()

    def upsert_node(self, task_id: int, key: str, title: str, check_code: str, deps: list[str]) -> None:
        with self.tx() as c:
            c.execute("""INSERT INTO nodes(task_id, key, title, check_code, deps, status, updated_at) VALUES (?,?,?,?,?,'pending',?)
                         ON CONFLICT(task_id, key) DO UPDATE SET title=excluded.title, check_code=excluded.check_code,
                         deps=excluded.deps, status='pending', reason='', updated_at=excluded.updated_at""",
                      (task_id, key, title, check_code, json.dumps(deps), now()))

    def cancel_node(self, task_id: int, key: str, reason: str) -> bool:
        with self.tx() as c:
            cur = c.execute("UPDATE nodes SET status='cancelled', reason=?, updated_at=? WHERE task_id=? AND key=?",
                            (reason, now(), task_id, key))
            return cur.rowcount > 0

    def set_node_result(self, node_id: int, status: str, output: str, step_id: int | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE nodes SET status=?, last_output=?, checked_at_step=?, updated_at=? WHERE id=?",
                      (status, output, step_id, now(), node_id))

    def save_report(self, task_id: int, path: str, content: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO reports(task_id, path, sha, content, created_at) VALUES (?,?,?,?,?)",
                      (task_id, path, sha(content), content, now()))

    def report(self, task_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM reports WHERE task_id=?", (task_id,)).fetchone()

    # ---- usage / budget
    def add_usage(self, sid: str, model: str, prompt: int, completion: int, usd: float, cached: int = 0) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO usage(session_id, model, prompt_tokens, completion_tokens, usd, created_at, cached_tokens) VALUES (?,?,?,?,?,?,?)",
                      (sid, model, prompt, completion, usd, now(), cached))

    def spent(self, model: str) -> float:
        return float(self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM usage WHERE model=?", (model,)).fetchone()[0])

    # ---- contexts
    def save_context(self, assistant_turn_id: int, snapshot: str, budget: int, used: int, max_code_lines: int = 200,
                     browser: bool = False) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO contexts(assistant_turn_id, snapshot, budget_tokens, used_tokens, max_code_lines, browser) VALUES (?,?,?,?,?,?)",
                      (assistant_turn_id, snapshot, budget, used, max_code_lines, int(browser)))

    def context(self, assistant_turn_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM contexts WHERE assistant_turn_id=?", (assistant_turn_id,)).fetchone()

    def dump_session(self, sid: str) -> dict:
        s = self.session(sid)
        tasks = self.tasks(sid) if s else []
        return {"session": dict(s) if s else None,
                "tasks": [dict(t) | {"nodes": [dict(n) for n in self.nodes(t["id"])],
                                     "report": (self.report(t["id"]) or {"path": None})["path"]} for t in tasks],
                "turns": [dict(r) for r in self.turns(sid)],
                "steps": [dict(r) for r in self.steps(sid)]}

    def to_json(self, sid: str) -> str:
        return json.dumps(self.dump_session(sid), ensure_ascii=False, indent=1)
