#!/usr/bin/env python3
"""File system helpers. Output paths come from project_config — never hardcoded."""

from pathlib import Path

from agent._bootstrap import TARGET_PROJECT_ROOT  # sets sys.path
from agent.state import get_project_config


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


def project_path(*parts: str) -> Path:
    """Absolute path under the target project root."""
    return TARGET_PROJECT_ROOT.joinpath(*parts)


def swagger_path(feature_name: str) -> Path:
    swagger_dir = get_project_config("swagger_output_dir", "api/swagger")
    name = feature_name.lower().replace(" ", "-")
    return project_path(swagger_dir, f"{name}.yaml")


def feature_doc_path(feature_name: str) -> Path:
    docs_dir = get_project_config("docs_output_dir", "docs/features")
    name = feature_name.lower().replace(" ", "-")
    return project_path(docs_dir, f"{name}.md")
