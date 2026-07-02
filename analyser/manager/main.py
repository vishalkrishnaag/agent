#!/usr/bin/env python3
"""
Analyser — Manager module.
Decision maker for builder doubts and standalone management calls.
Does NOT change sessions.status — operates on agent_messages and analyser_data only.

Library functions return dicts and raise AgentError on failure.
CLI main() wraps them with print/exit.
"""

import argparse
import json
import sys

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.communication import db


# ── Doubt resolution (called by builder mid-implementation) ────────────────────

def cmd_register_doubt(session_id: str, question: str, context: str = "") -> dict:
    """
    Builder has a question it cannot resolve alone.
    Writes a doubt message builder→analyser.manager.
    Returns doubt_message_id for use with cmd_write_decision.
    """
    msg_id = db.send_message(
        session_id=session_id,
        from_agent="builder",
        to_agent="analyser.manager",
        message_type="doubt",
        payload={"question": question, "context": context},
    )
    return {
        "doubt_registered": True,
        "doubt_message_id": msg_id,
        "session_id": session_id,
        "question": question,
        "instruction": (
            "Read the question above. Reason about codebase constraints, CLAUDE.md rules, "
            "and existing patterns. Then run agent.analyser.manager.main --write-decision "
            "with your decision."
        ),
    }


def cmd_write_decision(message_id: int, decision: dict) -> dict:
    """
    Write the manager's decision back to builder via agent_messages.
    decision format: {"decision": "...", "rationale": "...", "guard_rails": ["..."]}
    """
    msg = db.get_message(message_id)
    if not msg:
        raise AgentError(f"Doubt message {message_id} not found", "MESSAGE_NOT_FOUND")

    db.mark_message(message_id, "read")
    db.mark_message(message_id, "processed")

    session_id = msg["session_id"]

    db.insert_analyser_data(
        session_id=session_id,
        module="manager",
        phase="manage",
        input_context=msg["payload"],
        output=json.dumps(decision),
        report_to_user=decision.get("decision", ""),
    )

    reply_id = db.send_message(
        session_id=session_id,
        from_agent="analyser.manager",
        to_agent="builder",
        message_type="decision",
        payload=decision,
    )

    return {
        "decision_written": True,
        "reply_message_id": reply_id,
        "session_id": session_id,
        "decision": decision.get("decision", ""),
        "rationale": decision.get("rationale", ""),
        "guard_rails": decision.get("guard_rails", []),
    }


# ── Standalone management (called by user via /analyse.manage) ─────────────────

def cmd_standalone(question: str, decision: dict, session_id: str = None) -> dict:
    """Record a standalone manager decision without a session context."""
    if session_id:
        db.insert_analyser_data(
            session_id=session_id,
            module="manager",
            phase="manage",
            input_context=json.dumps({"question": question, "standalone": True}),
            output=json.dumps(decision),
            report_to_user=decision.get("decision", ""),
        )

    return {
        "saved": True,
        "session_id": session_id,
        "decision": decision.get("decision", ""),
        "rationale": decision.get("rationale", ""),
        "guard_rails": decision.get("guard_rails", []),
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Analyser manager CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--doubt", action="store_true")
    g.add_argument("--write-decision", action="store_true")
    g.add_argument("--standalone", action="store_true")

    p.add_argument("--session-id", type=str)
    p.add_argument("--question", type=str)
    p.add_argument("--context", type=str, default="")
    p.add_argument("--message-id", type=int)
    p.add_argument("--decision", type=str, default="{}")
    args = p.parse_args()

    try:
        if args.doubt:
            if not (args.session_id and args.question):
                raise AgentError("--session-id and --question required", "MISSING_ARG")
            result = cmd_register_doubt(args.session_id, args.question, args.context)
        elif args.write_decision:
            if not args.message_id:
                raise AgentError("--message-id required", "MISSING_ARG")
            result = cmd_write_decision(args.message_id, json.loads(args.decision))
        else:
            if not args.question:
                raise AgentError("--question required", "MISSING_ARG")
            result = cmd_standalone(args.question, json.loads(args.decision), args.session_id)
        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        sys.exit(1)


if __name__ == "__main__":
    main()
