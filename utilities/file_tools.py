#!/usr/bin/env python3
"""
File manipulation tools for the MCP agent server.

These tools let Claude read, write, and inspect project files directly via MCP
instead of asking the user to copy-paste content. This keeps the agent focused
on business logic rather than file system mechanics.

All paths are relative to project root. Path traversal is blocked.
"""

import json
import subprocess
import sys
from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError, get_project_config
from agent.utilities.workroot import resolve_root

# Extensions we'll read as text (binary files are skipped)
_TEXT_EXTENSIONS = {
    ".go", ".ts", ".tsx", ".js", ".jsx", ".py", ".sql", ".yaml", ".yml",
    ".json", ".md", ".toml", ".env", ".sh", ".html", ".css", ".proto",
    ".txt", ".gitignore", ".dockerignore", ".mod", ".sum", ".lock",
}

_SKIP_DIRS = {
    "node_modules", ".git", "vendor", "__pycache__", ".venv",
    "dist", "build", ".next", "coverage",
}

# Max file size to return in full (bytes). Larger files are truncated —
# kept conservative on purpose: a full 200KB read burns tens of thousands of
# tokens. Callers should use offset_line/limit_lines to read a slice of large
# files instead of relying on this cap to hand back "most of" a huge file.
_MAX_READ_BYTES = 60_000


def _safe_path(rel_path: str, session_id: str | None = None) -> Path:
    """
    Resolve a relative path against the session's worktree (if any) and ensure
    it stays inside that root. Falls back to the main project root when the
    session has no worktree, or when called without a session_id.
    """
    root = resolve_root(session_id=session_id)
    p = (root / rel_path).resolve()
    if not p.is_relative_to(root):
        raise AgentError(f"Path '{rel_path}' is outside project root", "PATH_TRAVERSAL")
    return p


def read_file(rel_path: str, offset_line: int = 0, limit_lines: int = 0,
              session_id: str | None = None) -> dict:
    """
    Read a project file. Returns content as text.
    offset_line / limit_lines allow reading a slice (1-based, like cat -n).
    Binary files return a note instead of content.
    """
    path = _safe_path(rel_path, session_id)
    if not path.exists():
        raise AgentError(f"File not found: {rel_path}", "FILE_NOT_FOUND")
    if not path.is_file():
        raise AgentError(f"Not a file: {rel_path}", "NOT_A_FILE")

    if path.suffix.lower() not in _TEXT_EXTENSIONS:
        return {
            "path": rel_path,
            "note": f"Binary or unknown file type ({path.suffix}). Use agent_list_files to browse.",
            "size_bytes": path.stat().st_size,
        }

    raw = path.read_bytes()
    if len(raw) > _MAX_READ_BYTES:
        # Read first _MAX_READ_BYTES only
        text = raw[:_MAX_READ_BYTES].decode("utf-8", errors="replace")
        truncated = True
    else:
        text = raw.decode("utf-8", errors="replace")
        truncated = False

    lines = text.splitlines()
    total_lines = len(lines)

    if offset_line or limit_lines:
        start = max(0, offset_line - 1) if offset_line else 0
        end = (start + limit_lines) if limit_lines else len(lines)
        lines = lines[start:end]
        # Add line numbers (matching cat -n style)
        content = "\n".join(f"{start + i + 1}\t{l}" for i, l in enumerate(lines))
    else:
        content = text

    return {
        "path": rel_path,
        "content": content,
        "total_lines": total_lines,
        "truncated": truncated,
        "size_bytes": path.stat().st_size,
    }


def write_file(rel_path: str, content: str, create_dirs: bool = True,
               session_id: str | None = None) -> dict:
    """
    Write content to a project file. Creates parent directories if needed.
    Returns the file path and line count written.
    """
    path = _safe_path(rel_path, session_id)

    if create_dirs:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.parent.exists():
        raise AgentError(f"Parent directory does not exist: {path.parent}", "DIR_NOT_FOUND")

    path.write_text(content, encoding="utf-8")
    lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    return {
        "written": True,
        "path": rel_path,
        "lines": lines,
        "size_bytes": len(content.encode("utf-8")),
    }


def patch_file(rel_path: str, old_string: str, new_string: str,
               session_id: str | None = None) -> dict:
    """
    Replace the first occurrence of old_string with new_string in a file.
    Safer than write_file for targeted edits — leaves the rest of the file intact.
    """
    path = _safe_path(rel_path, session_id)
    if not path.exists():
        raise AgentError(f"File not found: {rel_path}", "FILE_NOT_FOUND")

    content = path.read_text(encoding="utf-8")
    if old_string not in content:
        raise AgentError(
            f"old_string not found in {rel_path}. The file may have changed since you last read it.",
            "STRING_NOT_FOUND",
        )
    count = content.count(old_string)
    if count > 1:
        raise AgentError(
            f"old_string appears {count} times in {rel_path}. Provide more surrounding context to make it unique.",
            "AMBIGUOUS_MATCH",
        )

    new_content = content.replace(old_string, new_string, 1)
    path.write_text(new_content, encoding="utf-8")
    return {"patched": True, "path": rel_path}


def list_files(folder: str = "", pattern: str = "**/*", max_results: int = 200,
               session_id: str | None = None) -> dict:
    """
    List files under a project folder matching a glob pattern.
    Returns relative paths sorted alphabetically.
    """
    root = resolve_root(session_id=session_id)
    search_root = _safe_path(folder, session_id) if folder else root
    if not search_root.is_dir():
        raise AgentError(f"Not a directory: {folder}", "NOT_A_DIR")

    files = []
    for p in search_root.glob(pattern):
        if not p.is_file():
            continue
        if any(skip in p.parts for skip in _SKIP_DIRS):
            continue
        files.append(str(p.relative_to(root)))
        if len(files) >= max_results:
            break

    return {
        "folder": folder or ".",
        "pattern": pattern,
        "files": sorted(files),
        "count": len(files),
        "truncated": len(files) >= max_results,
    }


def get_diff(rel_path: str | None = None, session_id: str | None = None) -> dict:
    """
    Return current git diff — either for the whole working tree or a single file.
    Useful to review changes before calling complete_sub_feature.
    """
    root = resolve_root(session_id=session_id)
    try:
        cmd = ["git", "-C", str(root), "diff", "--stat"]
        if rel_path:
            cmd += ["--", rel_path]
        stat = subprocess.run(cmd, capture_output=True, text=True, timeout=15)

        cmd2 = ["git", "-C", str(root), "diff"]
        if rel_path:
            cmd2 += ["--", rel_path]
        diff = subprocess.run(cmd2, capture_output=True, text=True, timeout=15)

        return {
            "stat": stat.stdout.strip(),
            "diff": diff.stdout[:30_000],  # cap very large diffs
            "truncated": len(diff.stdout) > 30_000,
            "path": rel_path or "(all files)",
        }
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        raise AgentError(f"git diff failed: {exc}", "GIT_ERROR")


# Default formatter registry: extension → command template ({file} = absolute path)
# Override per-extension via project_config: key = "formatter.go", value = "gofmt -w {file}"
_DEFAULT_FORMATTERS: dict[str, list[str]] = {
    ".go":  ["gofmt", "-w", "{file}"],
    ".ts":  ["npx", "prettier", "--write", "{file}"],
    ".tsx": ["npx", "prettier", "--write", "{file}"],
    ".js":  ["npx", "prettier", "--write", "{file}"],
    ".jsx": ["npx", "prettier", "--write", "{file}"],
    ".py":  ["ruff", "format", "{file}"],
    ".sql": [],
}


def _get_formatter(ext: str) -> list[str]:
    """Load formatter command for ext from project_config, falling back to defaults."""
    cfg_key = f"formatter{ext}"  # e.g. formatter.go, formatter.py
    custom = get_project_config(cfg_key, "").strip()
    if custom:
        import shlex
        return shlex.split(custom)
    return _DEFAULT_FORMATTERS.get(ext, [])


def format_file(rel_path: str, session_id: str | None = None) -> dict:
    """Run the appropriate code formatter for the file's language."""
    root = resolve_root(session_id=session_id)
    path = _safe_path(rel_path, session_id)
    ext = path.suffix.lower()

    cmd_template = _get_formatter(ext)
    if not cmd_template:
        return {"formatted": False, "note": f"No formatter available for {ext}"}

    cmd = [c.replace("{file}", str(path)) for c in cmd_template]
    try:
        result = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=30)
        return {
            "formatted": result.returncode == 0,
            "path": rel_path,
            "returncode": result.returncode,
            "stdout": result.stdout[-2000:],
            "stderr": result.stderr[-2000:],
            "command": " ".join(cmd),
        }
    except FileNotFoundError:
        return {
            "formatted": False,
            "note": f"Formatter not found: {cmd[0]}. Install it or run manually.",
            "command": " ".join(cmd),
        }
    except subprocess.TimeoutExpired:
        return {"formatted": False, "note": "Formatter timed out after 30s"}


def delete_file(rel_path: str, session_id: str | None = None) -> dict:
    """Delete a project file. Only works on files (not directories)."""
    path = _safe_path(rel_path, session_id)
    if not path.exists():
        raise AgentError(f"File not found: {rel_path}", "FILE_NOT_FOUND")
    if not path.is_file():
        raise AgentError(f"Not a file (use shell for directories): {rel_path}", "NOT_A_FILE")
    path.unlink()
    return {"deleted": True, "path": rel_path}
