#!/usr/bin/env python3
"""
Session state — sessions, sub-features (embedded as JSON, not a join table), push approvals,
and project config. One SQLite file, three tables. All agent commands that need persistence
call into this module; there is no separate message-passing layer because there is only one
agent (Claude) driving the whole flow — a "handoff" between build steps is just Claude calling
the next function in the same conversation.

Library functions return dicts/raise AgentError. CLI main() wraps them with print/exit.
"""

import argparse
import contextlib
import json
import sqlite3
import sys
import uuid
from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT as PROJECT_ROOT, AGENT_DATA_DIR

DB_PATH = AGENT_DATA_DIR / "session.db"


class AgentError(Exception):
    """Structured agent error — raised by library functions, caught by CLI main()."""
    def __init__(self, message: str, code: str = "ERROR"):
        super().__init__(message)
        self.code = code


def _out(data):
    print(json.dumps(data, default=str))


def _err(message, code="ERROR"):
    print(json.dumps({"error": message, "code": code}))
    sys.exit(1)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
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
                    -- started | decomposing | awaiting_direction | implementing
                    -- | builder_qa | completed | failed
                    sub_features  TEXT NOT NULL DEFAULT '[]',  -- JSON array, source of truth
                    review        TEXT,                        -- JSON: final review findings
                    error_context TEXT,
                    is_deleted    INTEGER DEFAULT 0,
                    created_at    TEXT DEFAULT (datetime('now')),
                    updated_at    TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS push_approvals (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id      TEXT REFERENCES sessions(session_id),
                    branch          TEXT NOT NULL,
                    remote          TEXT NOT NULL DEFAULT 'origin',
                    commit_hash     TEXT,
                    commits_summary TEXT DEFAULT '[]',
                    diff_stat       TEXT,
                    review_summary  TEXT,
                    status          TEXT DEFAULT 'pending',
                    reviewer_notes  TEXT,
                    requested_at    TEXT DEFAULT (datetime('now')),
                    reviewed_at     TEXT,
                    pushed_at       TEXT
                );

                CREATE TABLE IF NOT EXISTS project_config (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS redmine_cache (
                    ticket_id  TEXT PRIMARY KEY,
                    json_data  TEXT NOT NULL,
                    fetched_at TEXT DEFAULT (datetime('now'))
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_ticket
                    ON sessions(ticket_id, is_deleted);
                CREATE INDEX IF NOT EXISTS idx_sessions_status
                    ON sessions(status, is_deleted, updated_at);
                CREATE INDEX IF NOT EXISTS idx_push_approvals_session
                    ON push_approvals(session_id, status);
            """)

    _defaults = {
        "swagger_output_dir": "api/swagger",
        "docs_output_dir":    "docs/features",
        "qa_test_command":    "make test",
        "qa_lint_command":    "make lint",
        "qa_vet_command":     "make vet",
        "project_root":       str(PROJECT_ROOT),
    }
    with contextlib.closing(get_conn()) as conn2:
        with conn2:
            for k, v in _defaults.items():
                conn2.execute(
                    "INSERT OR IGNORE INTO project_config (key, value) VALUES (?,?)", (k, v)
                )
    return {"initialized": True, "db_path": str(DB_PATH), "project_root": str(PROJECT_ROOT)}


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


# ── Redmine cache (simple TTL cache, avoids re-fetching within a session) ─────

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


def _require_session(session_id: str, expected_status: str | None = None) -> dict:
    session = get_session_by_id(session_id)
    if not session:
        raise AgentError(f"Session {session_id} not found", "SESSION_NOT_FOUND")
    if expected_status and session["status"] != expected_status:
        raise AgentError(
            f"Session status is '{session['status']}', expected '{expected_status}'",
            "PRECONDITION_FAILED",
        )
    return session


def create_session(ticket_id: str, feature_name: str) -> str:
    session_id = str(uuid.uuid4())
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO sessions (session_id, ticket_id, feature_name, status) "
                "VALUES (?,?,?,'decomposing')",
                (session_id, ticket_id, feature_name)
            )
    return session_id


def update_session_status(session_id: str, status: str, error_context: str | None = None):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET status=?, error_context=?, updated_at=datetime('now') "
                "WHERE session_id=? AND is_deleted=0",
                (status, error_context, session_id)
            )


def soft_delete_session(session_id: str):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET is_deleted=1, updated_at=datetime('now') WHERE session_id=?",
                (session_id,)
            )


# ── Sub-features (embedded JSON list on the session row) ──────────────────────

def get_sub_features(session_id: str) -> list:
    session = _require_session(session_id)
    return json.loads(session["sub_features"] or "[]")


def _save_sub_features(session_id: str, sub_features: list):
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET sub_features=?, updated_at=datetime('now') WHERE session_id=?",
                (json.dumps(sub_features), session_id)
            )


def insert_sub_features(session_id: str, sub_features_input: list) -> list:
    """
    sub_features_input: [{name, description, acceptance_criteria, order_index, dependency_ids}]
    dependency_ids are 0-based indices into this same input list, resolved here into the
    generated per-session sub-feature ids. Returns the list of generated ids, in input order.
    """
    existing = get_sub_features(session_id)
    next_id = (max((sf["id"] for sf in existing), default=0)) + 1
    ids = list(range(next_id, next_id + len(sub_features_input)))

    for i, sf in enumerate(sub_features_input):
        criteria = sf.get("acceptance_criteria", "")
        desc = sf.get("description", "")
        full_desc = f"{desc}\n\nAcceptance criteria: {criteria}" if criteria else desc
        raw_deps = sf.get("dependency_ids", [])
        resolved_deps = [ids[int(d)] for d in raw_deps if int(d) < len(ids)]
        existing.append({
            "id": ids[i],
            "sub_feature_name": sf.get("name", ""),
            "description": full_desc,
            "acceptance_criteria": criteria,
            "order_index": sf.get("order_index", i),
            "dependency_ids": resolved_deps,
            "redmine_subtask_id": None,
            "impl_notes": None,
            "files_changed": [],
            "swagger_path": None,
            "md_path": None,
            "status": "pending",
            "qa_status": "pending",
            "qa_notes": None,
        })

    _save_sub_features(session_id, existing)
    return ids


def update_sub_feature(session_id: str, sub_feature_id: int, **fields):
    sub_features = get_sub_features(session_id)
    for sf in sub_features:
        if sf["id"] == sub_feature_id:
            sf.update(fields)
            _save_sub_features(session_id, sub_features)
            return
    raise AgentError(f"Sub-feature {sub_feature_id} not found in session {session_id}", "NOT_FOUND")


def get_next_pending_sub_feature(session_id: str) -> dict | None:
    sub_features = get_sub_features(session_id)
    done_ids = {sf["id"] for sf in sub_features if sf["status"] == "done"}
    pending = sorted(
        (sf for sf in sub_features if sf["status"] == "pending"),
        key=lambda sf: sf["order_index"],
    )
    for sf in pending:
        deps = sf.get("dependency_ids") or []
        if all(d in done_ids for d in deps):
            return sf
    return None


def all_sub_features_done(session_id: str) -> bool:
    # 'failed' is also terminal — don't block completion on failed sub-features
    return all(sf["status"] in ("done", "failed") for sf in get_sub_features(session_id))


def reset_sub_feature(session_id: str, sub_feature_id: int):
    """Reset a failed/stuck sub-feature back to 'pending' so it can be retried."""
    update_sub_feature(
        session_id, sub_feature_id,
        status="pending", qa_status="pending", qa_notes=None, impl_notes=None,
    )


# ── Push approvals ─────────────────────────────────────────────────────────────

def create_push_approval(session_id: str, branch: str, remote: str, commit_hash: str,
                          commits_summary: str, diff_stat: str = "", review_summary: str = "") -> int:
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


# ── Dashboard summary (backs `python -m agent status`) ─────────────────────────

def get_sessions_summary() -> list[dict]:
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE is_deleted=0 ORDER BY updated_at DESC"
        ).fetchall()
    summaries = []
    for row in rows:
        sub_features = json.loads(row["sub_features"] or "[]")
        summaries.append({
            "session_id": row["session_id"],
            "ticket_id": row["ticket_id"],
            "feature_name": row["feature_name"],
            "status": row["status"],
            "updated_at": row["updated_at"],
            "sf_total": len(sub_features),
            "sf_done": sum(1 for sf in sub_features if sf["status"] == "done"),
            "sf_failed": sum(1 for sf in sub_features if sf["status"] == "failed"),
            "sf_active": sum(1 for sf in sub_features if sf["status"] == "implementing"),
        })
    return summaries


# ── High-level commands ─────────────────────────────────────────────────────────
# These are the functions build.md / analyse.md actually call. Each does one step
# of the flow directly — no handoff messages, since Claude is the only agent.

def cmd_get_session(ticket_id: str) -> dict:
    session = get_session(ticket_id)
    if not session:
        return {"found": False}
    sub_features = json.loads(session["sub_features"] or "[]")
    done = sum(1 for sf in sub_features if sf["status"] == "done")
    return {
        "found": True,
        "session_id": session["session_id"],
        "status": session["status"],
        "feature_name": session["feature_name"],
        "sub_features_total": len(sub_features),
        "sub_features_done": done,
    }


def cmd_init(ticket_id: str, feature_name: str, no_cache: bool = False) -> dict:
    """Create a new session and fetch the Redmine ticket. Caller decomposes next."""
    from agent import redmine as redmine_client

    init_db()
    try:
        ticket = redmine_client.fetch_ticket(ticket_id, no_cache=no_cache)
    except Exception as exc:
        raise AgentError(f"Failed to fetch Redmine ticket {ticket_id}: {exc}", "REDMINE_ERROR")

    description_empty = not (ticket.get("description") or "").strip()
    session_id = create_session(ticket_id, feature_name)

    return {
        "session_id": session_id,
        "ticket_id": ticket_id,
        "feature_name": feature_name,
        "ticket_subject": ticket.get("subject", ""),
        "ticket_description": ticket.get("description", ""),
        "description_empty": description_empty,
        "status": "decomposing",
    }


def cmd_set_sub_features(session_id: str, sub_features_input: list) -> dict:
    """Write the decomposition, create one Redmine sub-task per entry, await user direction."""
    from agent import redmine as redmine_client

    session = _require_session(session_id, "decomposing")
    ids = insert_sub_features(session_id, sub_features_input)

    subtask_ids = [""] * len(sub_features_input)
    redmine_errors = []
    redmine_available = True
    for i, sf in enumerate(sub_features_input):
        if not redmine_available:
            break
        try:
            subtask = redmine_client.create_subtask(
                parent_id=session["ticket_id"],
                subject=sf["name"],
                description=(
                    sf.get("description", "") + "\n\nAcceptance Criteria:\n" +
                    sf.get("acceptance_criteria", "")
                ),
            )
            tid = str(subtask.get("id", ""))
            update_sub_feature(session_id, ids[i], redmine_subtask_id=tid)
            subtask_ids[i] = tid
        except RuntimeError as exc:
            redmine_errors.append(str(exc))
            redmine_available = False
        except Exception as exc:
            redmine_errors.append(f"sub-feature {i}: {exc}")

    report_lines = [f"Decomposed into {len(sub_features_input)} sub-features:\n"]
    for i, sf in enumerate(sub_features_input):
        ref = f"#{subtask_ids[i]}" if subtask_ids[i] else "N/A"
        report_lines.append(
            f"{i+1}. **{sf['name']}** (order: {sf.get('order_index', i)}, Redmine: {ref})\n"
            f"   {sf.get('description', '')}"
        )
    report = "\n".join(report_lines)

    update_session_status(session_id, "awaiting_direction")

    return {
        "decomposed": True,
        "session_id": session_id,
        "sub_feature_ids": ids,
        "redmine_subtask_ids": subtask_ids,
        "redmine_errors": redmine_errors,
        "report_to_user": report,
        "status": "awaiting_direction",
    }


def cmd_apply_direction(session_id: str, direction: dict) -> dict:
    _require_session(session_id, "awaiting_direction")
    action = direction.get("action", "approve")

    if action == "abort":
        soft_delete_session(session_id)
        return {"aborted": True, "session_id": session_id}

    valid_ids = {sf["id"] for sf in get_sub_features(session_id)}

    if action == "modify":
        for change in direction.get("changes", []):
            sf_id = change.get("id")
            if sf_id not in valid_ids:
                continue
            if change.get("remove"):
                update_sub_feature(session_id, sf_id, status="failed", qa_notes="removed by user")
            else:
                updates = {}
                if "name" in change:
                    updates["sub_feature_name"] = change["name"]
                if "description" in change:
                    updates["description"] = change["description"]
                if updates:
                    update_sub_feature(session_id, sf_id, **updates)

    if action == "reorder":
        for new_idx, sf_id in enumerate(direction.get("order", [])):
            if int(sf_id) in valid_ids:
                update_sub_feature(session_id, int(sf_id), order_index=new_idx)

    update_session_status(session_id, "implementing")

    pending = [sf for sf in get_sub_features(session_id) if sf["status"] == "pending"]
    return {
        "direction_applied": True,
        "action": action,
        "session_id": session_id,
        "pending_sub_features": [
            {"id": sf["id"], "name": sf["sub_feature_name"], "order_index": sf["order_index"]}
            for sf in pending
        ],
    }


def cmd_next_sub_feature(session_id: str) -> dict:
    _require_session(session_id, "implementing")

    sf = get_next_pending_sub_feature(session_id)
    if not sf:
        if all_sub_features_done(session_id):
            return {"all_done": True}
        all_sfs = get_sub_features(session_id)
        failed = [{"id": s["id"], "sub_feature_name": s["sub_feature_name"]}
                  for s in all_sfs if s["status"] == "failed"]
        implementing = [{"id": s["id"], "sub_feature_name": s["sub_feature_name"]}
                        for s in all_sfs if s["status"] == "implementing"]
        if failed and not implementing:
            return {
                "all_done": False,
                "next_sub_feature": None,
                "reason": "sub_features_failed",
                "message": "Some sub-features failed QA and have no pending alternatives. "
                           "Run agent.state --retry-sub-feature to reset and retry, "
                           "or agent.state --write-review to close.",
                "failed_ids": [f["id"] for f in failed],
            }
        return {
            "all_done": False,
            "next_sub_feature": None,
            "reason": "dependencies_not_met",
            "message": "All pending sub-features have unresolved dependencies or are in-progress",
            "implementing_ids": [f["id"] for f in implementing],
        }

    update_sub_feature(session_id, sf["id"], status="implementing")

    return {
        "all_done": False,
        "next_sub_feature": {
            "id": sf["id"],
            "name": sf["sub_feature_name"],
            "description": sf["description"],
            "order_index": sf["order_index"],
            "redmine_subtask_id": sf["redmine_subtask_id"],
        },
    }


def cmd_complete_sub_feature(session_id: str, sub_feature_id: int, impl_notes: str,
                              files_changed: list, swagger_path_str: str | None = None,
                              md_path_str: str | None = None) -> dict:
    update_sub_feature(
        session_id, sub_feature_id,
        status="builder_qa", impl_notes=impl_notes, files_changed=files_changed,
        swagger_path=swagger_path_str, md_path=md_path_str,
    )
    return {"completed": True, "sub_feature_id": sub_feature_id, "next": "qa"}


def cmd_complete_qa(session_id: str, sub_feature_id: int, qa_result: dict) -> dict:
    qa_passed = (
        qa_result.get("tests_passed", False)
        and qa_result.get("lint_passed", False)
        and qa_result.get("swagger_ok", True)
        and qa_result.get("criteria_met", True)
    )

    update_sub_feature(
        session_id, sub_feature_id,
        status="done" if qa_passed else "failed",
        qa_status="passed" if qa_passed else "failed",
        qa_notes=qa_result,
    )

    all_done = all_sub_features_done(session_id)
    if all_done:
        any_passed = any(sf["qa_status"] == "passed" for sf in get_sub_features(session_id))
        update_session_status(session_id, "builder_qa" if any_passed else "failed")

    next_sf = None if all_done else get_next_pending_sub_feature(session_id)
    return {
        "qa_passed": qa_passed,
        "sub_feature_id": sub_feature_id,
        "all_done": all_done,
        "next_sub_feature_id": next_sf["id"] if next_sf else None,
    }


def cmd_write_review(session_id: str, findings: dict) -> dict:
    _require_session(session_id, "builder_qa")
    with contextlib.closing(get_conn()) as conn:
        with conn:
            conn.execute(
                "UPDATE sessions SET review=?, status='completed', updated_at=datetime('now') "
                "WHERE session_id=?",
                (json.dumps(findings), session_id)
            )
    return {
        "review_written": True,
        "session_id": session_id,
        "all_passed": findings.get("overall_passed", False),
        "report_to_user": findings.get("summary", "Review complete."),
        "status": "completed",
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Agent session state CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--init-db", action="store_true")
    g.add_argument("--get-session", action="store_true")
    g.add_argument("--get-session-full", action="store_true")
    g.add_argument("--init", action="store_true")
    g.add_argument("--set-sub-features", action="store_true")
    g.add_argument("--apply-direction", action="store_true")
    g.add_argument("--next-sub-feature", action="store_true")
    g.add_argument("--complete-sub-feature", action="store_true")
    g.add_argument("--complete-qa", action="store_true")
    g.add_argument("--write-review", action="store_true")
    g.add_argument("--retry-sub-feature", action="store_true")
    g.add_argument("--reset-session", action="store_true")
    g.add_argument("--list-project-config", action="store_true")
    g.add_argument("--get-project-config", action="store_true")
    g.add_argument("--set-project-config", action="store_true")

    p.add_argument("--ticket-id", type=str)
    p.add_argument("--feature-name", type=str)
    p.add_argument("--session-id", type=str)
    p.add_argument("--id", type=int, help="Sub-feature ID")
    p.add_argument("--impl-notes", type=str, default="")
    p.add_argument("--files-changed", type=str, default="[]")
    p.add_argument("--swagger-path", type=str)
    p.add_argument("--md-path", type=str)
    p.add_argument("--direction", type=str, default="{}")
    p.add_argument("--sub-features", type=str)
    p.add_argument("--qa-result", type=str, default="{}")
    p.add_argument("--findings", type=str)
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--key", type=str)
    p.add_argument("--value", type=str)
    p.add_argument("--default", type=str, default="")
    args = p.parse_args()

    try:
        if args.init_db:
            result = init_db()

        elif args.get_session:
            if not args.ticket_id:
                raise AgentError("--ticket-id required", "MISSING_ARG")
            result = cmd_get_session(args.ticket_id)

        elif args.get_session_full:
            if not args.session_id:
                raise AgentError("--session-id required", "MISSING_ARG")
            result = get_session_by_id(args.session_id)
            if not result:
                raise AgentError(f"Session {args.session_id} not found", "SESSION_NOT_FOUND")

        elif args.init:
            if not (args.ticket_id and args.feature_name):
                raise AgentError("--ticket-id and --feature-name required", "MISSING_ARG")
            result = cmd_init(args.ticket_id, args.feature_name, no_cache=args.no_cache)

        elif args.set_sub_features:
            if not (args.session_id and args.sub_features):
                raise AgentError("--session-id and --sub-features required", "MISSING_ARG")
            result = cmd_set_sub_features(args.session_id, json.loads(args.sub_features))

        elif args.apply_direction:
            if not args.session_id:
                raise AgentError("--session-id required", "MISSING_ARG")
            result = cmd_apply_direction(args.session_id, json.loads(args.direction))

        elif args.next_sub_feature:
            if not args.session_id:
                raise AgentError("--session-id required", "MISSING_ARG")
            result = cmd_next_sub_feature(args.session_id)

        elif args.complete_sub_feature:
            if not (args.session_id and args.id):
                raise AgentError("--session-id and --id required", "MISSING_ARG")
            result = cmd_complete_sub_feature(
                args.session_id, args.id, args.impl_notes,
                json.loads(args.files_changed), args.swagger_path, args.md_path,
            )

        elif args.complete_qa:
            if not (args.session_id and args.id):
                raise AgentError("--session-id and --id required", "MISSING_ARG")
            result = cmd_complete_qa(args.session_id, args.id, json.loads(args.qa_result))

        elif args.write_review:
            if not (args.session_id and args.findings):
                raise AgentError("--session-id and --findings required", "MISSING_ARG")
            result = cmd_write_review(args.session_id, json.loads(args.findings))

        elif args.retry_sub_feature:
            if not (args.session_id and args.id):
                raise AgentError("--session-id and --id required", "MISSING_ARG")
            reset_sub_feature(args.session_id, args.id)
            result = {"reset": True, "session_id": args.session_id, "sub_feature_id": args.id, "status": "pending"}

        elif args.reset_session:
            if not args.session_id:
                raise AgentError("--session-id required", "MISSING_ARG")
            soft_delete_session(args.session_id)
            result = {"reset": True, "session_id": args.session_id}

        elif args.list_project_config:
            result = list_project_config()

        elif args.get_project_config:
            if not args.key:
                raise AgentError("--key required", "MISSING_ARG")
            result = {"key": args.key, "value": get_project_config(args.key, args.default)}

        elif args.set_project_config:
            if not (args.key and args.value is not None):
                raise AgentError("--key and --value required", "MISSING_ARG")
            set_project_config(args.key, args.value)
            result = {"set": True, "key": args.key, "value": args.value}

        _out(result)
    except AgentError as exc:
        _err(str(exc), exc.code)


if __name__ == "__main__":
    main()
