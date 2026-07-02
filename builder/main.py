#!/usr/bin/env python3
"""
Builder agent — session lifecycle, sub-feature tracking, direction application.

Library functions return dicts and raise AgentError on failure.
CLI main() wraps them with print/exit.
"""

import argparse
import json
import sys

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.communication import db
from agent.utilities import redmine as redmine_client
from agent.utilities.codebase_scanner import check_stale


def _require_session(session_id: str, expected_status: str | None = None) -> dict:
    session = db.get_session_by_id(session_id)
    if not session:
        raise AgentError(f"Session {session_id} not found", "SESSION_NOT_FOUND")
    if expected_status and session["status"] != expected_status:
        raise AgentError(
            f"Session status is '{session['status']}', expected '{expected_status}'",
            "PRECONDITION_FAILED",
        )
    return session


# ── Commands ───────────────────────────────────────────────────────────────────

def cmd_get_session(ticket_id: str) -> dict:
    """Check for an existing non-deleted session for this ticket."""
    session = db.get_session(ticket_id)
    if not session:
        return {"found": False}
    sub_features = db.get_sub_features(session["session_id"])
    done = sum(1 for sf in sub_features if sf["status"] == "done")
    return {
        "found": True,
        "session_id": session["session_id"],
        "status": session["status"],
        "feature_name": session["feature_name"],
        "sub_features_total": len(sub_features),
        "sub_features_done": done,
    }


def cmd_init(
    ticket_id: str,
    feature_name: str,
    no_cache: bool = False,
    feature_ticket_id: str | None = None,
    total_phases: int = 1,
) -> dict:
    """
    Create a new session: fetch Redmine ticket, write handoff to analyser.decomposer,
    advance status to 'decomposing'.
    feature_ticket_id — parent feature ticket (used as commit prefix for all sub-task commits).
    total_phases      — number of phases this feature is divided into (1 = no phase division).
    """
    db.init_db()

    try:
        ticket = redmine_client.fetch_ticket(ticket_id, no_cache=no_cache)
    except Exception as exc:
        raise AgentError(f"Failed to fetch Redmine ticket {ticket_id}: {exc}", "REDMINE_ERROR")

    description_empty = not (ticket.get("description") or "").strip()
    session_id = db.create_session(
        ticket_id,
        feature_name,
        feature_ticket_id=feature_ticket_id or ticket_id,
        total_phases=max(1, int(total_phases)),
    )

    db.send_message(
        session_id=session_id,
        from_agent="builder",
        to_agent="analyser.decomposer",
        message_type="handoff",
        payload={"ticket": ticket, "feature_name": feature_name},
    )
    db.update_session_status(session_id, "decomposing")

    return {
        "session_id": session_id,
        "ticket_id": ticket_id,
        "feature_name": feature_name,
        "ticket_subject": ticket.get("subject", ""),
        "ticket_description": ticket.get("description", ""),
        "description_empty": description_empty,
        "status": "decomposing",
    }


def cmd_apply_direction(session_id: str, direction: dict) -> dict:
    """
    Apply user direction (approve/modify/reorder/abort) to builder_data rows.
    PRE-CHECK: session must be in 'awaiting_direction'.
    """
    _require_session(session_id, "awaiting_direction")
    action = direction.get("action", "approve")

    if action == "abort":
        db.soft_delete_session(session_id)
        return {"aborted": True, "session_id": session_id}

    # Build a set of valid sub-feature IDs owned by this session to prevent IDOR
    valid_ids = {sf["id"] for sf in db.get_sub_features(session_id)}

    if action == "modify":
        for change in direction.get("changes", []):
            sf_id = change.get("id")
            if not sf_id or sf_id not in valid_ids:
                continue
            if change.get("remove"):
                db.update_sub_feature(sf_id, status="failed", qa_notes="removed by user")
            else:
                updates = {}
                if "name" in change:
                    updates["sub_feature_name"] = change["name"]
                if "description" in change:
                    updates["description"] = change["description"]
                if updates:
                    db.update_sub_feature(sf_id, **updates)

    if action == "reorder":
        for new_idx, sf_id in enumerate(direction.get("order", [])):
            if int(sf_id) in valid_ids:
                db.update_sub_feature(int(sf_id), order_index=new_idx)

    # Mark the decomposer report as processed
    msg = db.get_pending_message(session_id, to_agent="user", message_type="report")
    if msg:
        db.mark_message(msg["id"], "processed")

    db.send_message(
        session_id=session_id,
        from_agent="user",
        to_agent="builder",
        message_type="direction",
        payload={"action": action, "direction": direction},
    )
    db.update_session_status(session_id, "implementing")

    pending = db.get_sub_features(session_id, status="pending")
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
    """
    Return the next pending sub-feature (respecting order_index and dependencies).
    PRE-CHECK: session must be 'implementing'.
    """
    _require_session(session_id, "implementing")

    # Mark direction message as read (idempotent — only first call matters)
    direction_msg = db.get_pending_message(session_id, to_agent="builder", message_type="direction")
    if direction_msg:
        db.mark_message(direction_msg["id"], "read")

    sf = db.get_next_pending_sub_feature(session_id)
    if not sf:
        if db.all_sub_features_done(session_id):
            return {"all_done": True}
        # No pending sf available — figure out why
        all_sfs = db.get_sub_features(session_id)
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
                           "Run agent.communication.db --retry-sub-feature to reset and retry, "
                           "or agent.analyser.decomposer.main --write-review to close.",
                "failed_ids": [f["id"] for f in failed],
            }
        return {
            "all_done": False,
            "next_sub_feature": None,
            "reason": "dependencies_not_met",
            "message": "All pending sub-features have unresolved dependencies or are in-progress",
            "implementing_ids": [f["id"] for f in implementing],
        }

    db.update_sub_feature(sf["id"], status="implementing")

    # Pull relevant cached context for this sub-feature
    sf_slug = sf["sub_feature_name"].lower().replace(" ", "_")
    cache_keys = [
        "codebase.state_machine",
        "codebase.handlers." + sf_slug,
        "codebase.mapper",
    ]
    cache_hits = {}
    for key in cache_keys:
        entry = db.get_analysis_cache(key)
        if entry and not check_stale(key)["stale"]:
            cache_hits[key] = entry["content"]

    prompts = db.get_prompts("build")

    return {
        "all_done": False,
        "next_sub_feature": {
            "id": sf["id"],
            "name": sf["sub_feature_name"],
            "description": sf["description"],
            "order_index": sf["order_index"],
            "redmine_subtask_id": sf["redmine_subtask_id"],
        },
        "cached_context": cache_hits,
        "prompt_suggestion": prompts[0]["prompt_text"] if prompts else None,
    }


def cmd_complete_sub_feature(session_id: str, sub_feature_id: int,
                              impl_notes: str, files_changed: list,
                              swagger_path_str: str | None = None,
                              md_path_str: str | None = None) -> dict:
    """Mark a sub-feature implementation done, advance its status to builder_qa."""
    db.update_sub_feature(
        sub_feature_id,
        status="builder_qa",
        impl_notes=impl_notes,
        files_changed=json.dumps(files_changed),
        swagger_path=swagger_path_str,
        md_path=md_path_str,
    )
    return {"completed": True, "sub_feature_id": sub_feature_id, "next": "qa"}


def cmd_complete_qa(session_id: str, sub_feature_id: int, qa_result: dict) -> dict:
    """
    Record QA results for a sub-feature. If all done, hand off to analyser for review.
    """
    qa_passed = (
        qa_result.get("tests_passed", False)
        and qa_result.get("lint_passed", False)
        and qa_result.get("swagger_ok", True)
        and qa_result.get("criteria_met", True)
    )

    db.update_sub_feature(
        sub_feature_id,
        status="done" if qa_passed else "failed",
        qa_status="passed" if qa_passed else "failed",
        qa_notes=json.dumps(qa_result),
    )

    all_done = db.all_sub_features_done(session_id)

    if all_done:
        all_sfs = db.get_sub_features(session_id)
        any_passed = any(sf["qa_status"] == "passed" for sf in all_sfs)
        if any_passed:
            db.send_message(
                session_id=session_id,
                from_agent="builder",
                to_agent="analyser.decomposer",
                message_type="handoff",
                payload={
                    "phase": "review",
                    "sub_features": [
                        {
                            "id": sf["id"],
                            "name": sf["sub_feature_name"],
                            "impl_notes": sf["impl_notes"],
                            "files_changed": json.loads(sf["files_changed"] or "[]"),
                            "qa_status": sf["qa_status"],
                        }
                        for sf in all_sfs
                    ],
                },
            )
            db.update_session_status(session_id, "builder_qa")
        else:
            db.update_session_status(session_id, "failed")

    next_sf = None if all_done else db.get_next_pending_sub_feature(session_id)
    return {
        "qa_passed": qa_passed,
        "sub_feature_id": sub_feature_id,
        "all_done": all_done,
        "next_sub_feature_id": next_sf["id"] if next_sf else None,
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Builder agent CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--get-session", action="store_true")
    g.add_argument("--init", action="store_true")
    g.add_argument("--apply-direction", action="store_true")
    g.add_argument("--next-sub-feature", action="store_true")
    g.add_argument("--complete-sub-feature", action="store_true")
    g.add_argument("--complete-qa", action="store_true")

    p.add_argument("--ticket-id", type=str)
    p.add_argument("--feature-name", type=str)
    p.add_argument("--session-id", type=str)
    p.add_argument("--id", type=int, help="Sub-feature ID")
    p.add_argument("--impl-notes", type=str, default="")
    p.add_argument("--files-changed", type=str, default="[]")
    p.add_argument("--swagger-path", type=str)
    p.add_argument("--md-path", type=str)
    p.add_argument("--direction", type=str, default="{}")
    p.add_argument("--qa-result", type=str, default="{}")
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()

    try:
        if args.get_session:
            if not args.ticket_id:
                raise AgentError("--ticket-id required", "MISSING_ARG")
            result = cmd_get_session(args.ticket_id)

        elif args.init:
            if not (args.ticket_id and args.feature_name):
                raise AgentError("--ticket-id and --feature-name required", "MISSING_ARG")
            result = cmd_init(args.ticket_id, args.feature_name, no_cache=args.no_cache)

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
                args.session_id, args.id,
                args.impl_notes,
                json.loads(args.files_changed),
                args.swagger_path,
                args.md_path,
            )

        elif args.complete_qa:
            if not (args.session_id and args.id):
                raise AgentError("--session-id and --id required", "MISSING_ARG")
            result = cmd_complete_qa(args.session_id, args.id, json.loads(args.qa_result))

        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        sys.exit(1)


if __name__ == "__main__":
    main()
