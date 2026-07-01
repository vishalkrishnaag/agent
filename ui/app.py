#!/usr/bin/env python3
"""
Agent dashboard HTTP server.
Serves a real-time HTML dashboard at http://localhost:7788

Run:
    python agent/ui/app.py
    python agent/ui/app.py --port 8080

The dashboard reads directly from the SQLite DB (agent/communication/session.db)
and pushes live updates via Server-Sent Events every 2 seconds.
It is completely independent of the MCP server — both can run simultaneously.
"""

import asyncio
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path

from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.requests import Request
from sse_starlette.sse import EventSourceResponse
import uvicorn

from agent.communication import db

# ── Load the HTML template once at startup ────────────────────────────────────

_HTML_PATH = Path(__file__).parent / "dashboard.html"


def _load_html() -> str:
    if _HTML_PATH.exists():
        return _HTML_PATH.read_text(encoding="utf-8")
    return "<h1>dashboard.html not found</h1>"


# ── State builder — one call, one connection ──────────────────────────────────

def _build_state() -> dict:
    sessions = db.get_sessions_summary()
    cache = db.get_cache_summary()
    config = db.list_project_config()
    push_approvals = db.list_push_approvals()
    pending_approvals = [a for a in push_approvals if a["status"] == "pending"]
    return {
        "project_root": config.get("project_root", str(_root)),
        "project_name": Path(config.get("project_root", str(_root))).name,
        "sessions": sessions,
        "cache": cache,
        "config": config,
        "push_approvals": push_approvals,
        "stats": {
            "total": len(sessions),
            "active": sum(1 for s in sessions if s["status"] not in ("completed",)),
            "completed": sum(1 for s in sessions if s["status"] == "completed"),
            "failed": sum(1 for s in sessions if "failed" in s.get("status", "")),
            "pending_push_approvals": len(pending_approvals),
        },
        "last_updated": datetime.utcnow().isoformat() + "Z",
    }


# ── Routes ────────────────────────────────────────────────────────────────────

async def homepage(request: Request):
    html = _load_html()
    return HTMLResponse(html)


async def api_state(request: Request):
    return Response(json.dumps(_build_state(), default=str), media_type="application/json")


async def api_session_detail(request: Request):
    session_id = request.path_params["session_id"]
    result = db.get_session_full(session_id)
    if not result:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return Response(json.dumps(result, default=str), media_type="application/json")


async def api_push_approvals(request: Request):
    """List push approvals, optionally filtered by status query param."""
    status = request.query_params.get("status")
    session_id = request.query_params.get("session_id")
    approvals = db.list_push_approvals(session_id=session_id, status=status)
    return Response(
        json.dumps({"approvals": approvals, "count": len(approvals)}, default=str),
        media_type="application/json",
    )


async def sse_events(request: Request):
    async def generator():
        while True:
            if await request.is_disconnected():
                break
            state = _build_state()
            yield {"data": json.dumps(state, default=str)}
            await asyncio.sleep(2)  # push update every 2 s

    return EventSourceResponse(generator())


# ── App ───────────────────────────────────────────────────────────────────────

app = Starlette(routes=[
    Route("/",                          homepage),
    Route("/api/state",                 api_state),
    Route("/api/sessions/{session_id}", api_session_detail),
    Route("/api/push-approvals",        api_push_approvals),
    Route("/events",                    sse_events),
])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agent dashboard server")
    parser.add_argument("--port", type=int, default=7788)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    args = parser.parse_args()

    db.init_db()
    print(f"Agent dashboard: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
