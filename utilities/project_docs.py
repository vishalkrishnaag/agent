#!/usr/bin/env python3
"""
Lightweight discovery of documentation that already exists in the host project
(README, docs/, existing OpenAPI/Swagger specs) — paths and sizes only, never
full content. Decompose/build context should know these exist without paying
the token cost of reading them; Claude opts into reading a specific file via
agent_read_file only if it turns out to be relevant.
"""

from pathlib import Path

from agent.communication.db import get_project_config
from agent.utilities.workroot import resolve_root

_SKIP_DIRS = {
    "node_modules", ".git", "vendor", "__pycache__", ".venv",
    "dist", "build", ".next", "coverage",
}

# Above this, flag the file as "large" so callers know to read a slice
# (offset_line/limit_lines) rather than the whole thing.
_LARGE_BYTES = 20_000

_MAX_FILES = 100


def list_project_docs(session_id: str | None = None, max_files: int = _MAX_FILES) -> dict:
    root = resolve_root(session_id=session_id)
    docs_folder = get_project_config("folder.docs", "docs")
    swagger_dir = get_project_config("swagger_output_dir", "api/swagger")

    patterns = [
        "README*", "readme*",
        f"{docs_folder}/**/*.md",
        f"{swagger_dir}/**/*.yaml", f"{swagger_dir}/**/*.yml", f"{swagger_dir}/**/*.json",
        "openapi*.yaml", "openapi*.yml", "openapi*.json",
        "swagger*.yaml", "swagger*.yml", "swagger*.json",
    ]

    seen: set[str] = set()
    found: list[dict] = []
    for pattern in patterns:
        for p in root.glob(pattern):
            if len(found) >= max_files:
                break
            if not p.is_file() or any(skip in p.parts for skip in _SKIP_DIRS):
                continue
            rel = str(p.relative_to(root))
            if rel in seen:
                continue
            seen.add(rel)
            size = p.stat().st_size
            found.append({"path": rel, "size_bytes": size, "large": size > _LARGE_BYTES})

    return {
        "docs_found": sorted(found, key=lambda d: d["path"]),
        "count": len(found),
        "note": (
            "Paths and sizes only — no content included, to avoid burning tokens on files "
            "that may not be relevant. Use agent_read_file on a specific path only if it's "
            "actually needed for the current feature (use offset_line/limit_lines for files "
            "flagged large=true rather than reading them whole)."
        ),
    }
