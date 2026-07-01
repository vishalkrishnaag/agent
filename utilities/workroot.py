#!/usr/bin/env python3
"""
Resolves which directory a tool call should operate against.

Every file/QA/search/git-context tool needs to answer the same question:
"is this session working in an isolated worktree, or the main project root?"
This is the single place that answers it, so worktree isolation only has to be
wired correctly once instead of re-implemented per tool.

Priority: explicit worktree_path > session's recorded worktree_path > TARGET_PROJECT_ROOT.
"""

from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT


def resolve_root(session_id: str | None = None, worktree_path: str | None = None) -> Path:
    if worktree_path:
        return Path(worktree_path).resolve()
    if session_id:
        # Local import: avoids a module-load-time cycle with agent.communication.db,
        # which itself is imported by nearly every other agent module.
        from agent.communication import db
        session = db.get_session_by_id(session_id)
        wt = (session or {}).get("worktree_path")
        if wt:
            return Path(wt).resolve()
    return TARGET_PROJECT_ROOT
