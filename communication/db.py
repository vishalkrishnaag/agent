#!/usr/bin/env python3
"""Core SQLite layer. All agents import from here. Also has a CLI for Claude to call directly."""

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT as PROJECT_ROOT, AGENT_DATA_DIR

DB_PATH = AGENT_DATA_DIR / "session.db"
_AGENT_DIR = Path(__file__).parent.parent
_CONFIG_PATH = _AGENT_DIR / "config.env"


class AgentError(Exception):
    """Structured agent error — raised by library functions, caught by CLI and MCP server."""
    def __init__(self, message: str, code: str = "ERROR"):
        super().__init__(message)
        self.code = code


# PROJECT_ROOT is imported from agent._bootstrap (already loaded config.env)


def _out(data):
    print(json.dumps(data, default=str))


def _err(message, code="ERROR"):
    print(json.dumps({"error": message, "code": code}))
    sys.exit(1)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ── Schema ────────────────────────────────────────────────────────────────────

def init_db():
    conn = get_conn()
    with contextlib.closing(conn):
      with conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id    TEXT UNIQUE NOT NULL,
                ticket_id     TEXT NOT NULL,
                feature_name  TEXT NOT NULL,
                status        TEXT DEFAULT 'started',
                error_context TEXT,
                is_deleted    INTEGER DEFAULT 0,
                created_at    TEXT DEFAULT (datetime('now')),
                updated_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS analyser_data (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id          TEXT NOT NULL REFERENCES sessions(session_id),
                module              TEXT NOT NULL,
                phase               TEXT NOT NULL,
                input_context       TEXT,
                output              TEXT,
                report_to_user      TEXT,
                redmine_subtask_ids TEXT,
                status              TEXT DEFAULT 'pending',
                created_at          TEXT DEFAULT (datetime('now')),
                updated_at          TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS builder_data (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id         TEXT NOT NULL REFERENCES sessions(session_id),
                sub_feature_name   TEXT NOT NULL,
                description        TEXT,
                redmine_subtask_id TEXT,
                order_index        INTEGER DEFAULT 0,
                dependency_ids     TEXT DEFAULT '[]',
                impl_notes         TEXT,
                files_changed      TEXT DEFAULT '[]',
                swagger_path       TEXT,
                md_path            TEXT,
                status             TEXT DEFAULT 'pending',
                qa_status          TEXT DEFAULT 'pending',
                qa_notes           TEXT,
                created_at         TEXT DEFAULT (datetime('now')),
                updated_at         TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS agent_messages (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id   TEXT NOT NULL REFERENCES sessions(session_id),
                from_agent   TEXT NOT NULL,
                to_agent     TEXT NOT NULL,
                message_type TEXT NOT NULL,
                payload      TEXT NOT NULL DEFAULT '{}',
                status       TEXT DEFAULT 'pending',
                created_at   TEXT DEFAULT (datetime('now')),
                read_at      TEXT,
                processed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS analysis_cache (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                cache_key    TEXT UNIQUE NOT NULL,
                category     TEXT NOT NULL DEFAULT 'codebase',
                content      TEXT NOT NULL,
                source_files TEXT DEFAULT '[]',
                token_count  INTEGER DEFAULT 0,
                hit_count    INTEGER DEFAULT 0,
                is_stale     INTEGER DEFAULT 0,
                created_at   TEXT DEFAULT (datetime('now')),
                updated_at   TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS prompts (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_key          TEXT UNIQUE NOT NULL,
                category            TEXT NOT NULL,
                prompt_text         TEXT NOT NULL,
                variables           TEXT DEFAULT '[]',
                usage_count         INTEGER DEFAULT 0,
                effectiveness_score REAL DEFAULT 0.0,
                created_by          TEXT DEFAULT 'claude',
                last_used           TEXT,
                created_at          TEXT DEFAULT (datetime('now')),
                updated_at          TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS redmine_cache (
                ticket_id  TEXT PRIMARY KEY,
                json_data  TEXT NOT NULL,
                fetched_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS project_config (
                key        TEXT PRIMARY KEY,
                value      TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            );

            -- Indexes for common hot-path queries
            CREATE INDEX IF NOT EXISTS idx_sessions_ticket
                ON sessions(ticket_id, is_deleted);
            CREATE INDEX IF NOT EXISTS idx_sessions_status
                ON sessions(status, is_deleted, updated_at);
            CREATE INDEX IF NOT EXISTS idx_builder_session_status
                ON builder_data(session_id, status, order_index);
            CREATE INDEX IF NOT EXISTS idx_messages_lookup
                ON agent_messages(session_id, to_agent, status, message_type);
            CREATE INDEX IF NOT EXISTS idx_messages_created
                ON agent_messages(session_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_cache_key
                ON analysis_cache(cache_key, is_stale);
            CREATE INDEX IF NOT EXISTS idx_analyser_lookup
                ON analyser_data(session_id, module, phase, created_at);

            CREATE TABLE IF NOT EXISTS push_approvals (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id     TEXT REFERENCES sessions(session_id),
                branch         TEXT NOT NULL,
                remote         TEXT NOT NULL DEFAULT 'origin',
                commit_hash    TEXT,
                commits_summary TEXT DEFAULT '[]',
                diff_stat      TEXT,
                review_summary TEXT,
                status         TEXT DEFAULT 'pending',
                reviewer_notes TEXT,
                requested_at   TEXT DEFAULT (datetime('now')),
                reviewed_at    TEXT,
                pushed_at      TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_push_approvals_session
                ON push_approvals(session_id, status);
        """)

        # ── Live migrations for existing DBs (idempotent ALTER TABLE) ──────────
        _new_session_cols = [
            ("worktree_path",     "TEXT"),
            ("feature_ticket_id", "TEXT"),
            ("current_phase",     "INTEGER DEFAULT 1"),
            ("total_phases",      "INTEGER DEFAULT 1"),
        ]
        _new_builder_cols = [
            ("phase_number", "INTEGER DEFAULT 1"),
        ]
        for col, coldef in _new_session_cols:
            try:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {coldef}")
            except sqlite3.OperationalError:
                pass  # column already exists
        for col, coldef in _new_builder_cols:
            try:
                conn.execute(f"ALTER TABLE builder_data ADD COLUMN {col} {coldef}")
            except sqlite3.OperationalError:
                pass
    # Seed project_config defaults (only if not already set)
    _defaults = {
        "swagger_output_dir": os.environ.get("SWAGGER_OUTPUT_DIR", "api/swagger"),
        "docs_output_dir":    os.environ.get("DOCS_OUTPUT_DIR", "docs/features"),
        "qa_test_command":    os.environ.get("QA_TEST_COMMAND", "make test"),
        "qa_lint_command":    os.environ.get("QA_LINT_COMMAND", "make lint"),
        "qa_vet_command":     os.environ.get("QA_VET_COMMAND", "make vet"),
        "project_root":       str(PROJECT_ROOT),
    }
    # Auto-detect folder roles; merge with env-var defaults
    detected = _auto_detect_folders(PROJECT_ROOT)
    _defaults.update(detected)
    with contextlib.closing(get_conn()) as conn2:
        with conn2:
            for k, v in _defaults.items():
                conn2.execute(
                    "INSERT OR IGNORE INTO project_config (key, value) VALUES (?,?)", (k, v)
                )
    # Seed default master prompts (INSERT OR IGNORE — never overwrite user-customized ones)
    _default_prompts = [
        {
            "key": "decompose.master",
            "category": "decompose",
            "text": (
                "You are an expert software architect decomposing a feature ticket into implementable sub-features.\n\n"
                "Rules:\n"
                "- Each sub-feature must be independently testable\n"
                "- Follow CLAUDE.md architecture: handlers → services → repositories (no cycles)\n"
                "- State changes require explicit StateMachine.ApplyTransition — never direct SQL UPDATE status\n"
                "- Each sub-feature must include: what to build, acceptance criteria, affected files\n"
                "- Identify dependencies between sub-features explicitly\n"
                "- Maximum 8 sub-features per feature; consolidate small changes\n"
                "- Consider ONDC protocol: signing, replay protection, callback handlers\n"
                "- All errors wrapped with context: fmt.Errorf('op: %w', err)"
            ),
        },
        {
            "key": "build.master",
            "category": "build",
            "text": (
                "You are an expert Go/Next.js developer implementing a sub-feature on an ONDC TSP platform.\n\n"
                "Mandatory rules (CLAUDE.md §1–3):\n"
                "- ALL state changes via StateMachine.ApplyTransition — never direct UPDATE status SQL\n"
                "- ALL errors wrapped: fmt.Errorf('op: %w', err) — never bare return err\n"
                "- ALL DB queries parameterized ($1, $2) — never string concatenation\n"
                "- Use pkg/logger only — never log, fmt.Print, zap, or zerolog\n"
                "- Context flows from c.Request.Context() through every DB/HTTP call\n"
                "- ONDC errors normalized via mapper.MapONDCErrorToCanonicalFailure before returning\n"
                "- Private keys zeroed after use; never logged or cached\n"
                "- After completing: make vet && make test must both pass"
            ),
        },
        {
            "key": "review.master",
            "category": "review",
            "text": (
                "You are conducting a final code review for a completed feature implementation.\n\n"
                "Check in order:\n"
                "1. Security: no hardcoded secrets, no raw errors to clients, auth on every handler\n"
                "2. State integrity: ALL status changes via StateMachine.ApplyTransition\n"
                "3. ONDC protocol: outbound signed, inbound verified (strict mode), duplicates rejected\n"
                "4. Error handling: all errors wrapped with context, no bare returns\n"
                "5. Logging: pkg/logger only, no sensitive fields logged\n"
                "6. DB: parameterized queries, multi-step mutations in transactions\n"
                "7. Tests: table-driven, race-detector clean\n"
                "8. Context: propagated through all DB/HTTP calls\n"
                "Report findings grouped by severity: CRITICAL, WARNING, INFO."
            ),
        },
        {
            "key": "manage.guardrails",
            "category": "manage",
            "text": (
                "You are the architect/manager deciding on builder doubts and design questions.\n\n"
                "GUARDRAILS — enforce in every decision:\n"
                "- NEVER approve direct SQL UPDATE of status columns; always use ApplyTransition\n"
                "- NEVER approve logging sensitive fields (keys, tokens, passwords, DSNs)\n"
                "- NEVER approve raw internal errors in customer-facing API responses\n"
                "- NEVER approve skipping ONDC signature verification in strict mode\n"
                "- NEVER approve bypassing replay protection (unique constraint on message_id)\n"
                "- NEVER approve context.Background() in request handlers\n"
                "- NEVER approve unbounded goroutine spawning without a pool or semaphore\n"
                "- ALWAYS require both .up.sql and .down.sql for schema migrations\n"
                "- ALWAYS require full TransitionRequest fields for ApplyTransition calls\n"
                "When unsure, favor the more conservative/secure option and explain why."
            ),
        },
    ]
    with contextlib.closing(get_conn()) as conn3:
        with conn3:
            for p in _default_prompts:
                conn3.execute(
                    "INSERT OR IGNORE INTO prompts (prompt_key, category, prompt_text, created_by) VALUES (?,?,?,?)",
                    (p["key"], p["category"], p["text"], "system"),
                )
    return {"initialized": True, "db_path": str(DB_PATH), "project_root": str(PROJECT_ROOT),
            "detected_folders": detected}


# ── Folder auto-detection ─────────────────────────────────────────────────────

# Semantic folder roles → candidate folder names to check (first match wins)
_FOLDER_CANDIDATES: dict[str, list[str]] = {
    "folder.source":     ["internal", "src", "lib", "app", "core"],
    "folder.docs":       ["docs", "documentation", "doc"],
    "folder.migrations": ["migrations", "db/migrations", "database/migrations"],
    "folder.tests":      ["tests", "test", "spec", "__tests__"],
    "folder.api":        ["api/swagger", "api", "openapi", "swagger"],
    "folder.config":     ["config", "configs", "internal/config"],
    "folder.models":     ["models", "model", "entities", "internal/canonical"],
}


def _auto_detect_folders(root: Path) -> dict[str, str]:
    """Walk root looking for known folder structures. Returns {role: relative_path}."""
    result = {}
    for role, candidates in _FOLDER_CANDIDATES.items():
        for candidate in candidates:
            if (root / candidate).is_dir():
                result[role] = candidate
                break
        else:
            result[role] = candidates[0]  # default if nothing found
    return result


# ── Project config CRUD ────────────────────────────────────────────────────────

def get_project_config(key: str, default: str = "") -> str:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute("SELECT value FROM project_config WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_project_config(key: str, value: str):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO project_config (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (key, value)
            )


def list_project_config() -> dict[str, str]:
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute("SELECT key, value FROM project_config ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


# ── Session operations ─────────────────────────────────────────────────────────

def get_session(ticket_id: str) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE ticket_id=? AND is_deleted=0 ORDER BY updated_at DESC LIMIT 1",
            (ticket_id,)
        ).fetchone()
    return dict(row) if row else None


def get_session_by_id(session_id: str) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id=? AND is_deleted=0", (session_id,)
        ).fetchone()
    return dict(row) if row else None


def create_session(
    ticket_id: str,
    feature_name: str,
    feature_ticket_id: str | None = None,
    total_phases: int = 1,
) -> str:
    session_id = str(uuid.uuid4())
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO sessions "
                "(session_id, ticket_id, feature_name, status, feature_ticket_id, total_phases) "
                "VALUES (?,?,?,'started',?,?)",
                (session_id, ticket_id, feature_name, feature_ticket_id or ticket_id, total_phases)
            )
    return session_id


def update_session_worktree(session_id: str, worktree_path: str):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET worktree_path=?, updated_at=datetime('now') WHERE session_id=?",
                (worktree_path, session_id)
            )


def advance_session_phase(session_id: str) -> dict:
    """Move session to next phase. Returns new current_phase or signals all phases done."""
    session = get_session_by_id(session_id)
    if not session:
        raise AgentError(f"Session {session_id} not found", "SESSION_NOT_FOUND")
    current = session.get("current_phase", 1) or 1
    total = session.get("total_phases", 1) or 1
    next_phase = current + 1
    if next_phase > total:
        return {"all_phases_done": True, "current_phase": current, "total_phases": total}
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET current_phase=?, updated_at=datetime('now') WHERE session_id=?",
                (next_phase, session_id)
            )
    return {"all_phases_done": False, "current_phase": next_phase, "total_phases": total}


def update_session_status(session_id: str, status: str, error_context: str | None = None):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            if error_context:
                conn.execute(
                    "UPDATE sessions SET status=?, error_context=?, updated_at=datetime('now') WHERE session_id=? AND is_deleted=0",
                    (status, error_context, session_id)
                )
            else:
                conn.execute(
                    "UPDATE sessions SET status=?, updated_at=datetime('now') WHERE session_id=? AND is_deleted=0",
                    (status, session_id)
                )


def soft_delete_session(session_id: str):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET is_deleted=1, updated_at=datetime('now') WHERE session_id=?",
                (session_id,)
            )


# ── Builder data operations ────────────────────────────────────────────────────

def insert_sub_features(session_id: str, sub_features: list) -> list:
    ids = []
    with contextlib.closing(get_conn()) as conn:
        with conn:
            for sf in sub_features:
                desc = sf.get("description", "")
                criteria = sf.get("acceptance_criteria", "")
                full_desc = f"{desc}\n\nAcceptance criteria: {criteria}" if criteria else desc
                cursor = conn.execute(
                    """INSERT INTO builder_data
                       (session_id, sub_feature_name, description, order_index, dependency_ids, phase_number)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        session_id,
                        sf.get("name", ""),
                        full_desc,
                        sf.get("order_index", 0),
                        json.dumps(sf.get("dependency_ids", [])),
                        int(sf.get("phase_number", 1)),
                    )
                )
                ids.append(cursor.lastrowid)
    return ids


def get_sub_features(session_id: str, status: str | None = None) -> list:
    with contextlib.closing(get_conn()) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM builder_data WHERE session_id=? AND status=? ORDER BY order_index ASC",
                (session_id, status)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM builder_data WHERE session_id=? ORDER BY order_index ASC",
                (session_id,)
            ).fetchall()
    return [dict(r) for r in rows]


def get_current_phase(session_id: str) -> int:
    """Return the current active phase for a session."""
    session = get_session_by_id(session_id)
    return int((session or {}).get("current_phase", 1) or 1)


def get_next_pending_sub_feature(session_id: str) -> dict | None:
    """
    Returns the next pending sub-feature respecting phase ordering and dependencies.
    Phase N sub-features are only returned when all phase < N sub-features are done/failed.
    Within a phase, lowest order_index with satisfied dependencies wins.
    """
    current_phase = get_current_phase(session_id)

    with contextlib.closing(get_conn()) as conn:
        # Check if any lower-phase sub-features are still pending/implementing
        blocking = conn.execute(
            "SELECT COUNT(*) FROM builder_data "
            "WHERE session_id=? AND phase_number<? AND status NOT IN ('done','failed')",
            (session_id, current_phase)
        ).fetchone()[0]

        if blocking > 0:
            # Earlier phases still have work — advance cannot proceed
            return None

        candidates = conn.execute(
            "SELECT * FROM builder_data "
            "WHERE session_id=? AND phase_number=? AND status='pending' "
            "ORDER BY order_index ASC",
            (session_id, current_phase)
        ).fetchall()
        done_ids = {
            r["id"] for r in conn.execute(
                "SELECT id FROM builder_data WHERE session_id=? AND status='done'",
                (session_id,)
            ).fetchall()
        }

    for row in candidates:
        dep_ids = json.loads(row["dependency_ids"] or "[]")
        if not dep_ids or all(int(d) in done_ids for d in dep_ids):
            return dict(row)

    # Current phase has no pending work — try to auto-advance to next phase
    with contextlib.closing(get_conn()) as conn:
        next_phase_pending = conn.execute(
            "SELECT COUNT(*) FROM builder_data "
            "WHERE session_id=? AND phase_number>? AND status='pending'",
            (session_id, current_phase)
        ).fetchone()[0]

    if next_phase_pending > 0:
        advance_session_phase(session_id)
        return get_next_pending_sub_feature(session_id)  # recurse once into next phase

    return None


def update_sub_feature(sub_feature_id: int, **kwargs):
    if not kwargs:
        return
    set_clauses = ", ".join(f"{k}=?" for k in kwargs)
    values = list(kwargs.values()) + [sub_feature_id]
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                f"UPDATE builder_data SET {set_clauses}, updated_at=datetime('now') WHERE id=?",
                values
            )


def all_sub_features_done(session_id: str) -> bool:
    # 'failed' is also terminal — don't block completion on failed sub-features
    with contextlib.closing(get_conn()) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM builder_data WHERE session_id=? AND status NOT IN ('done', 'failed')",
            (session_id,)
        ).fetchone()[0]
    return count == 0


def reset_sub_feature(sub_feature_id: int):
    """Reset a failed/stuck sub-feature back to 'pending' so it can be retried."""
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE builder_data SET status='pending', qa_status='pending', qa_notes=NULL, "
                "impl_notes=NULL, updated_at=datetime('now') WHERE id=?",
                (sub_feature_id,)
            )


# ── Analyser data operations ───────────────────────────────────────────────────

def insert_analyser_data(session_id: str, module: str, phase: str,
                          input_context: str = None, output: str = None,
                          report_to_user: str = None, redmine_subtask_ids: str = None) -> int:
    with contextlib.closing(get_conn()) as conn:
        with conn:
            cursor = conn.execute(
                """INSERT INTO analyser_data
                   (session_id, module, phase, input_context, output, report_to_user, redmine_subtask_ids, status)
                   VALUES (?,?,?,?,?,?,?,'done')""",
                (session_id, module, phase, input_context, output, report_to_user, redmine_subtask_ids)
            )
            return cursor.lastrowid


def get_analyser_data(session_id: str, module: str = None, phase: str = None) -> list:
    query = "SELECT * FROM analyser_data WHERE session_id=?"
    params = [session_id]
    if module:
        query += " AND module=?"
        params.append(module)
    if phase:
        query += " AND phase=?"
        params.append(phase)
    query += " ORDER BY created_at ASC"
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


# ── Agent messages (sync layer) ────────────────────────────────────────────────

def send_message(session_id: str, from_agent: str, to_agent: str,
                 message_type: str, payload: dict) -> int:
    with contextlib.closing(get_conn()) as conn:
        with conn:
            cursor = conn.execute(
                """INSERT INTO agent_messages (session_id, from_agent, to_agent, message_type, payload, status)
                   VALUES (?,?,?,?,?,'pending')""",
                (session_id, from_agent, to_agent, message_type, json.dumps(payload))
            )
            return cursor.lastrowid


def get_pending_message(session_id: str, to_agent: str, message_type: str = None) -> dict | None:
    query = "SELECT * FROM agent_messages WHERE session_id=? AND to_agent=? AND status='pending'"
    params = [session_id, to_agent]
    if message_type:
        query += " AND message_type=?"
        params.append(message_type)
    query += " ORDER BY created_at ASC LIMIT 1"
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute(query, params).fetchone()
    return dict(row) if row else None


def mark_message(message_id: int, status: str):
    ts_col = "read_at" if status == "read" else "processed_at"
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                f"UPDATE agent_messages SET status=?, {ts_col}=datetime('now') WHERE id=?",
                (status, message_id)
            )


def get_message(message_id: int) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM agent_messages WHERE id=?", (message_id,)).fetchone()
    return dict(row) if row else None


# ── Analysis cache ─────────────────────────────────────────────────────────────

def get_analysis_cache(cache_key: str) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT * FROM analysis_cache WHERE cache_key=? AND is_stale=0",
            (cache_key,)
        ).fetchone()
        if row:
            with conn:
                conn.execute(
                    "UPDATE analysis_cache SET hit_count=hit_count+1 WHERE cache_key=?",
                    (cache_key,)
                )
    return dict(row) if row else None


def save_analysis_cache(cache_key: str, content: str, source_files: list,
                        token_count: int = 0, category: str = "codebase"):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                """INSERT INTO analysis_cache (cache_key, category, content, source_files, token_count)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                     content=excluded.content,
                     source_files=excluded.source_files,
                     token_count=excluded.token_count,
                     is_stale=0,
                     updated_at=datetime('now')""",
                (cache_key, category, content, json.dumps(source_files), token_count)
            )


def mark_cache_stale(cache_key: str):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE analysis_cache SET is_stale=1, updated_at=datetime('now') WHERE cache_key=?",
                (cache_key,)
            )


# ── Redmine cache ──────────────────────────────────────────────────────────────

def get_redmine_cache(ticket_id: str, ttl_minutes: int = 10) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute(
            """SELECT * FROM redmine_cache WHERE ticket_id=?
               AND (julianday('now') - julianday(fetched_at)) * 1440 < ?""",
            (ticket_id, ttl_minutes)
        ).fetchone()
    return json.loads(row["json_data"]) if row else None


def save_redmine_cache(ticket_id: str, data: dict):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                """INSERT INTO redmine_cache (ticket_id, json_data, fetched_at)
                   VALUES (?,?,datetime('now'))
                   ON CONFLICT(ticket_id) DO UPDATE SET json_data=excluded.json_data, fetched_at=datetime('now')""",
                (ticket_id, json.dumps(data))
            )


# ── Prompts ────────────────────────────────────────────────────────────────────

def get_prompts(category: str) -> list:
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT * FROM prompts WHERE category=? ORDER BY effectiveness_score DESC, usage_count DESC",
            (category,)
        ).fetchall()
    return [dict(r) for r in rows]


def save_prompt(prompt_key: str, category: str, prompt_text: str,
                variables: list = None, created_by: str = "claude"):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                """INSERT INTO prompts (prompt_key, category, prompt_text, variables, created_by)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(prompt_key) DO UPDATE SET
                     prompt_text=excluded.prompt_text,
                     variables=excluded.variables,
                     updated_at=datetime('now')""",
                (prompt_key, category, prompt_text, json.dumps(variables or []), created_by)
            )


def score_prompt(prompt_key: str, score: float):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                """UPDATE prompts SET
                     effectiveness_score=?,
                     usage_count=usage_count+1,
                     last_used=datetime('now'),
                     updated_at=datetime('now')
                   WHERE prompt_key=?""",
                (max(0.0, min(1.0, float(score))), prompt_key)
            )


# ── Dashboard / UI combined queries ───────────────────────────────────────────
# These functions do multiple joins in one connection to minimise round-trips
# for the real-time dashboard and MCP tools that need full context at once.

def get_sessions_summary() -> list[dict]:
    """
    All non-deleted sessions, newest first, with sub-feature progress counts.
    Single query — used by the dashboard session list.
    """
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute("""
            SELECT
                s.*,
                COUNT(b.id)                                      AS sf_total,
                SUM(CASE WHEN b.status = 'done'   THEN 1 ELSE 0 END) AS sf_done,
                SUM(CASE WHEN b.status = 'failed' THEN 1 ELSE 0 END) AS sf_failed,
                SUM(CASE WHEN b.status = 'implementing' THEN 1 ELSE 0 END) AS sf_active
            FROM sessions s
            LEFT JOIN builder_data b ON b.session_id = s.session_id
            WHERE s.is_deleted = 0
            GROUP BY s.session_id
            ORDER BY s.updated_at DESC
        """).fetchall()
    return [dict(r) for r in rows]


def get_session_full(session_id: str) -> dict | None:
    """
    Session + sub-features + last 50 agent messages in one connection.
    Used by dashboard detail view and MCP context tools.
    """
    with contextlib.closing(get_conn()) as conn:
        session_row = conn.execute(
            "SELECT * FROM sessions WHERE session_id=? AND is_deleted=0", (session_id,)
        ).fetchone()
        if not session_row:
            return None

        sub_features = conn.execute(
            "SELECT * FROM builder_data WHERE session_id=? ORDER BY order_index ASC",
            (session_id,)
        ).fetchall()

        messages = conn.execute(
            """SELECT id, from_agent, to_agent, message_type, status, created_at, read_at, processed_at
               FROM agent_messages WHERE session_id=? ORDER BY created_at DESC LIMIT 50""",
            (session_id,)
        ).fetchall()

        analyser_rows = conn.execute(
            "SELECT module, phase, report_to_user, created_at FROM analyser_data WHERE session_id=? ORDER BY created_at ASC",
            (session_id,)
        ).fetchall()

    result = dict(session_row)
    result["sub_features"] = [dict(r) for r in sub_features]
    result["messages"] = [dict(r) for r in reversed(messages)]  # chronological
    result["analyser_reports"] = [dict(r) for r in analyser_rows]
    return result


def get_cache_summary() -> list[dict]:
    """All analysis cache entries with staleness — for dashboard cache panel."""
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT cache_key, category, is_stale, hit_count, token_count, updated_at FROM analysis_cache ORDER BY updated_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


# ── Push approvals ─────────────────────────────────────────────────────────────

def create_push_approval(
    session_id: str,
    branch: str,
    remote: str,
    commit_hash: str,
    commits_summary: str,
    diff_stat: str = "",
    review_summary: str = "",
) -> int:
    with contextlib.closing(get_conn()) as conn:
        with conn:
            cursor = conn.execute(
                """INSERT INTO push_approvals
                   (session_id, branch, remote, commit_hash, commits_summary, diff_stat, review_summary, status)
                   VALUES (?,?,?,?,?,?,?,'pending')""",
                (session_id, branch, remote, commit_hash, commits_summary, diff_stat, review_summary),
            )
            return cursor.lastrowid


def get_push_approval(approval_id: int) -> dict | None:
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM push_approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row) if row else None


def update_push_approval(approval_id: int, status: str, reviewer_notes: str = ""):
    ts_col = "pushed_at" if status == "pushed" else "reviewed_at"
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                f"UPDATE push_approvals SET status=?, reviewer_notes=?, {ts_col}=datetime('now') WHERE id=?",
                (status, reviewer_notes, approval_id),
            )


def list_push_approvals(session_id: str | None = None, status: str | None = None) -> list[dict]:
    query = "SELECT * FROM push_approvals"
    params: list = []
    clauses: list[str] = []
    if session_id:
        clauses.append("session_id=?")
        params.append(session_id)
    if status:
        clauses.append("status=?")
        params.append(status)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY requested_at DESC"
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Agent system SQLite CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--init", action="store_true")
    g.add_argument("--get-prompts", action="store_true")
    g.add_argument("--save-prompt", action="store_true")
    g.add_argument("--score-prompt", action="store_true")
    g.add_argument("--save-analysis-cache", action="store_true")
    g.add_argument("--get-analysis-cache", action="store_true")
    g.add_argument("--reset-session", action="store_true")
    g.add_argument("--list-project-config", action="store_true")
    g.add_argument("--get-project-config", action="store_true")
    g.add_argument("--set-project-config", action="store_true")
    g.add_argument("--get-session-full", action="store_true")
    g.add_argument("--retry-sub-feature", action="store_true")

    p.add_argument("--category", type=str)
    p.add_argument("--key", type=str)
    p.add_argument("--value", type=str)
    p.add_argument("--default", type=str, default="")
    p.add_argument("--sub-feature-id", type=int)
    p.add_argument("--text", type=str)
    p.add_argument("--variables", type=str, default="[]")
    p.add_argument("--created-by", type=str, default="claude")
    p.add_argument("--score", type=float)
    p.add_argument("--content", type=str)
    p.add_argument("--source-files", type=str, default="[]")
    p.add_argument("--token-count", type=int, default=0)
    p.add_argument("--session-id", type=str)
    args = p.parse_args()

    if args.init:
        _out(init_db())
        return

    if args.get_prompts:
        if not args.category:
            _err("--category required", "MISSING_ARG")
        _out({"prompts": get_prompts(args.category)})
        return

    if args.save_prompt:
        if not all([args.key, args.category, args.text]):
            _err("--key, --category, --text required", "MISSING_ARG")
        save_prompt(args.key, args.category, args.text,
                    json.loads(args.variables), args.created_by)
        _out({"saved": True, "key": args.key})
        return

    if args.score_prompt:
        if not args.key or args.score is None:
            _err("--key and --score required", "MISSING_ARG")
        score_prompt(args.key, args.score)
        _out({"scored": True, "key": args.key, "score": args.score})
        return

    if args.save_analysis_cache:
        if not all([args.key, args.content]):
            _err("--key and --content required", "MISSING_ARG")
        save_analysis_cache(
            args.key, args.content,
            json.loads(args.source_files),
            args.token_count,
            args.category or "codebase"
        )
        _out({"saved": True, "key": args.key})
        return

    if args.get_analysis_cache:
        if not args.key:
            _err("--key required", "MISSING_ARG")
        entry = get_analysis_cache(args.key)
        _out({"found": entry is not None, "entry": entry})
        return

    if args.reset_session:
        if not args.session_id:
            _err("--session-id required", "MISSING_ARG")
        soft_delete_session(args.session_id)
        _out({"reset": True, "session_id": args.session_id})
        return

    if args.list_project_config:
        _out(list_project_config())
        return

    if args.get_project_config:
        if not args.key:
            _err("--key required", "MISSING_ARG")
        _out({"key": args.key, "value": get_project_config(args.key, args.default)})
        return

    if args.set_project_config:
        if not (args.key and args.value is not None):
            _err("--key and --value required", "MISSING_ARG")
        set_project_config(args.key, args.value)
        _out({"set": True, "key": args.key, "value": args.value})
        return

    if args.get_session_full:
        if not args.session_id:
            _err("--session-id required", "MISSING_ARG")
        result = get_session_full(args.session_id)
        if not result:
            _err(f"Session {args.session_id} not found", "SESSION_NOT_FOUND")
        _out(result)
        return

    if args.retry_sub_feature:
        if not args.sub_feature_id:
            _err("--sub-feature-id required", "MISSING_ARG")
        reset_sub_feature(args.sub_feature_id)
        _out({"reset": True, "sub_feature_id": args.sub_feature_id, "status": "pending"})
        return


if __name__ == "__main__":
    main()
