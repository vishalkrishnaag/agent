#!/usr/bin/env python3
"""
Analyser — Decomposer module.
Handles: decompose (sub-feature breakdown) and review (post-implementation review).

Library functions return dicts and raise AgentError on failure.
CLI main() wraps them with print/exit for command-line use.
"""

import argparse
import json
import sys

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.communication import db
from agent.utilities import redmine as redmine_client
from agent.utilities.codebase_scanner import check_stale, list_source_files
from agent.utilities.project_docs import list_project_docs

_MAX_FILES_PER_KEY = 50  # cap file lists to avoid token blowout


def _require_session(session_id: str, expected_status: str = None) -> dict:
    session = db.get_session_by_id(session_id)
    if not session:
        raise AgentError(f"Session {session_id} not found or deleted", "SESSION_NOT_FOUND")
    if expected_status and session["status"] != expected_status:
        raise AgentError(
            f"Expected session status '{expected_status}', got '{session['status']}'",
            "PRECONDITION_FAILED",
        )
    return session


# ── Decompose phase ────────────────────────────────────────────────────────────

def cmd_get_decompose_context(session_id: str) -> dict:
    session = _require_session(session_id, "decomposing")

    msg = db.get_pending_message(session_id, to_agent="analyser.decomposer", message_type="handoff")
    if not msg:
        raise AgentError("No pending handoff message from builder found", "PRECONDITION_FAILED")

    db.mark_message(msg["id"], "read")
    payload = json.loads(msg["payload"])

    all_keys = [
        "codebase.state_machine",
        "codebase.migrations",
        "codebase.mapper",
        "codebase.canonical",
        "codebase.handlers",
    ]
    cached_analysis = {}
    scan_needed = []
    for key in all_keys:
        entry = db.get_analysis_cache(key)
        stale = check_stale(key)["stale"] if entry else True
        if entry and not stale:
            cached_analysis[key] = entry["content"]
        else:
            scan_needed.append(key)

    prompts = db.get_prompts("decompose")

    return {
        "session_id": session_id,
        "ticket": payload.get("ticket", {}),
        "feature_name": payload.get("feature_name", session["feature_name"]),
        "cached_analysis": cached_analysis,
        "scan_needed": scan_needed,
        "scan_source_files": {
            key: list_source_files(key)[:_MAX_FILES_PER_KEY] for key in scan_needed
        },
        # Paths/sizes only (see project_docs.list_project_docs) — existing README/docs/
        # OpenAPI specs the host project already has, so decomposition can account for
        # them without reading full content up front.
        "existing_project_docs": list_project_docs(session_id=session_id),
        "prompt_suggestion": prompts[0]["prompt_text"] if prompts else None,
        "handoff_message_id": msg["id"],
    }


def cmd_write_decomposition(session_id: str, sub_features: list,
                             handoff_message_id: int = None) -> dict:
    session = _require_session(session_id)

    raw_ids = db.insert_sub_features(session_id, sub_features)

    # Resolve dependency_ids from 0-based list indices to actual DB row IDs
    for i, sf_row_id in enumerate(raw_ids):
        raw_deps = sub_features[i].get("dependency_ids", [])
        if raw_deps:
            resolved = [raw_ids[int(d)] for d in raw_deps if int(d) < len(raw_ids)]
            db.update_sub_feature(sf_row_id, dependency_ids=json.dumps(resolved))

    # Create Redmine sub-tasks — non-fatal: errors recorded but don't block.
    # Short-circuit on the first failure: if Redmine isn't configured or unreachable,
    # don't attempt N identical failing calls.
    subtask_ids = [""] * len(sub_features)
    redmine_errors = []
    redmine_available = True
    for i, sf in enumerate(sub_features):
        if not redmine_available:
            break
        try:
            subtask = redmine_client.create_subtask(
                parent_id=session["ticket_id"],
                subject=sf["name"],
                description=(
                    sf.get("description", "") +
                    "\n\nAcceptance Criteria:\n" +
                    sf.get("acceptance_criteria", "")
                ),
            )
            tid = str(subtask.get("id", ""))
            db.update_sub_feature(raw_ids[i], redmine_subtask_id=tid)
            subtask_ids[i] = tid
        except RuntimeError as exc:
            # Configuration error (missing URL/key) — skip remaining sub-tasks
            redmine_errors.append(str(exc))
            redmine_available = False
        except Exception as exc:
            redmine_errors.append(f"sub-feature {i}: {exc}")

    db.insert_analyser_data(
        session_id=session_id,
        module="decomposer",
        phase="decompose",
        input_context=json.dumps({"sub_features_requested": len(sub_features)}),
        output=json.dumps(sub_features),
        redmine_subtask_ids=json.dumps(subtask_ids),
    )

    if handoff_message_id:
        db.mark_message(handoff_message_id, "processed")
    else:
        msg = db.get_pending_message(session_id, to_agent="analyser.decomposer", message_type="handoff")
        if msg and msg["status"] in ("read", "pending"):
            db.mark_message(msg["id"], "processed")

    report_lines = [f"Decomposed into {len(sub_features)} sub-features:\n"]
    for i, sf in enumerate(sub_features):
        ref = f"#{subtask_ids[i]}" if i < len(subtask_ids) and subtask_ids[i] else "N/A"
        report_lines.append(
            f"{i+1}. **{sf['name']}** (order: {sf.get('order_index', i)}, Redmine: {ref})\n"
            f"   {sf.get('description', '')}"
        )
    report = "\n".join(report_lines)

    db.send_message(
        session_id=session_id,
        from_agent="analyser.decomposer",
        to_agent="user",
        message_type="report",
        payload={
            "phase": "decompose",
            "sub_features": [
                {
                    "id": raw_ids[i],
                    "name": sf["name"],
                    "order_index": sf.get("order_index", i),
                    "redmine_subtask_id": subtask_ids[i] if i < len(subtask_ids) else None,
                }
                for i, sf in enumerate(sub_features)
            ],
            "report": report,
        },
    )
    db.update_session_status(session_id, "awaiting_direction")

    return {
        "decomposed": True,
        "session_id": session_id,
        "sub_feature_ids": raw_ids,
        "redmine_subtask_ids": subtask_ids,
        "redmine_errors": redmine_errors,
        "report_to_user": report,
        "status": "awaiting_direction",
    }


# ── Review phase ───────────────────────────────────────────────────────────────

def cmd_get_review_context(session_id: str) -> dict:
    _require_session(session_id, "builder_qa")

    msg = db.get_pending_message(session_id, to_agent="analyser.decomposer", message_type="handoff")
    if not msg:
        raise AgentError("No pending handoff message from builder found", "PRECONDITION_FAILED")

    db.mark_message(msg["id"], "read")

    decompose_rows = db.get_analyser_data(session_id, module="decomposer", phase="decompose")
    original_sub_features = json.loads(decompose_rows[-1]["output"]) if decompose_rows else []
    builder_rows = db.get_sub_features(session_id)
    prompts = db.get_prompts("review")

    return {
        "session_id": session_id,
        "handoff_message_id": msg["id"],
        "sub_features": builder_rows,
        "original_acceptance_criteria": [
            {"name": sf["name"], "criteria": sf.get("acceptance_criteria", "")}
            for sf in original_sub_features
        ],
        "prompt_suggestion": prompts[0]["prompt_text"] if prompts else None,
    }


def cmd_write_review(session_id: str, findings: dict, handoff_message_id: int = None) -> dict:
    db.insert_analyser_data(
        session_id=session_id,
        module="decomposer",
        phase="review",
        output=json.dumps(findings),
        report_to_user=findings.get("summary", "Review complete."),
    )

    if handoff_message_id:
        db.mark_message(handoff_message_id, "processed")
    else:
        msg = db.get_pending_message(session_id, to_agent="analyser.decomposer", message_type="handoff")
        if msg:
            db.mark_message(msg["id"], "processed")

    report = findings.get("summary", "Review complete.")
    db.send_message(
        session_id=session_id,
        from_agent="analyser.decomposer",
        to_agent="user",
        message_type="report",
        payload={"phase": "review", "findings": findings, "report": report},
    )
    db.update_session_status(session_id, "completed")

    return {
        "review_written": True,
        "session_id": session_id,
        "all_passed": findings.get("overall_passed", False),
        "report_to_user": report,
        "status": "completed",
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Analyser decomposer CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--get-context", action="store_true")
    g.add_argument("--write-decomposition", action="store_true")
    g.add_argument("--review", action="store_true")
    g.add_argument("--write-review", action="store_true")

    p.add_argument("--session-id", required=True)
    p.add_argument("--sub-features", type=str)
    p.add_argument("--findings", type=str)
    p.add_argument("--handoff-message-id", type=int)
    args = p.parse_args()

    try:
        if args.get_context:
            result = cmd_get_decompose_context(args.session_id)
        elif args.write_decomposition:
            if not args.sub_features:
                raise AgentError("--sub-features required", "MISSING_ARG")
            result = cmd_write_decomposition(
                args.session_id, json.loads(args.sub_features),
                handoff_message_id=args.handoff_message_id,
            )
        elif args.review:
            result = cmd_get_review_context(args.session_id)
        else:
            if not args.findings:
                raise AgentError("--findings required", "MISSING_ARG")
            result = cmd_write_review(
                args.session_id, json.loads(args.findings),
                handoff_message_id=args.handoff_message_id,
            )
        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        sys.exit(1)


if __name__ == "__main__":
    main()
