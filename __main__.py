#!/usr/bin/env python3
"""
Single entry point for the Gini agent system.

    python -m agent mcp              # MCP stdio server — auto-started by Claude Code via .mcp.json
    python -m agent dashboard        # Dashboard UI at http://localhost:7788
    python -m agent dashboard --port 8080 --host 0.0.0.0
    python -m agent test             # End-to-end tool-chain smoke test
    python -m agent status           # Print live session summary from SQLite DB

When run as `python -m agent`, Python adds the parent of agent/ to sys.path,
so all agent.* imports work without any manual path manipulation here.
"""

import argparse
import asyncio
import sys


def _cmd_mcp(_args) -> None:
    print(
        "gini-agent: MCP stdio server starting — waiting for Claude Code connection…",
        file=sys.stderr,
    )
    from agent.server import _run  # noqa: PLC0415
    asyncio.run(_run())


def _cmd_dashboard(args) -> None:
    import uvicorn
    from agent.communication import db
    from agent.ui.app import app

    db.init_db()
    print(f"gini-agent: dashboard → http://{args.host}:{args.port}", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


def _cmd_test(_args) -> None:
    import runpy
    from pathlib import Path

    runpy.run_path(str(Path(__file__).parent / "mcp_test.py"), run_name="__main__")


def _cmd_status(_args) -> None:
    import json
    from agent.communication import db

    db.init_db()
    sessions = db.get_sessions_summary()
    cache = db.get_cache_summary()
    print(json.dumps({"sessions": sessions, "cache": cache}, indent=2, default=str))


def main() -> None:
    p = argparse.ArgumentParser(
        prog="python -m agent",
        description="Gini Agent System — unified entry point",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python -m agent mcp                  # start MCP server\n"
            "  python -m agent dashboard            # open UI at :7788\n"
            "  python -m agent dashboard --port 9000\n"
            "  python -m agent test                 # smoke-test tool chain\n"
            "  python -m agent status               # show session DB\n"
        ),
    )
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("mcp", help="Start MCP stdio server (normally auto-started by Claude Code)")

    dash = sub.add_parser("dashboard", help="Start dashboard HTTP server")
    dash.add_argument("--port", type=int, default=7788, help="HTTP port (default: 7788)")
    dash.add_argument("--host", type=str, default="127.0.0.1", help="Bind host (default: 127.0.0.1)")

    sub.add_parser("test", help="Run end-to-end MCP tool-chain smoke test")
    sub.add_parser("status", help="Print session + cache summary from SQLite DB")

    args = p.parse_args()
    {"mcp": _cmd_mcp, "dashboard": _cmd_dashboard, "test": _cmd_test, "status": _cmd_status}[
        args.command
    ](args)


if __name__ == "__main__":
    main()
