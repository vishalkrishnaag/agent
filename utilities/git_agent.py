#!/usr/bin/env python3
"""
Git Agent — all git operations for the MCP server.

Design rules:
- NEVER push to protected branches (master, main, staging, stage, prod, etc.)
- Commit format: #{ticket_id} - {short description} [{commit_type}]
  For sub-tasks, always use the PARENT FEATURE ticket_id, not the sub-task id.
- Push requires human approval stored in push_approvals DB table.
- No Co-authored-by trailers in commit messages.
- Worktrees provide per-session isolation for parallel feature work.
- Protected branch list is configurable via project_config.
"""

import json
import os
import subprocess
from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT as _troot, AGENT_WORKTREES_DIR
from agent.communication.db import AgentError, get_project_config

# ── Constants ──────────────────────────────────────────────────────────────────

DEFAULT_PROTECTED_BRANCHES: frozenset[str] = frozenset({
    "master", "main", "staging", "stage",
    "prod", "production", "release", "develop", "dev",
})

COMMIT_TYPES: frozenset[str] = frozenset({
    "feature", "bug-fixed", "review-fixes", "refactor",
    "chore", "docs", "test", "hotfix", "wip",
})


# ── Helpers ────────────────────────────────────────────────────────────────────

def _protected() -> set[str]:
    """Merge default protected branches with project_config overrides."""
    cfg = get_project_config("git_protected_branches", "")
    extra = {b.strip() for b in cfg.split(",") if b.strip()} if cfg else set()
    return set(DEFAULT_PROTECTED_BRANCHES) | extra


def _run(args: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str, str]:
    try:
        r = subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        # rstrip only — `git status --porcelain` and `git diff --stat` use a
        # meaningful leading space on unstaged/untracked lines (e.g. " M path").
        # A blanket .strip() eats that space off the first line and truncates
        # the first file name by one character when parsed positionally below.
        return r.returncode, r.stdout.rstrip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        raise AgentError(f"git {args[0]} timed out after {timeout}s", "GIT_TIMEOUT")
    except FileNotFoundError:
        raise AgentError("git not found in PATH", "GIT_NOT_FOUND")


def _ok(args: list[str], cwd: Path, timeout: int = 30) -> str:
    rc, out, err = _run(args, cwd, timeout)
    if rc != 0:
        raise AgentError(f"git {args[0]} failed: {err or out}", "GIT_ERROR")
    return out


def _current_branch(cwd: Path) -> str:
    rc, branch, _ = _run(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    if rc != 0:
        raise AgentError("Cannot determine current branch", "GIT_ERROR")
    return branch


def _resolve_cwd(worktree_path: str | None) -> Path:
    """Use worktree_path if given; fall back to target project root."""
    return Path(worktree_path) if worktree_path else _troot


# ── Worktree operations ────────────────────────────────────────────────────────

def list_worktrees() -> dict:
    """List all git worktrees for the target project."""
    rc, out, err = _run(["worktree", "list", "--porcelain"], _troot)
    if rc != 0:
        raise AgentError(f"git worktree list failed: {err}", "GIT_ERROR")

    worktrees: list[dict] = []
    cur: dict = {}
    for line in out.splitlines():
        if line.startswith("worktree "):
            if cur:
                worktrees.append(cur)
            cur = {"path": line[9:]}
        elif line.startswith("HEAD "):
            cur["head"] = line[5:]
        elif line.startswith("branch "):
            cur["branch"] = line[7:].replace("refs/heads/", "")
        elif line == "bare":
            cur["bare"] = True
    if cur:
        worktrees.append(cur)

    return {"worktrees": worktrees, "count": len(worktrees)}


def create_worktree(session_id: str, branch_name: str, base_branch: str = "main") -> dict:
    """
    Create a git worktree for a session under AGENT_WORKTREES_DIR/{session_id}/.
    Creates branch_name from base_branch if it does not already exist.
    """
    protected = _protected()
    if branch_name in protected:
        raise AgentError(
            f"Branch '{branch_name}' is protected. Use a feature branch like 'feature/{branch_name}'.",
            "PROTECTED_BRANCH",
        )

    wt_dir = AGENT_WORKTREES_DIR / session_id
    if wt_dir.exists():
        raise AgentError(
            f"Worktree for session {session_id} already exists at {wt_dir}",
            "WORKTREE_EXISTS",
        )
    AGENT_WORKTREES_DIR.mkdir(parents=True, exist_ok=True)

    # Fetch base branch to make sure it's current
    _run(["fetch", "origin", base_branch], _troot, timeout=60)

    # Create worktree on a new branch from origin/base or local base
    rc, _, _ = _run(["rev-parse", "--verify", branch_name], _troot)
    branch_exists = rc == 0

    if branch_exists:
        _ok(["worktree", "add", str(wt_dir), branch_name], _troot)
    else:
        rc2, _, _ = _run(["rev-parse", "--verify", f"origin/{base_branch}"], _troot)
        ref = f"origin/{base_branch}" if rc2 == 0 else base_branch
        _ok(["worktree", "add", "-b", branch_name, str(wt_dir), ref], _troot)

    return {
        "created": True,
        "session_id": session_id,
        "worktree_path": str(wt_dir),
        "branch": branch_name,
        "base_branch": base_branch,
    }


def remove_worktree(session_id: str, worktree_path: str, force: bool = False) -> dict:
    """Remove a session worktree and prune the worktree list."""
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(worktree_path)
    _ok(args, _troot)
    _run(["worktree", "prune"], _troot)

    return {"removed": True, "session_id": session_id, "worktree_path": worktree_path}


# ── Status / read operations ───────────────────────────────────────────────────

def git_status(worktree_path: str | None = None) -> dict:
    """Working tree status for a worktree (or the main project root)."""
    cwd = _resolve_cwd(worktree_path)
    branch = _current_branch(cwd)
    _, status_out, _ = _run(["status", "--porcelain"], cwd)
    _, staged_stat, _ = _run(["diff", "--cached", "--stat"], cwd)
    _, unstaged_stat, _ = _run(["diff", "--stat"], cwd)
    _, log_out, _ = _run(["log", "--oneline", "-10"], cwd)

    changed_files = [l[3:].strip() for l in status_out.splitlines() if l.strip()]
    return {
        "branch": branch,
        "worktree_path": str(cwd),
        "changed_files": changed_files,
        "staged_stat": staged_stat,
        "unstaged_stat": unstaged_stat,
        "recent_commits": [l for l in log_out.splitlines() if l],
        "clean": not bool(changed_files),
    }


def git_pull(worktree_path: str | None = None, remote: str = "origin") -> dict:
    """Pull latest changes in a worktree. Blocked on protected branches."""
    cwd = _resolve_cwd(worktree_path)
    branch = _current_branch(cwd)
    if branch in _protected():
        raise AgentError(
            f"Pulling into protected branch '{branch}' via agent is blocked. Checkout a feature branch.",
            "PROTECTED_BRANCH",
        )
    out = _ok(["pull", remote, branch, "--ff-only"], cwd, timeout=60)
    return {"pulled": True, "branch": branch, "remote": remote, "output": out}


def git_log_for_ticket(ticket_id: str, worktree_path: str | None = None) -> dict:
    """
    Return all commits whose message begins with #{ticket_id}.
    Useful for feature tracing and cherry-pick lists.
    """
    cwd = _resolve_cwd(worktree_path)
    prefix = f"#{ticket_id}" if not ticket_id.startswith("#") else ticket_id
    _, out, _ = _run(["log", "--oneline", "--all", f"--grep={prefix}"], cwd)
    commits = []
    for line in out.splitlines():
        if line.strip():
            parts = line.split(" ", 1)
            commits.append({"hash": parts[0], "message": parts[1] if len(parts) > 1 else ""})
    return {
        "ticket_id": ticket_id,
        "commits": commits,
        "count": len(commits),
        "note": "Use hashes for cherry-pick: git cherry-pick <hash>",
    }


# ── Write operations ───────────────────────────────────────────────────────────

def git_commit(
    ticket_id: str,
    description: str,
    commit_type: str,
    worktree_path: str | None = None,
    files: list[str] | None = None,
) -> dict:
    """
    Stage files and commit with standard format:
      #{ticket_id} - {description} [{commit_type}]

    ticket_id should be the FEATURE ticket, not a sub-task ticket.
    If files is None/empty, stages all tracked modifications (git add -u).
    Never adds Co-authored-by trailers.
    """
    if commit_type not in COMMIT_TYPES:
        raise AgentError(
            f"commit_type '{commit_type}' invalid. Valid: {sorted(COMMIT_TYPES)}",
            "INVALID_COMMIT_TYPE",
        )

    cwd = _resolve_cwd(worktree_path)

    if files:
        for f in files:
            _ok(["add", f], cwd)
    else:
        _ok(["add", "-u"], cwd)

    rc, staged_stat, _ = _run(["diff", "--cached", "--stat"], cwd)
    if not staged_stat.strip():
        raise AgentError("Nothing staged to commit — stage files first.", "NOTHING_TO_COMMIT")

    prefix = f"#{ticket_id}" if not str(ticket_id).startswith("#") else ticket_id
    message = f"{prefix} - {description.strip()} [{commit_type}]"

    _ok(["commit", "-m", message], cwd)
    _, commit_hash, _ = _run(["rev-parse", "HEAD"], cwd)

    return {
        "committed": True,
        "commit_hash": commit_hash[:8] if commit_hash else "",
        "message": message,
        "staged_stat": staged_stat,
    }


# ── Push approval flow ─────────────────────────────────────────────────────────

def request_push(
    session_id: str,
    review_summary: str,
    worktree_path: str | None = None,
    remote: str = "origin",
) -> dict:
    """
    Validate and register a push request for MANUAL human approval.
    Requires review_summary — caller must review the diff before requesting push.
    Returns approval_id; human must call confirm_push to proceed.

    Blocked if: branch is protected, or there are no unpushed commits.
    """
    from agent.communication import db

    cwd = _resolve_cwd(worktree_path)
    branch = _current_branch(cwd)

    if branch in _protected():
        raise AgentError(
            f"Branch '{branch}' is protected: {sorted(_protected())}. "
            "Create a feature branch first.",
            "PROTECTED_BRANCH",
        )

    if not review_summary or len(review_summary.strip()) < 20:
        raise AgentError(
            "review_summary is required and must be at least 20 characters. "
            "Run agent_get_review_context and summarise findings before requesting push.",
            "REVIEW_REQUIRED",
        )

    # Count unpushed commits
    rc, ahead_out, _ = _run(["rev-list", "--count", f"origin/{branch}..HEAD"], cwd)
    if rc != 0:
        # origin branch may not exist yet — count all local commits
        rc2, count_out, _ = _run(["rev-list", "--count", "HEAD"], cwd)
        ahead = int(count_out) if rc2 == 0 and count_out.isdigit() else 0
    else:
        ahead = int(ahead_out) if ahead_out.isdigit() else 0

    if ahead == 0:
        raise AgentError("No unpushed commits on this branch.", "NOTHING_TO_PUSH")

    # Collect commit list that would be pushed
    _, log_out, _ = _run(["log", "--oneline", f"origin/{branch}..HEAD"], cwd)
    if not log_out:
        _, log_out, _ = _run(["log", "--oneline", "-20"], cwd)
    commits_to_push = [l for l in log_out.splitlines() if l]

    # Collect diff stat for the approval record
    _, diff_stat, _ = _run(["diff", f"origin/{branch}..HEAD", "--stat"], cwd)

    _, commit_hash, _ = _run(["rev-parse", "HEAD"], cwd)

    approval_id = db.create_push_approval(
        session_id=session_id,
        branch=branch,
        remote=remote,
        commit_hash=commit_hash[:8] if commit_hash else "",
        commits_summary=json.dumps(commits_to_push),
        diff_stat=diff_stat,
        review_summary=review_summary,
    )

    return {
        "approval_requested": True,
        "approval_id": approval_id,
        "session_id": session_id,
        "branch": branch,
        "remote": remote,
        "commits_count": ahead,
        "commits_to_push": commits_to_push,
        "diff_stat": diff_stat,
        "instruction": (
            f"Push to '{remote}/{branch}' is PENDING HUMAN APPROVAL (approval_id={approval_id}). "
            "The user must review and call agent_git_push_confirm to proceed, "
            "or agent_git_push_reject to cancel."
        ),
    }


def confirm_push(approval_id: int, reviewer_notes: str = "") -> dict:
    """Execute a push after human approval. Performs a final protected-branch check."""
    from agent.communication import db

    approval = db.get_push_approval(approval_id)
    if not approval:
        raise AgentError(f"Push approval {approval_id} not found.", "NOT_FOUND")
    if approval["status"] != "pending":
        raise AgentError(
            f"Approval {approval_id} is already '{approval['status']}'. Cannot re-confirm.",
            "ALREADY_PROCESSED",
        )

    session = db.get_session_by_id(approval["session_id"])
    wt_path = (session or {}).get("worktree_path") or None
    cwd = _resolve_cwd(wt_path)

    branch = approval["branch"]
    if branch in _protected():
        db.update_push_approval(approval_id, "rejected", "Protected branch — blocked at confirm time.")
        raise AgentError(f"Branch '{branch}' is protected. Push rejected.", "PROTECTED_BRANCH")

    out = _ok(["push", approval["remote"], branch, "--set-upstream"], cwd, timeout=120)
    db.update_push_approval(approval_id, "pushed", reviewer_notes)

    return {
        "pushed": True,
        "approval_id": approval_id,
        "branch": branch,
        "remote": approval["remote"],
        "output": out,
    }


def reject_push(approval_id: int, reason: str = "") -> dict:
    """Reject a pending push approval."""
    from agent.communication import db

    approval = db.get_push_approval(approval_id)
    if not approval:
        raise AgentError(f"Push approval {approval_id} not found.", "NOT_FOUND")
    if approval["status"] != "pending":
        raise AgentError(
            f"Approval {approval_id} is already '{approval['status']}'.",
            "ALREADY_PROCESSED",
        )
    db.update_push_approval(approval_id, "rejected", reason)
    return {"rejected": True, "approval_id": approval_id, "reason": reason}
