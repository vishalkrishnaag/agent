#!/usr/bin/env python3
"""
Codebase scanner — resolves scan patterns from agent/scan_patterns.json,
substituting {{folder.<role>}} placeholders with project_config values.
Completely project-agnostic: no hardcoded paths.
"""

import argparse
import json
import re
import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT  # sets sys.path

from agent.communication.db import get_project_config, mark_cache_stale, get_analysis_cache

_PATTERNS_FILE = Path(__file__).resolve().parent.parent / "scan_patterns.json"
_PLACEHOLDER_RE = re.compile(r"\{\{([\w.]+)\}\}")


def _load_raw_patterns() -> dict[str, list[str]]:
    if not _PATTERNS_FILE.exists():
        return {}
    with open(_PATTERNS_FILE) as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _resolve_placeholder(match: re.Match) -> str:
    """Resolve {{folder.source}} → value from project_config."""
    key = match.group(1)
    return get_project_config(key, key)


def resolve_patterns(cache_key: str) -> list[str]:
    """Return glob patterns for a cache_key with all placeholders resolved."""
    raw = _load_raw_patterns()
    patterns = raw.get(cache_key, [])
    if not patterns:
        for k, v in raw.items():
            if cache_key.startswith(k + ".") or cache_key.startswith(k):
                patterns = v
                break
    return [_PLACEHOLDER_RE.sub(_resolve_placeholder, p) for p in patterns]


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def list_source_files(cache_key: str) -> list[dict]:
    """Return [{path, last_modified}] for all files matching the resolved patterns."""
    patterns = resolve_patterns(cache_key)
    files: list[Path] = []
    for pattern in patterns:
        files.extend(PROJECT_ROOT.glob(pattern))
    return [
        {"path": str(f.relative_to(PROJECT_ROOT)), "last_modified": _file_mtime(f)}
        for f in sorted(set(files))
        if f.is_file()
    ]


def check_stale(cache_key: str) -> dict:
    """
    Compare stored source_files mtimes against current disk mtimes.
    Marks the cache entry stale if any file changed or disappeared.
    """
    entry = get_analysis_cache(cache_key)
    if not entry:
        return {"stale": True, "cache_key": cache_key, "reason": "not_cached"}

    stored: list[dict] = json.loads(entry.get("source_files") or "[]")
    if not stored:
        return {"stale": False, "cache_key": cache_key, "reason": None}

    for sf in stored:
        current_mtime = _file_mtime(PROJECT_ROOT / sf["path"])
        if abs(current_mtime - float(sf.get("last_modified", 0))) > 1:
            mark_cache_stale(cache_key)
            return {"stale": True, "cache_key": cache_key, "reason": f"changed: {sf['path']}"}

    return {"stale": False, "cache_key": cache_key, "reason": None}


def list_known_keys() -> list[str]:
    return list(_load_raw_patterns().keys())


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Codebase scanner")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--check-stale", action="store_true")
    g.add_argument("--list-source-files", action="store_true")
    g.add_argument("--list-cache-keys", action="store_true")
    g.add_argument("--show-patterns", action="store_true")

    p.add_argument("--cache-key", type=str)
    args = p.parse_args()

    if args.check_stale:
        if not args.cache_key:
            print(json.dumps({"error": "--cache-key required"})); sys.exit(1)
        print(json.dumps(check_stale(args.cache_key)))

    elif args.list_source_files:
        if not args.cache_key:
            print(json.dumps({"error": "--cache-key required"})); sys.exit(1)
        files = list_source_files(args.cache_key)
        print(json.dumps({"cache_key": args.cache_key, "files": files, "count": len(files)}))

    elif args.list_cache_keys:
        print(json.dumps({"known_keys": list_known_keys()}))

    elif args.show_patterns:
        if not args.cache_key:
            print(json.dumps({"error": "--cache-key required"})); sys.exit(1)
        print(json.dumps({"cache_key": args.cache_key, "resolved_patterns": resolve_patterns(args.cache_key)}))


if __name__ == "__main__":
    main()
