#!/usr/bin/env python3
"""
Single entry point for the Gini agent system.

    python -m agent status           # Print live session summary from SQLite DB

Every other capability is its own flat CLI module — see:

    python -m agent.state --help
    python -m agent.qa --help
    python -m agent.swagger --help
    python -m agent.docs_writer --help
    python -m agent.redmine --help
    python -m agent.git_agent --help
    python -m agent.researcher --help

When run as `python -m agent`, Python adds the parent of agent/ to sys.path,
so all agent.* imports work without any manual path manipulation here.
"""

import argparse
import json


def _cmd_status(_args) -> None:
    from agent import state

    state.init_db()
    print(json.dumps({
        "sessions": state.get_sessions_summary(),
        "pending_push_approvals": state.list_push_approvals(status="pending"),
    }, indent=2, default=str))


def main() -> None:
    p = argparse.ArgumentParser(
        prog="python -m agent",
        description="Gini Agent System — unified entry point",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n  python -m agent status               # show session DB\n",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Print session + push-approval summary from SQLite DB")

    args = p.parse_args()
    {"status": _cmd_status}[args.command](args)


if __name__ == "__main__":
    main()
