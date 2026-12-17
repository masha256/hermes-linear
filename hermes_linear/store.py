"""Per-profile SQLite state store for the Linear channel (spec §5.1).

``Store.open(None)`` uses Hermes's ``plugins.plugin_storage.plugin_db("linear")``
(imported lazily so this module stays importable without Hermes). Tests and
tools may pass an explicit path or ``":memory:"``.

Thread safety: the store is used from the asyncio loop thread and from Hermes
tool-hook worker threads. Every public method holds one ``RLock`` and each
mutating method commits before returning (no long-lived transactions).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence

from .constants import DEDUP_TTL_S, MAX_PENDING_ITEMS, TEST_WEBHOOK_PREFIX, USER_CACHE_TTL_S
from .models import ContextItem

SCHEMA_VERSION = 2

Mode = Literal["untouched", "mention", "delegated"]
_MODES = ("untouched", "mention", "delegated")

# The ``sessions`` columns and index, shared by ``_SCHEMA`` and the v1 -> v2 rebuild.
# ``issue_id`` is NULL only for kind ``chat`` (RET-309 §3; enforced in ``record_session``).
_SESSIONS_COLUMNS = """(
    agent_session_id TEXT PRIMARY KEY,
    issue_id         TEXT,
    root_comment_id  TEXT,
    kind             TEXT NOT NULL
                     CHECK (kind IN ('delegation', 'mention', 'comment', 'plugin', 'chat')),
    plugin_created   INTEGER NOT NULL DEFAULT 0,
    created_at       REAL NOT NULL
)"""
_SESSIONS_INDEX = "CREATE INDEX IF NOT EXISTS sessions_root ON sessions(root_comment_id)"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS tickets (
    issue_id    TEXT PRIMARY KEY,
    identifier  TEXT,
    team_id     TEXT,
    project_id  TEXT,
    mode        TEXT NOT NULL DEFAULT 'untouched'
                CHECK (mode IN ('untouched', 'mention', 'delegated')),
    generation  INTEGER NOT NULL DEFAULT 0,
    state_type  TEXT,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_project ON tickets(project_id, mode);

CREATE TABLE IF NOT EXISTS sessions {_SESSIONS_COLUMNS};
{_SESSIONS_INDEX};

CREATE TABLE IF NOT EXISTS turns (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id       TEXT NOT NULL UNIQUE,
    agent_session_id TEXT NOT NULL,
    hermes_chat_id   TEXT NOT NULL,
    thread_id        TEXT,
    status           TEXT NOT NULL DEFAULT 'started',
    created_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_chat ON turns(hermes_chat_id, thread_id, seq);

CREATE TABLE IF NOT EXISTS pending_context (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    field       TEXT NOT NULL,
    old         TEXT,
    new         TEXT,
    actor       TEXT NOT NULL,
    at          TEXT NOT NULL,
    project     TEXT,
    consumed_by TEXT,
    document    TEXT,
    ref         TEXT
);
CREATE INDEX IF NOT EXISTS pending_issue ON pending_context(issue_id, consumed_by, id);

CREATE TABLE IF NOT EXISTS pending_controls (
    request_id           TEXT PRIMARY KEY,
    kind                 TEXT NOT NULL CHECK (kind IN ('approval', 'clarify')),
    agent_session_id     TEXT NOT NULL,
    execution_generation INTEGER NOT NULL,
    choices              TEXT NOT NULL,
    created_at           REAL NOT NULL,
    session_key          TEXT,
    state                TEXT NOT NULL DEFAULT 'live',
    question             TEXT,
    command              TEXT,
    ticket_id            TEXT,
    turn_mid             TEXT,
    authority            TEXT
);
CREATE INDEX IF NOT EXISTS controls_session ON pending_controls(agent_session_id, created_at);

CREATE TABLE IF NOT EXISTS open_tasks (
    issue_id TEXT NOT NULL,
    task_id  TEXT NOT NULL,
    PRIMARY KEY (issue_id, task_id)
);

CREATE TABLE IF NOT EXISTS approval_grants (
    session_key TEXT NOT NULL,
    command     TEXT NOT NULL,
    choice      TEXT NOT NULL,
    actor_id    TEXT NOT NULL,
    turn_mid    TEXT,
    created_at  REAL NOT NULL,
    PRIMARY KEY (session_key, command)
);
CREATE INDEX IF NOT EXISTS grants_turn ON approval_grants(turn_mid);

-- Out-of-scope write approvals (RET-119 spec §2.3): one per (session, call digest).
CREATE TABLE IF NOT EXISTS approval_requests (
    session_key TEXT NOT NULL,
    digest      TEXT NOT NULL,
    tool        TEXT NOT NULL,
    targets     TEXT NOT NULL,  -- JSON list of issue UUIDs
    message     TEXT NOT NULL,
    armed       INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    armed_at    REAL,           -- when armed; NULL when not armed
    PRIMARY KEY (session_key, digest)
);

CREATE TABLE IF NOT EXISTS seen_webhooks (
    webhook_id TEXT PRIMARY KEY,
    at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS seen_at ON seen_webhooks(at);

CREATE TABLE IF NOT EXISTS users (
    user_id    TEXT PRIMARY KEY,
    email      TEXT,
    name       TEXT,
    fetched_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS states (
    state_id TEXT PRIMARY KEY,
    name     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS labels (
    label_id TEXT PRIMARY KEY,
    name     TEXT NOT NULL
);

-- Issues the agent tools created, by the session ticket they were created from (RET-110):
-- part of that ticket's write scope for good, across turns and restarts.
CREATE TABLE IF NOT EXISTS created_issues (
    issue_id       TEXT PRIMARY KEY,
    owner_issue_id TEXT NOT NULL,
    created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS created_owner ON created_issues(owner_issue_id);

-- Documents the agent tools created, by the session ticket they were created from
-- (RET-122 spec §2.2): later edits from that ticket's sessions need no prompt.
CREATE TABLE IF NOT EXISTS created_documents (
    document_id    TEXT PRIMARY KEY,
    owner_issue_id TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS created_documents_owner ON created_documents(owner_issue_id);

-- The adapter's last connect problem, for `hermes linear status` / `test`, which run in
-- another process than the gateway (RET-181). Cleared on a good connect.
CREATE TABLE IF NOT EXISTS plugin_status (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    at    REAL NOT NULL
);

-- Agent sessions that loaded the manage-superpowers skill (RET-308 §1.1): their plan is
-- derived from the ticket, not the todo list. Per agent session, never per ticket.
CREATE TABLE IF NOT EXISTS superpowers_sessions (
    agent_session_id TEXT PRIMARY KEY,
    issue_id         TEXT NOT NULL,
    at               REAL NOT NULL
);

-- Context entries already shown to an issueless chat session (RET-309 §5), by entry key.
CREATE TABLE IF NOT EXISTS chat_context (
    agent_session_id TEXT NOT NULL,
    entry_key        TEXT NOT NULL,
    shown_at         REAL NOT NULL,
    PRIMARY KEY (agent_session_id, entry_key)
);

-- Linear agent guidance per agent session (RET-311 §3.1): ``rules`` is the JSON list of
-- normalised rules (``guidance.normalise``); ``updated_at`` ISO-8601 UTC.
CREATE TABLE IF NOT EXISTS session_guidance (
    agent_session_id TEXT PRIMARY KEY,
    rules            TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
"""

# Approval requests older than this are pruned on ``put_request`` and never taken.
REQUEST_TTL_S = 86_400

# An armed request can be taken only this long after it was armed, so an abandoned
# (timed-out) approval wait cannot leave a usable arm behind. Must exceed Hermes's
# approvals.timeout (default 300 s, tools/approval_context.py:327).
ARMED_WINDOW_S = 3600

# Columns added to ``approval_requests`` after release; migrated in ``Store.__init__``.
_REQUEST_COLUMNS = (("armed_at", "REAL"),)

# Columns added to ``pending_controls`` after release; migrated in ``Store.__init__``.
_CONTROL_COLUMNS = (
    ("state", "TEXT NOT NULL DEFAULT 'live'"),
    ("question", "TEXT"),
    ("command", "TEXT"),
    ("ticket_id", "TEXT"),
    ("turn_mid", "TEXT"),
    ("authority", "TEXT"),  # JSON: an approval's asking-time authority (who may answer)
)

# Columns added to ``pending_context`` after release; migrated in ``Store.__init__``.
_CONTEXT_COLUMNS = (("document", "TEXT"), ("ref", "TEXT"))


# ------------------------------------------------------------------ rows


@dataclass(frozen=True)
class Ticket:
    issue_id: str
    identifier: str | None
    team_id: str | None
    project_id: str | None
    mode: str
    generation: int
    state_type: str | None
    updated_at: float


@dataclass(frozen=True)
class SessionRow:
    agent_session_id: str
    issue_id: str | None  # None only for an issueless ``chat`` session (RET-309)
    root_comment_id: str | None
    kind: str
    plugin_created: bool
    created_at: float


@dataclass(frozen=True)
class TurnRow:
    message_id: str
    agent_session_id: str
    hermes_chat_id: str
    thread_id: str | None
    status: str
    created_at: float


@dataclass(frozen=True)
class ControlRow:
    request_id: str
    kind: str
    agent_session_id: str
    execution_generation: int
    choices: tuple[Any, ...]
    created_at: float
    session_key: str | None = None
    state: str = "live"
    question: str | None = None
    command: str | None = None
    ticket_id: str | None = None
    turn_mid: str | None = None
    authority: dict | None = None  # approval: Hermes's authority entry when it was asked


@dataclass(frozen=True)
class UserRow:
    user_id: str
    email: str | None
    name: str | None
    fetched_at: float


# ----------------------------------------------------------------- store


@dataclass(frozen=True)
class ApprovalRequest:
    session_key: str
    digest: str
    tool: str
    targets: list[str]
    message: str
    armed: bool
    created_at: float


def _request_row(r: sqlite3.Row) -> ApprovalRequest:
    return ApprovalRequest(
        session_key=r["session_key"], digest=r["digest"], tool=r["tool"],
        targets=list(json.loads(r["targets"])), message=r["message"],
        armed=bool(r["armed"]), created_at=r["created_at"])


def _migrate_sessions_v2(conn: sqlite3.Connection) -> None:
    """Schema v1 -> v2 (RET-309 §3): ``sessions`` gains kind ``chat`` and a nullable
    ``issue_id``. SQLite cannot change a CHECK or NOT NULL in place, so the table is rebuilt
    (new table, copy, drop, rename, index) in one transaction. A no-op once the stored DDL
    already accepts ``chat`` (a fresh database, or one migrated before)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone()
    if row is None or "'chat'" in row[0]:
        return
    # A savepoint is a transaction whether or not the connection already has one open.
    conn.execute("SAVEPOINT sessions_v2")
    try:
        conn.execute(f"CREATE TABLE sessions_new {_SESSIONS_COLUMNS}")
        conn.execute("INSERT INTO sessions_new SELECT * FROM sessions")
        conn.execute("DROP TABLE sessions")
        conn.execute("ALTER TABLE sessions_new RENAME TO sessions")
        conn.execute(_SESSIONS_INDEX)
    except BaseException:
        conn.execute("ROLLBACK TO sessions_v2")
        conn.execute("RELEASE sessions_v2")
        raise
    conn.execute("RELEASE sessions_v2")


class Store:
    """Thin, thread-safe wrapper over the plugin's SQLite connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.RLock()
        with self._lock:
            conn.executescript(_SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_controls)")}
            if "session_key" not in cols:  # pre-session_key databases
                conn.execute("ALTER TABLE pending_controls ADD COLUMN session_key TEXT")
            for col, ddl in _CONTROL_COLUMNS:  # pre-pending-question databases
                if col not in cols:
                    conn.execute(f"ALTER TABLE pending_controls ADD COLUMN {col} {ddl}")
            req_cols = {r[1] for r in conn.execute("PRAGMA table_info(approval_requests)")}
            for col, ddl in _REQUEST_COLUMNS:  # pre-armed_at databases
                if col not in req_cols:
                    conn.execute(f"ALTER TABLE approval_requests ADD COLUMN {col} {ddl}")
            ctx_cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_context)")}
            for col, ddl in _CONTEXT_COLUMNS:  # pre-document databases
                if col not in ctx_cols:
                    conn.execute(f"ALTER TABLE pending_context ADD COLUMN {col} {ddl}")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < 2:
                _migrate_sessions_v2(conn)
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    @classmethod
    def open(cls, path: Path | str | None = None) -> "Store":
        if path is None:
            from plugins.plugin_storage import plugin_db  # lazy: Hermes only

            return cls(plugin_db("linear"))
        conn = sqlite3.connect(str(path), check_same_thread=False)
        if str(path) != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return cls(conn)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # internal helpers ----------------------------------------------------

    def _one(self, sql: str, args: Sequence[Any] = ()) -> sqlite3.Row | None:
        cur = self.conn.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(sql, args).fetchone()

    def _all(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(sql, args).fetchall()

    def _write(self, fn):
        with self._lock:
            try:
                result = fn()
                self.conn.commit()
                return result
            except BaseException:
                self.conn.rollback()
                raise

    # tickets -------------------------------------------------------------

    def ticket(self, issue_id: str) -> Ticket | None:
        with self._lock:
            r = self._one("SELECT * FROM tickets WHERE issue_id = ?", (issue_id,))
        return Ticket(**dict(r)) if r else None

    def upsert_ticket(
        self,
        issue_id: str,
        *,
        identifier: str | None = None,
        team_id: str | None = None,
        project_id: str | None = None,
        state_type: str | None = None,
    ) -> Ticket:
        def go() -> None:
            self.conn.execute(
                """
                INSERT INTO tickets (issue_id, identifier, team_id, project_id,
                                     state_type, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue_id) DO UPDATE SET
                    identifier = COALESCE(excluded.identifier, identifier),
                    team_id    = COALESCE(excluded.team_id, team_id),
                    project_id = COALESCE(excluded.project_id, project_id),
                    state_type = COALESCE(excluded.state_type, state_type),
                    updated_at = excluded.updated_at
                """,
                (issue_id, identifier, team_id, project_id, state_type, time.time()),
            )

        with self._lock:
            self._write(go)
            t = self.ticket(issue_id)
        assert t is not None
        return t

    def set_mode(self, issue_id: str, mode: Mode, generation: int | None = None) -> None:
        if mode not in _MODES:
            raise ValueError(f"unknown mode {mode!r}")

        def go() -> None:
            now = time.time()
            self.conn.execute(
                "INSERT OR IGNORE INTO tickets (issue_id, updated_at) VALUES (?, ?)",
                (issue_id, now),
            )
            if generation is not None:
                gen_sql, args = "?", [generation]
            elif mode == "delegated":
                # First delegation of a never-delegated ticket starts at 1.
                gen_sql, args = "CASE WHEN generation < 1 THEN 1 ELSE generation END", []
            else:
                gen_sql, args = "generation", []
            self.conn.execute(
                f"UPDATE tickets SET mode = ?, generation = {gen_sql}, updated_at = ? "
                "WHERE issue_id = ?",
                [mode, *args, now, issue_id],
            )

        self._write(go)

    def clear_project(self, issue_id: str) -> None:
        """Forget the ticket's project (issue moved out of it). No-op if unknown."""
        self._write(lambda: self.conn.execute(
            "UPDATE tickets SET project_id = NULL, updated_at = ? WHERE issue_id = ?",
            (time.time(), issue_id)))

    def delegated_in_project(self, project_id: str) -> list[str]:
        with self._lock:
            rows = self._all(
                "SELECT issue_id FROM tickets WHERE project_id = ? AND mode = 'delegated' "
                "ORDER BY issue_id",
                (project_id,),
            )
        return [r["issue_id"] for r in rows]

    # sessions ------------------------------------------------------------

    def record_session(
        self,
        agent_session_id: str,
        issue_id: str | None,
        root_comment_id: str | None,
        kind: str,
        plugin_created: bool = False,
    ) -> None:
        """Record (or update) one agent session. ``issue_id`` is ``None`` only for kind
        ``chat``, a session with no issue (RET-309 §3); any other kind raises ``ValueError``."""
        if issue_id is None and kind != "chat":
            raise ValueError(f"a {kind!r} session needs an issue")

        def go() -> None:
            self.conn.execute(
                """
                INSERT INTO sessions (agent_session_id, issue_id, root_comment_id, kind,
                                      plugin_created, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_session_id) DO UPDATE SET
                    issue_id        = excluded.issue_id,
                    root_comment_id = COALESCE(excluded.root_comment_id, root_comment_id),
                    kind            = excluded.kind,
                    plugin_created  = MAX(plugin_created, excluded.plugin_created)
                """,
                (agent_session_id, issue_id, root_comment_id, kind,
                 int(bool(plugin_created)), time.time()),
            )

        self._write(go)

    def delete_session(self, agent_session_id: str) -> None:
        """Remove one session row (e.g. a ``pending:<comment>`` placeholder)."""
        def go() -> None:
            self.conn.execute("DELETE FROM sessions WHERE agent_session_id = ?",
                              (agent_session_id,))

        self._write(go)

    @staticmethod
    def _session_row(r: sqlite3.Row | None) -> SessionRow | None:
        if r is None:
            return None
        d = dict(r)
        d["plugin_created"] = bool(d["plugin_created"])
        return SessionRow(**d)

    def session(self, agent_session_id: str) -> SessionRow | None:
        with self._lock:
            r = self._one("SELECT * FROM sessions WHERE agent_session_id = ?",
                          (agent_session_id,))
        return self._session_row(r)

    def session_by_root_comment(self, comment_id: str) -> SessionRow | None:
        with self._lock:
            r = self._one(
                "SELECT * FROM sessions WHERE root_comment_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (comment_id,),
            )
        return self._session_row(r)

    def sessions_for_issue(self, issue_id: str) -> list[SessionRow]:
        with self._lock:
            rows = self._all(
                "SELECT * FROM sessions WHERE issue_id = ? ORDER BY created_at, rowid",
                (issue_id,),
            )
        return [self._session_row(r) for r in rows]  # type: ignore[misc]

    def is_session_root(self, comment_id: str) -> bool:
        return self.session_by_root_comment(comment_id) is not None

    def newest_delegation_session(self, issue_id: str) -> SessionRow | None:
        """The ticket's most recently created ``delegation`` session, if any."""
        with self._lock:
            r = self._one(
                "SELECT * FROM sessions WHERE issue_id = ? AND kind = 'delegation' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (issue_id,),
            )
        return self._session_row(r)

    # superpowers sessions (RET-308 §1.1) ---------------------------------

    def mark_superpowers(self, agent_session_id: str, issue_id: str) -> None:
        """Mark one agent session (idempotent; the first mark's time is kept)."""
        self._write(lambda: self.conn.execute(
            "INSERT OR IGNORE INTO superpowers_sessions (agent_session_id, issue_id, at) "
            "VALUES (?, ?, ?)", (agent_session_id, issue_id, time.time())))

    def is_superpowers(self, agent_session_id: str) -> bool:
        with self._lock:
            r = self._one("SELECT 1 FROM superpowers_sessions WHERE agent_session_id = ?",
                          (agent_session_id,))
        return r is not None

    # chat context (RET-309 §5) -------------------------------------------

    def chat_context_shown(self, agent_session_id: str) -> set[str]:
        """Keys of the context entries already shown to chat session ``agent_session_id``."""
        with self._lock:
            rows = self._all("SELECT entry_key FROM chat_context WHERE agent_session_id = ?",
                             (agent_session_id,))
        return {r["entry_key"] for r in rows}

    def mark_chat_context(self, agent_session_id: str, keys: Iterable[str]) -> None:
        """Mark ``keys`` shown to chat session ``agent_session_id`` (idempotent per key)."""
        now = time.time()
        rows = [(agent_session_id, k, now) for k in keys]
        if rows:
            self._write(lambda: self.conn.executemany(
                "INSERT OR IGNORE INTO chat_context (agent_session_id, entry_key, shown_at) "
                "VALUES (?, ?, ?)", rows))

    # session guidance (RET-311 §3.1) -------------------------------------

    def set_guidance(self, agent_session_id: str, rules: list[dict]) -> None:
        """Replace the guidance rules stored for ``agent_session_id``."""
        updated = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO session_guidance (agent_session_id, rules, updated_at) "
            "VALUES (?, ?, ?)", (agent_session_id, json.dumps(rules), updated)))

    def guidance(self, agent_session_id: str) -> list[dict] | None:
        """The rules stored for ``agent_session_id``; ``None`` if never stored."""
        with self._lock:
            r = self._one("SELECT rules FROM session_guidance WHERE agent_session_id = ?",
                          (agent_session_id,))
        return None if r is None else json.loads(r["rules"])

    # turns ---------------------------------------------------------------

    def record_turn(
        self,
        message_id: str,
        agent_session_id: str,
        chat_id: str,
        thread_id: str | None = None,
    ) -> None:
        def go() -> None:
            self.conn.execute(
                "INSERT OR IGNORE INTO turns (message_id, agent_session_id, hermes_chat_id, "
                "thread_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (message_id, agent_session_id, chat_id, thread_id, time.time()),
            )

        self._write(go)

    @staticmethod
    def _turn_row(r: sqlite3.Row | None) -> TurnRow | None:
        if r is None:
            return None
        d = dict(r)
        d.pop("seq")
        return TurnRow(**d)

    def turn(self, message_id: str) -> TurnRow | None:
        with self._lock:
            r = self._one("SELECT * FROM turns WHERE message_id = ?", (message_id,))
        return self._turn_row(r)

    def latest_turn_for_chat(self, chat_id: str, thread_id: str | None = None) -> TurnRow | None:
        with self._lock:
            r = self._one(
                "SELECT * FROM turns WHERE hermes_chat_id = ? AND thread_id IS ? "
                "ORDER BY seq DESC LIMIT 1",
                (chat_id, thread_id),
            )
        return self._turn_row(r)

    # pending context -----------------------------------------------------

    def add_context(self, items: Sequence[ContextItem]) -> None:
        if not items:
            return

        def go() -> None:
            self.conn.executemany(
                "INSERT INTO pending_context (issue_id, kind, field, old, new, actor, at, "
                "project, document, ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(i.issue_id, i.kind, i.field, i.old, i.new, i.actor, i.at, i.project,
                  i.document, i.ref)
                 for i in items],
            )
            for issue_id in {i.issue_id for i in items}:
                self._enforce_cap(issue_id)

        self._write(go)

    def _pending_count(self, issue_id: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM pending_context WHERE issue_id = ? AND consumed_by IS NULL",
            (issue_id,),
        ).fetchone()[0]

    def _enforce_cap(self, issue_id: str) -> None:
        count = self._pending_count(issue_id)
        if count <= MAX_PENDING_ITEMS:
            return
        # 1) Collapse duplicate (kind, field, project, document) groups, oldest
        #    group first, into one row: earliest ``old``, latest ``new``/actor/at,
        #    latest position. Keeping the group's MAX id is load-bearing for
        #    consume watermarks: see ``pending_context_batch``. Document
        #    comments, replies and mentions never merge (each is its own thread
        #    item); only step 2 drops them.
        groups = self._all(
            "SELECT kind, field, project, document, MIN(id) AS first_id, MAX(id) AS last_id, "
            "COUNT(*) AS n FROM pending_context "
            "WHERE issue_id = ? AND consumed_by IS NULL "
            "AND NOT (kind = 'document' AND field IN ('comment', 'reply', 'mention')) "
            "GROUP BY kind, field, project, document HAVING n > 1 ORDER BY first_id",
            (issue_id,),
        )
        for g in groups:
            if count <= MAX_PENDING_ITEMS:
                break
            first_old = self.conn.execute(
                "SELECT old FROM pending_context WHERE id = ?", (g["first_id"],)
            ).fetchone()[0]
            self.conn.execute(
                "UPDATE pending_context SET old = ? WHERE id = ?", (first_old, g["last_id"])
            )
            self.conn.execute(
                "DELETE FROM pending_context WHERE issue_id = ? AND consumed_by IS NULL "
                "AND kind = ? AND field = ? AND project IS ? AND document IS ? AND id <> ?",
                (issue_id, g["kind"], g["field"], g["project"], g["document"], g["last_id"]),
            )
            count -= g["n"] - 1
        # 2) Still over: drop the oldest.
        if count > MAX_PENDING_ITEMS:
            self.conn.execute(
                "DELETE FROM pending_context WHERE id IN ("
                " SELECT id FROM pending_context WHERE issue_id = ? AND consumed_by IS NULL"
                " ORDER BY id LIMIT ?)",
                (issue_id, count - MAX_PENDING_ITEMS),
            )

    def pending_context(self, issue_id: str) -> list[ContextItem]:
        with self._lock:
            rows = self._all(
                "SELECT issue_id, kind, field, old, new, actor, at, project, document, ref "
                "FROM pending_context WHERE issue_id = ? AND consumed_by IS NULL ORDER BY id",
                (issue_id,),
            )
        return [ContextItem(**dict(r)) for r in rows]

    def pending_context_batch(self, issue_id: str) -> tuple[list[ContextItem], int | None]:
        """Unconsumed items (same order as ``pending_context``) plus a watermark.

        The watermark is the max row id included (None when empty). Pass it to
        ``consume_context(..., up_to_id=watermark)`` once the gateway admits the
        turn (spec §7.5) so items that arrived after rendering stay pending.

        Interaction with the cap merge (``_enforce_cap``): a merged group always
        keeps its MAX id, so newer unrendered content never lands in a row with
        id <= watermark. If a group straddles the watermark, the merged row has
        id > watermark and stays pending (re-shown next turn as one consolidated
        earliest-old -> latest-new line); if the whole group is <= watermark it
        is consumed. Drop-oldest deletes the lowest ids, i.e. rendered rows first.
        """
        with self._lock:
            rows = self._all(
                "SELECT id, issue_id, kind, field, old, new, actor, at, project, document, ref "
                "FROM pending_context WHERE issue_id = ? AND consumed_by IS NULL ORDER BY id",
                (issue_id,),
            )
        items: list[ContextItem] = []
        watermark: int | None = None
        for r in rows:
            d = dict(r)
            watermark = d.pop("id")
            items.append(ContextItem(**d))
        return items, watermark

    def consume_context(
        self, issue_id: str, turn_id: str, up_to_id: int | None = None
    ) -> None:
        """Mark unconsumed rows consumed by ``turn_id``.

        With ``up_to_id`` only rows with id <= ``up_to_id`` are marked (the
        watermark from ``pending_context_batch``). ``None`` marks all unconsumed
        rows (legacy behaviour) — callers holding an empty batch (watermark
        None) should skip consumption rather than pass None.
        """

        def go() -> None:
            if up_to_id is None:
                self.conn.execute(
                    "UPDATE pending_context SET consumed_by = ? "
                    "WHERE issue_id = ? AND consumed_by IS NULL",
                    (turn_id, issue_id),
                )
            else:
                self.conn.execute(
                    "UPDATE pending_context SET consumed_by = ? "
                    "WHERE issue_id = ? AND consumed_by IS NULL AND id <= ?",
                    (turn_id, issue_id, up_to_id),
                )

        self._write(go)

    # pending controls ----------------------------------------------------

    def put_control(
        self,
        request_id: str,
        kind: str,
        agent_session_id: str,
        execution_generation: int,
        choices: Sequence[Any],
        *,
        session_key: str | None = None,
        question: str | None = None,
        command: str | None = None,
        turn_mid: str | None = None,
        authority: dict | None = None,
    ) -> None:
        """``session_key`` is the Hermes gateway session key the request belongs to
        (needed to resolve an approval card, integration notes Q8). ``question`` /
        ``command`` are the clarify text / approval command shown to the user and
        ``turn_mid`` the message id of the asking turn. ``authority`` (approvals) is Hermes's
        entry of who may answer, captured while the approval was still pending in Hermes
        (stored as JSON; checked when a pending approval is answered). Always writes a ``live`` row
        (``ticket_id`` reset); ``mark_control_pending`` flips it after a timeout."""

        def go() -> None:
            self.conn.execute(
                "INSERT OR REPLACE INTO pending_controls (request_id, kind, agent_session_id, "
                "execution_generation, choices, created_at, session_key, state, question, "
                "command, ticket_id, turn_mid, authority) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'live', ?, ?, NULL, ?, ?)",
                (request_id, kind, agent_session_id, execution_generation,
                 json.dumps(list(choices)), time.time(), session_key, question, command,
                 turn_mid, json.dumps(authority, default=str) if authority is not None else None),
            )

        self._write(go)

    def control_for_session(self, agent_session_id: str) -> ControlRow | None:
        with self._lock:
            r = self._one(
                "SELECT * FROM pending_controls WHERE agent_session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (agent_session_id,),
            )
        return self._control_row(r)

    def control(self, request_id: str) -> ControlRow | None:
        """The pending control ``request_id``, or None once answered / dropped."""
        with self._lock:
            r = self._one("SELECT * FROM pending_controls WHERE request_id = ?", (request_id,))
        return self._control_row(r)

    def mark_control_pending(self, request_id: str, ticket_id: str | None) -> bool:
        """Turn a timed-out live control into a stored pending question.

        False when the row is gone (answered / dropped meanwhile)."""

        def go() -> bool:
            cur = self.conn.execute(
                "UPDATE pending_controls SET state = 'pending', ticket_id = ? "
                "WHERE request_id = ?",
                (ticket_id, request_id),
            )
            return cur.rowcount > 0

        return self._write(go)

    def live_controls(self) -> list[ControlRow]:
        with self._lock:
            rows = self._all(
                "SELECT * FROM pending_controls WHERE state = 'live' "
                "ORDER BY created_at, rowid")
        return [self._control_row(r) for r in rows]  # type: ignore[misc]

    def controls_for_session_key(self, session_key: str) -> list[ControlRow]:
        """All controls (any state) for a gateway session key, newest first."""
        with self._lock:
            rows = self._all(
                "SELECT * FROM pending_controls WHERE session_key = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (session_key,))
        return [self._control_row(r) for r in rows]  # type: ignore[misc]

    def controls_for_issue(self, issue_id: str) -> list[ControlRow]:
        """All controls (any state) whose agent session belongs to ``issue_id``,
        newest first."""
        with self._lock:
            rows = self._all(
                "SELECT c.* FROM pending_controls c "
                "JOIN sessions s ON s.agent_session_id = c.agent_session_id "
                "WHERE s.issue_id = ? ORDER BY c.created_at DESC, c.rowid DESC",
                (issue_id,))
        return [self._control_row(r) for r in rows]  # type: ignore[misc]

    def controls_for_session(self, agent_session_id: str) -> list[ControlRow]:
        """All controls (any state) of one agent session, newest first (a chat's, RET-309)."""
        with self._lock:
            rows = self._all(
                "SELECT * FROM pending_controls WHERE agent_session_id = ? "
                "ORDER BY created_at DESC, rowid DESC", (agent_session_id,))
        return [self._control_row(r) for r in rows]  # type: ignore[misc]

    @staticmethod
    def _control_row(r: sqlite3.Row | None) -> ControlRow | None:
        if r is None:
            return None
        d = dict(r)
        d["choices"] = tuple(json.loads(d["choices"]))
        d["authority"] = json.loads(d["authority"]) if d.get("authority") else None
        return ControlRow(**d)

    def drop_control(self, request_id: str) -> None:
        self._write(lambda: self.conn.execute(
            "DELETE FROM pending_controls WHERE request_id = ?", (request_id,)))

    # open tasks ----------------------------------------------------------

    def set_open_task(self, issue_id: str, task_id: str, open: bool) -> None:
        """Mark ``task_id`` open (or closed) for the session ticket ``issue_id``.
        Idempotent either way."""
        if open:
            sql = "INSERT OR IGNORE INTO open_tasks (issue_id, task_id) VALUES (?, ?)"
        else:
            sql = "DELETE FROM open_tasks WHERE issue_id = ? AND task_id = ?"
        self._write(lambda: self.conn.execute(sql, (issue_id, task_id)))

    def open_tasks(self, issue_id: str) -> list[str]:
        with self._lock:
            rows = self._all(
                "SELECT task_id FROM open_tasks WHERE issue_id = ? ORDER BY rowid",
                (issue_id,))
        return [r["task_id"] for r in rows]

    # approval grants -----------------------------------------------------

    def put_grant(
        self, session_key: str, command: str, choice: str, actor_id: str, turn_mid: str
    ) -> None:
        """Store a one-use approval for ``command`` in ``session_key`` (replaces any
        earlier grant). ``turn_mid`` is the answer turn's message id."""
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO approval_grants (session_key, command, choice, "
            "actor_id, turn_mid, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (session_key, command, choice, actor_id, turn_mid, time.time())))

    def take_grant(
        self, session_key: str, command: str, offered: Sequence[str] | None = None
    ) -> tuple[str, str] | None:
        """Consume the grant: ``(choice, actor_id)`` and delete it, or None. With
        ``offered``, a grant whose choice is not among them is left in place (None)."""

        def go() -> tuple[str, str] | None:
            r = self._one(
                "SELECT choice, actor_id FROM approval_grants "
                "WHERE session_key = ? AND command = ?",
                (session_key, command))
            if r is None or (offered is not None and r["choice"] not in offered):
                return None
            self.conn.execute(
                "DELETE FROM approval_grants WHERE session_key = ? AND command = ?",
                (session_key, command))
            return (r["choice"], r["actor_id"])

        return self._write(go)

    def drop_all_grants(self) -> None:
        """Delete every grant (restart sweep: a grant never outlives its gateway process)."""
        self._write(lambda: self.conn.execute("DELETE FROM approval_grants"))

    def drop_grants_for_turn(self, turn_mid: str) -> None:
        self._write(lambda: self.conn.execute(
            "DELETE FROM approval_grants WHERE turn_mid = ?", (turn_mid,)))

    # approval requests (out-of-scope writes) -----------------------------

    _REQUEST_COLS = "session_key, digest, tool, targets, message, armed, created_at"

    def put_request(
        self, session_key: str, digest: str, tool: str, targets: list[str], message: str
    ) -> None:
        """Store the approval request for ``(session_key, digest)``, replacing (and so
        disarming) any earlier one; prunes requests older than ``REQUEST_TTL_S``."""

        def go() -> None:
            now = time.time()
            self.conn.execute(
                "DELETE FROM approval_requests WHERE created_at < ?", (now - REQUEST_TTL_S,))
            self.conn.execute(
                "INSERT OR REPLACE INTO approval_requests (session_key, digest, tool, "
                "targets, message, armed, created_at, armed_at) VALUES (?, ?, ?, ?, ?, 0, ?, NULL)",
                (session_key, digest, tool, json.dumps(list(targets)), message, now))

        self._write(go)

    def request(self, session_key: str, digest: str) -> ApprovalRequest | None:
        with self._lock:
            r = self._one(
                f"SELECT {self._REQUEST_COLS} FROM approval_requests "
                "WHERE session_key = ? AND digest = ?", (session_key, digest))
        return _request_row(r) if r is not None else None

    def arm_request(self, session_key: str, digest: str) -> ApprovalRequest | None:
        """Mark the request armed (a human is being asked) as of now and return it, or None."""

        def go() -> ApprovalRequest | None:
            cur = self.conn.execute(
                "UPDATE approval_requests SET armed = 1, armed_at = ? "
                "WHERE session_key = ? AND digest = ?", (time.time(), session_key, digest))
            if cur.rowcount == 0:
                return None
            r = self._one(
                f"SELECT {self._REQUEST_COLS} FROM approval_requests "
                "WHERE session_key = ? AND digest = ?", (session_key, digest))
            return _request_row(r) if r is not None else None

        return self._write(go)

    def take_armed_request(self, session_key: str, digest: str) -> ApprovalRequest | None:
        """Consume an armed request: return it and delete it in one operation, or None
        (no request, not armed, armed more than ``ARMED_WINDOW_S`` ago, or older than
        ``REQUEST_TTL_S``; a request not taken is left in place)."""

        def go() -> ApprovalRequest | None:
            now = time.time()
            r = self._one(
                f"SELECT {self._REQUEST_COLS} FROM approval_requests "
                "WHERE session_key = ? AND digest = ? AND armed = 1 AND armed_at >= ? "
                "AND created_at >= ?",
                (session_key, digest, now - ARMED_WINDOW_S, now - REQUEST_TTL_S))
            if r is None:
                return None
            self.conn.execute(
                "DELETE FROM approval_requests WHERE session_key = ? AND digest = ?",
                (session_key, digest))
            return _request_row(r)

        return self._write(go)

    def disarm_request(self, session_key: str, digest: str) -> None:
        self._write(lambda: self.conn.execute(
            "UPDATE approval_requests SET armed = 0, armed_at = NULL "
            "WHERE session_key = ? AND digest = ?",
            (session_key, digest)))

    def drop_all_requests(self) -> None:
        """Delete every approval request (restart sweep, alongside ``drop_all_grants``)."""
        self._write(lambda: self.conn.execute("DELETE FROM approval_requests"))

    # name caches ---------------------------------------------------------

    def record_created(self, owner_issue_id: str, issue_id: str) -> None:
        """Record ``issue_id`` (a UUID) as created from session ticket ``owner_issue_id``."""
        self._write(lambda: self.conn.execute(
            "INSERT OR IGNORE INTO created_issues(issue_id, owner_issue_id, created_at) "
            "VALUES (?, ?, ?)", (issue_id, owner_issue_id, time.time())))

    def created_by(self, owner_issue_id: str) -> set[str]:
        """UUIDs of the issues the agent tools created from session ticket ``owner_issue_id``."""
        rows = self._all("SELECT issue_id FROM created_issues WHERE owner_issue_id = ?",
                         (owner_issue_id,))
        return {r["issue_id"] for r in rows}

    def record_document(self, owner_issue_id: str, document_id: str) -> None:
        """Record ``document_id`` (a UUID) as created from session ticket ``owner_issue_id``;
        a document already recorded keeps its first owner."""
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._write(lambda: self.conn.execute(
            "INSERT OR IGNORE INTO created_documents(document_id, owner_issue_id, created_at) "
            "VALUES (?, ?, ?)", (document_id, owner_issue_id, created)))

    def documents_by(self, owner_issue_id: str) -> set[str]:
        """UUIDs of the documents the agent tools created from session ticket ``owner_issue_id``."""
        rows = self._all(
            "SELECT document_id FROM created_documents WHERE owner_issue_id = ?",
            (owner_issue_id,))
        return {r["document_id"] for r in rows}

    def document_owner(self, document_id: str) -> str | None:
        """The session ticket the agent tools created ``document_id`` from, if any."""
        with self._lock:
            r = self._one(
                "SELECT owner_issue_id FROM created_documents WHERE document_id = ?",
                (document_id,))
        return r["owner_issue_id"] if r else None

    def cache_state(self, state_id: str, name: str) -> None:
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO states (state_id, name) VALUES (?, ?)", (state_id, name)))

    def state_name(self, state_id: str) -> str | None:
        with self._lock:
            r = self._one("SELECT name FROM states WHERE state_id = ?", (state_id,))
        return r["name"] if r else None

    def cache_label(self, label_id: str, name: str) -> None:
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO labels (label_id, name) VALUES (?, ?)", (label_id, name)))

    def label_name(self, label_id: str) -> str | None:
        with self._lock:
            r = self._one("SELECT name FROM labels WHERE label_id = ?", (label_id,))
        return r["name"] if r else None

    # webhook dedup -------------------------------------------------------

    def seen_webhook(self, webhook_id: str, now: float) -> bool:
        """Record ``webhook_id``; True if it was already seen within ``DEDUP_TTL_S``."""

        def go() -> bool:
            cutoff = now - DEDUP_TTL_S
            self.conn.execute("DELETE FROM seen_webhooks WHERE at < ?", (cutoff,))
            hit = self.conn.execute(
                "SELECT 1 FROM seen_webhooks WHERE webhook_id = ?", (webhook_id,)
            ).fetchone()
            if hit:
                return True
            self.conn.execute(
                "INSERT INTO seen_webhooks (webhook_id, at) VALUES (?, ?)", (webhook_id, now)
            )
            return False

        return self._write(go)

    def last_event_at(self) -> float | None:
        """Receive time of the newest webhook still in the dedup window (``hermes linear status``)."""
        with self._lock:
            r = self.conn.execute("SELECT MAX(at) FROM seen_webhooks").fetchone()
        return None if r is None or r[0] is None else float(r[0])

    def last_real_event_at(self) -> float | None:
        """Like ``last_event_at`` but ignoring ``hermes linear test`` probes: the newest
        webhook Linear itself delivered."""
        with self._lock:
            r = self.conn.execute(
                "SELECT MAX(at) FROM seen_webhooks WHERE substr(webhook_id, 1, ?) != ?",
                (len(TEST_WEBHOOK_PREFIX), TEST_WEBHOOK_PREFIX)).fetchone()
        return None if r is None or r[0] is None else float(r[0])

    # plugin status -------------------------------------------------------

    def set_plugin_status(self, key: str, value: str, now: float) -> None:
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO plugin_status (key, value, at) VALUES (?, ?, ?)",
            (key, value, now)))

    def clear_plugin_status(self, key: str) -> None:
        self._write(lambda: self.conn.execute("DELETE FROM plugin_status WHERE key = ?", (key,)))

    def plugin_status(self, key: str) -> tuple[str, float] | None:
        with self._lock:
            r = self.conn.execute(
                "SELECT value, at FROM plugin_status WHERE key = ?", (key,)).fetchone()
        return None if r is None else (str(r[0]), float(r[1]))

    # users ---------------------------------------------------------------

    def cached_user(self, user_id: str, now: float) -> UserRow | None:
        with self._lock:
            r = self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))
        if r is None or now - r["fetched_at"] > USER_CACHE_TTL_S:
            return None
        return UserRow(**dict(r))

    def put_user(self, user_id: str, email: str | None, name: str | None, now: float) -> None:
        self._write(lambda: self.conn.execute(
            "INSERT OR REPLACE INTO users (user_id, email, name, fetched_at) VALUES (?, ?, ?, ?)",
            (user_id, email, name, now)))


__all__ = ["ApprovalRequest", "ControlRow", "SessionRow", "Store", "Ticket", "TurnRow", "UserRow"]
