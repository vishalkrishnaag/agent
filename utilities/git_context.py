#!/usr/bin/env python3
"""
Git context utility — provides commit history, branch info, and change summaries
using gitpython. Used by the MCP server to give Claude awareness of recent project changes
before starting or continuing a feature implementation.
"""

import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.utilities.workroot import resolve_root


def get_git_context(max_commits: int = 15, path_filter: str = None,
                     session_id: str | None = None) -> dict:
    """
    Return branch, recent commits with changed files, and current working-tree status
    for the session's worktree if it has one, otherwise the main project root.
    path_filter: if set, only commits touching this path prefix are included.
    """
    try:
        from git import Repo, InvalidGitRepositoryError
    except ImportError:
        raise AgentError("gitpython not installed. Run: pip install gitpython", "DEPENDENCY_MISSING")

    root = resolve_root(session_id=session_id)
    try:
        repo = Repo(root)
    except Exception:
        raise AgentError("Not a git repository or git is unavailable", "NOT_GIT_REPO")

    try:
        branch = repo.active_branch.name
    except TypeError:
        branch = repo.head.commit.hexsha[:8]  # detached HEAD

    # Recent commits
    commits = []
    kwargs = {"max_count": max_commits}
    if path_filter:
        kwargs["paths"] = path_filter

    for commit in repo.iter_commits(**kwargs):
        files = list(commit.stats.files.keys())
        commits.append({
            "hash": commit.hexsha[:8],
            "message": commit.message.strip().splitlines()[0],  # subject line only
            "author": commit.author.name,
            "date": commit.committed_datetime.isoformat(),
            "files_changed": files[:30],  # cap to avoid huge responses
            "files_count": len(files),
        })

    # Working-tree status
    try:
        diff_unstaged = [item.a_path for item in repo.index.diff(None)]
        diff_staged   = [item.a_path for item in repo.index.diff("HEAD")]
        untracked     = list(repo.untracked_files)[:20]
    except Exception:
        diff_unstaged = diff_staged = untracked = []

    # Files changed relative to main/master
    try:
        base = "main" if "main" in repo.heads else "master"
        merge_base = repo.merge_base(branch, base)
        if merge_base:
            branch_diff = [item.a_path for item in merge_base[0].diff(repo.head.commit)][:50]
        else:
            branch_diff = []
    except Exception:
        branch_diff = []

    return {
        "branch": branch,
        "recent_commits": commits,
        "staged_files": diff_staged,
        "unstaged_changes": diff_unstaged,
        "untracked_files": untracked,
        "branch_changes_vs_main": branch_diff,
        "commit_count": len(commits),
    }


def get_file_history(file_path: str, max_commits: int = 10,
                      session_id: str | None = None) -> dict:
    """Return commit history for a specific file — useful before editing it."""
    try:
        from git import Repo
    except ImportError:
        raise AgentError("gitpython not installed", "DEPENDENCY_MISSING")

    root = resolve_root(session_id=session_id)
    try:
        repo = Repo(root)
    except Exception:
        raise AgentError("Not a git repository", "NOT_GIT_REPO")

    commits = []
    for commit in repo.iter_commits(paths=file_path, max_count=max_commits):
        commits.append({
            "hash": commit.hexsha[:8],
            "message": commit.message.strip().splitlines()[0],
            "author": commit.author.name,
            "date": commit.committed_datetime.isoformat(),
        })

    return {
        "file": file_path,
        "commits": commits,
    }
