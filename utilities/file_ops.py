#!/usr/bin/env python3
"""File system helpers. All output paths come from project_config — never hardcoded."""

import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT  # sets sys.path
from agent.communication.db import get_project_config
from agent.utilities.workroot import resolve_root


def ensure_dir(path: Path | str) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_file(path: Path | str) -> str:
    return Path(path).read_text(encoding="utf-8")


def write_file(path: Path | str, content: str) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    p.write_text(content, encoding="utf-8")
    return p


def file_mtime(path: Path | str) -> float:
    try:
        return Path(path).stat().st_mtime
    except FileNotFoundError:
        return 0.0


def project_path(*parts: str, session_id: str | None = None) -> Path:
    """
    Absolute path under the project root — the session's worktree if it has
    one, otherwise the main project root.
    """
    root = resolve_root(session_id=session_id) if session_id else PROJECT_ROOT
    return root.joinpath(*parts)


def swagger_path(feature_name: str, session_id: str | None = None) -> Path:
    """api/swagger dir comes from project_config, defaults to 'api/swagger'."""
    swagger_dir = get_project_config("swagger_output_dir", "api/swagger")
    name = feature_name.lower().replace(" ", "-")
    return project_path(swagger_dir, f"{name}.yaml", session_id=session_id)


def feature_doc_path(feature_name: str, session_id: str | None = None) -> Path:
    """Docs dir comes from project_config, defaults to 'docs/features'."""
    docs_dir = get_project_config("docs_output_dir", "docs/features")
    name = feature_name.lower().replace(" ", "-")
    return project_path(docs_dir, f"{name}.md", session_id=session_id)
