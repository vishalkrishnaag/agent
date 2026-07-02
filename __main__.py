#!/usr/bin/env python3
"""
Single entry point for the Gini agent system.

    python -m agent status           # Print live session summary from SQLite DB

Every other capability (session lifecycle, decompose, QA, swagger/doc writing,
Redmine, git commit/push-approval) is its own CLI module — see:

    python -m agent.builder.main --help
    python -m agent.builder.qa --help
    python -m agent.builder.swagger --help
    python -m agent.builder.feature_writer --help
    python -m agent.analyser.decomposer.main --help
    python -m agent.analyser.researcher.main --help
    python -m agent.analyser.manager.main --help
    python -m agent.utilities.redmine --help
    python -m agent.utilities.git_agent --help
    python -m agent.utilities.codebase_scanner --help

When run as `python -m agent`, Python adds the parent of agent/ to sys.path,
so all agent.* imports work without any manual path manipulation here.
"""

import argparse
import json
import sys


def _cmd_status(_args) -> None:
    from agent.communication import db

    db.init_db()
    sessions = db.get_sessions_summary()
    cache = db.get_cache_summary()
    pending_push_approvals = db.list_push_approvals(status="pending")
    print(json.dumps({
        "sessions": sessions,
        "cache": cache,
        "pending_push_approvals": pending_push_approvals,
    }, indent=2, default=str))


def main() -> None:
    p = argparse.ArgumentParser(
        prog="python -m agent",
        description="Gini Agent System — unified entry point",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n  python -m agent status               # show session DB\n",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Print session + cache summary from SQLite DB")

    args = p.parse_args()
    {"status": _cmd_status}[args.command](args)


if __name__ == "__main__":
    main()
