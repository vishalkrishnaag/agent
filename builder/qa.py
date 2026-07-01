#!/usr/bin/env python3
"""
Run the project QA suite. Commands come from project_config — not hardcoded.
Defaults: make test / make vet / make lint (overridable per project).
"""

import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT  # sets sys.path
from agent.communication.db import get_project_config
from agent.utilities.workroot import resolve_root


def _run_command(raw_cmd: str, cwd: Path, timeout: int = 300) -> dict:
    """Run a shell command string using shlex.split for correct token handling."""
    parts = shlex.split(raw_cmd.strip())
    if not parts:
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}
    try:
        result = subprocess.run(
            parts, cwd=str(cwd), capture_output=True, text=True, timeout=timeout
        )
        return {
            "success": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": result.stdout[-4000:],
            "stderr": result.stderr[-4000:],
            "command": raw_cmd,
        }
    except subprocess.TimeoutExpired:
        return {"success": False, "returncode": -1, "stdout": "",
                "stderr": f"Timed out after {timeout}s", "command": raw_cmd}
    except FileNotFoundError as e:
        return {"success": False, "returncode": -1, "stdout": "",
                "stderr": str(e), "command": raw_cmd}


def run_qa(session_id: str, sub_feature_id: int) -> dict:
    """
    Run vet → lint → test in order, inside the session's worktree if it has one
    (falls back to the main project root otherwise).
    All commands read from project_config so they work for any project type.
    """
    root = resolve_root(session_id=session_id)
    vet_cmd  = get_project_config("qa_vet_command",  "make vet")
    lint_cmd = get_project_config("qa_lint_command", "make lint")
    test_cmd = get_project_config("qa_test_command", "make test")

    results = {}
    results["vet"]   = _run_command(vet_cmd,  root, timeout=120)
    results["lint"]  = _run_command(lint_cmd, root, timeout=120)
    results["tests"] = _run_command(test_cmd, root, timeout=300)

    return {
        "vet_passed":   results["vet"]["success"],
        "lint_passed":  results["lint"]["success"],
        "tests_passed": results["tests"]["success"],
        "all_passed":   all(r["success"] for r in results.values()),
        "details":      results,
        "commands_used": {
            "vet": vet_cmd, "lint": lint_cmd, "test": test_cmd,
        },
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--session-id", required=True)
    p.add_argument("--sub-feature-id", required=True, type=int)
    args = p.parse_args()
    print(json.dumps(run_qa(args.session_id, args.sub_feature_id)))


if __name__ == "__main__":
    main()
