#!/usr/bin/env python3
"""
Git Agent — commit + push-approval helpers, run against the project root directly
(no worktrees, no session_id path indirection).

Design rules:
- NEVER push to protected branches (master, main, staging, stage, prod, etc.)
- Commit format: #{ticket_id} - {short description} [{commit_type}]
  For sub-tasks, always use the PARENT FEATURE ticket_id, not the sub-task id.
- Push requires human approval stored in push_approvals DB table.
- No Co-authored-by trailers in commit messages.
- Protected branch list is configurable via project_config.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT as _troot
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


# ── Status / read operations ───────────────────────────────────────────────────

def git_status() -> dict:
    """Working tree status for the project root."""
    cwd = _troot
    branch = _current_branch(cwd)
    _, status_out, _ = _run(["status", "--porcelain"], cwd)
    _, staged_stat, _ = _run(["diff", "--cached", "--stat"], cwd)
    _, unstaged_stat, _ = _run(["diff", "--stat"], cwd)
    _, log_out, _ = _run(["log", "--oneline", "-10"], cwd)

    changed_files = [l[3:].strip() for l in status_out.splitlines() if l.strip()]
    return {
        "branch": branch,
        "project_root": str(cwd),
        "changed_files": changed_files,
        "staged_stat": staged_stat,
        "unstaged_stat": unstaged_stat,
        "recent_commits": [l for l in log_out.splitlines() if l],
        "clean": not bool(changed_files),
    }


def git_pull(remote: str = "origin") -> dict:
    """Pull latest changes. Blocked on protected branches."""
    cwd = _troot
    branch = _current_branch(cwd)
    if branch in _protected():
        raise AgentError(
            f"Pulling into protected branch '{branch}' via agent is blocked. Checkout a feature branch.",
            "PROTECTED_BRANCH",
        )
    out = _ok(["pull", remote, branch, "--ff-only"], cwd, timeout=60)
    return {"pulled": True, "branch": branch, "remote": remote, "output": out}


def git_log_for_ticket(ticket_id: str) -> dict:
    """
    Return all commits whose message begins with #{ticket_id}.
    Useful for feature tracing and cherry-pick lists.
    """
    cwd = _troot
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

    cwd = _troot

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
    remote: str = "origin",
) -> dict:
    """
    Validate and register a push request for MANUAL human approval.
    Requires review_summary — caller must review the diff before requesting push.
    Returns approval_id; human must call confirm_push to proceed.

    Blocked if: branch is protected, or there are no unpushed commits.
    """
    from agent.communication import db

    cwd = _troot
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
            "Run agent.analyser.decomposer.main --review and summarise findings before requesting push.",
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
            "The user must review and ask for 'agent.utilities.git_agent --push-confirm "
            f"{approval_id}' to proceed, or '--push-reject {approval_id}' to cancel."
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

    cwd = _troot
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


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Git agent CLI — commit format + push-approval gate")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--pull", action="store_true")
    g.add_argument("--log-ticket", type=str, metavar="TICKET_ID")
    g.add_argument("--commit", action="store_true")
    g.add_argument("--push-request", action="store_true")
    g.add_argument("--push-confirm", type=int, metavar="APPROVAL_ID")
    g.add_argument("--push-reject", type=int, metavar="APPROVAL_ID")
    g.add_argument("--list-push-approvals", action="store_true")

    p.add_argument("--ticket-id", type=str, help="Feature ticket ID (commit prefix)")
    p.add_argument("--description", type=str)
    p.add_argument("--commit-type", type=str, choices=sorted(COMMIT_TYPES))
    p.add_argument("--files", type=str, help="JSON array of paths to stage (omit = git add -u)")
    p.add_argument("--session-id", type=str)
    p.add_argument("--review-summary", type=str)
    p.add_argument("--remote", type=str, default="origin")
    p.add_argument("--reviewer-notes", type=str, default="")
    p.add_argument("--reason", type=str, default="")
    args = p.parse_args()

    try:
        if args.status:
            result = git_status()
        elif args.pull:
            result = git_pull(remote=args.remote)
        elif args.log_ticket:
            result = git_log_for_ticket(args.log_ticket)
        elif args.commit:
            if not (args.ticket_id and args.description and args.commit_type):
                raise AgentError("--ticket-id, --description, --commit-type required", "MISSING_ARG")
            files = json.loads(args.files) if args.files else None
            result = git_commit(args.ticket_id, args.description, args.commit_type, files=files)
        elif args.push_request:
            if not (args.session_id and args.review_summary):
                raise AgentError("--session-id and --review-summary required", "MISSING_ARG")
            result = request_push(args.session_id, args.review_summary, remote=args.remote)
        elif args.push_confirm is not None:
            result = confirm_push(args.push_confirm, reviewer_notes=args.reviewer_notes)
        elif args.push_reject is not None:
            result = reject_push(args.push_reject, reason=args.reason)
        elif args.list_push_approvals:
            from agent.communication import db
            result = {"approvals": db.list_push_approvals(
                session_id=args.session_id, status=None,
            )}

        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        sys.exit(1)


if __name__ == "__main__":
    main()
