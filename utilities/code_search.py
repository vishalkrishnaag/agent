#!/usr/bin/env python3
"""
Code search utility — regex search across the project codebase.
Used by the MCP server so Claude can find symbols, patterns, and references
without needing shell access.

Falls back to pure-Python search if ripgrep is not available.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.utilities.workroot import resolve_root

# File extensions to search by default — avoids binary and generated files
_DEFAULT_EXTENSIONS = {
    ".go", ".ts", ".tsx", ".js", ".jsx", ".py",
    ".sql", ".yaml", ".yml", ".json", ".md", ".toml",
}

_SKIP_DIRS = {
    "node_modules", ".git", "vendor", "__pycache__", ".venv",
    "dist", "build", ".next", "coverage",
}


def search_code(
    pattern: str,
    folder: str = "",
    file_glob: str = "",
    extensions: list[str] | None = None,
    max_results: int = 100,
    context_lines: int = 0,
    case_sensitive: bool = False,
    session_id: str | None = None,
) -> dict:
    """
    Search project files for pattern (regex). Returns matching lines with file+line info.

    Args:
        pattern:       Regex pattern to search for.
        folder:        Sub-folder to restrict search (relative to project root). Empty = whole project.
        file_glob:     Glob pattern e.g. "**/*.go". Overrides extensions filter if set.
        extensions:    List of extensions to include e.g. [".go", ".ts"]. Default: all common types.
        max_results:   Cap on number of matches returned.
        context_lines: Lines of context to include before/after each match.
        case_sensitive: Default False.
        session_id:    If set and the session has a worktree, search there instead of the main root.
    """
    root = resolve_root(session_id=session_id)

    # Try ripgrep first (much faster on large codebases)
    rg_result = _rg_search(pattern, folder, file_glob, extensions, max_results, case_sensitive, root)
    if rg_result is not None:
        return rg_result

    # Fall back to Python search
    return _py_search(pattern, folder, file_glob, extensions, max_results, context_lines, case_sensitive, root)


def _rg_search(pattern, folder, file_glob, extensions, max_results, case_sensitive, root: Path) -> dict | None:
    """Attempt ripgrep search. Returns None if rg not available."""
    try:
        cmd = ["rg", "--json", "-m", str(max_results)]
        if not case_sensitive:
            cmd.append("-i")
        if file_glob:
            cmd += ["--glob", file_glob]
        elif extensions:
            for ext in extensions:
                cmd += ["--glob", f"*{ext}"]
        else:
            for ext in _DEFAULT_EXTENSIONS:
                cmd += ["--glob", f"*{ext}"]

        search_root = str(root / folder) if folder else str(root)
        cmd += ["--", pattern, search_root]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)

        matches = []
        for line in result.stdout.splitlines():
            try:
                obj = json.loads(line)
                if obj.get("type") == "match":
                    data = obj["data"]
                    matches.append({
                        "file": str(Path(data["path"]["text"]).relative_to(root)),
                        "line": data["line_number"],
                        "text": data["lines"]["text"].rstrip("\n"),
                    })
                    if len(matches) >= max_results:
                        break
            except (json.JSONDecodeError, KeyError):
                continue

        return {
            "pattern": pattern,
            "matches": matches,
            "match_count": len(matches),
            "truncated": len(matches) >= max_results,
            "engine": "ripgrep",
        }
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None


def _py_search(pattern, folder, file_glob, extensions, max_results, context_lines, case_sensitive, root: Path) -> dict:
    """Pure-Python regex search."""
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        raise AgentError(f"Invalid regex pattern: {exc}", "INVALID_REGEX")

    search_root = root / folder if folder else root

    if file_glob:
        candidate_files = list(search_root.glob(file_glob))
    else:
        exts = set(extensions) if extensions else _DEFAULT_EXTENSIONS
        candidate_files = [
            f for f in search_root.rglob("*")
            if f.is_file()
            and f.suffix in exts
            and not any(skip in f.parts for skip in _SKIP_DIRS)
        ]

    matches = []
    for path in sorted(candidate_files):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue

        for lineno, line in enumerate(lines, 1):
            if regex.search(line):
                entry = {
                    "file": str(path.relative_to(root)),
                    "line": lineno,
                    "text": line.rstrip(),
                }
                if context_lines > 0:
                    before = lines[max(0, lineno - 1 - context_lines): lineno - 1]
                    after  = lines[lineno: min(len(lines), lineno + context_lines)]
                    entry["context_before"] = before
                    entry["context_after"]  = after
                matches.append(entry)
                if len(matches) >= max_results:
                    return {
                        "pattern": pattern,
                        "matches": matches,
                        "match_count": len(matches),
                        "truncated": True,
                        "engine": "python",
                    }

    return {
        "pattern": pattern,
        "matches": matches,
        "match_count": len(matches),
        "truncated": False,
        "engine": "python",
    }


def get_project_structure(max_depth: int = 4, session_id: str | None = None) -> dict:
    """
    Return a nested dict representing the project directory tree
    (the session's worktree if it has one, otherwise the main root).
    Skips hidden dirs, node_modules, vendor, __pycache__, .venv, etc.
    """
    root = resolve_root(session_id=session_id)

    def _walk(path: Path, depth: int) -> dict:
        if depth == 0:
            return {"...": None}
        result = {}
        try:
            entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name))
        except PermissionError:
            return {}
        dirs_shown = 0
        for child in entries:
            if child.name.startswith(".") or child.name in _SKIP_DIRS:
                continue
            if child.is_dir():
                result[child.name + "/"] = _walk(child, depth - 1)
                dirs_shown += 1
            # Don't list individual files in structure view — too noisy
        return result

    return {
        "root": str(root),
        "structure": _walk(root, max_depth),
    }
