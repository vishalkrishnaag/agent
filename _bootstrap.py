"""
Bootstrap — shared root detection, config loading, and path exports.

Imported BEFORE any other agent.* module. Centralises:
  - config.env loading (so TARGET_PROJECT_ROOT env var is available early)
  - PROJECT_ROOT    — the agent package's own repo root
  - TARGET_PROJECT_ROOT — the project being worked ON (may differ in standalone mode)
  - AGENT_DATA_DIR  — where session.db and other agent data live
  - AGENT_WORKTREES_DIR — where per-session git worktrees are created

Usage in any agent module:
    from agent._bootstrap import PROJECT_ROOT, TARGET_PROJECT_ROOT
"""

import os
import sys
from pathlib import Path

_AGENT_DIR: Path = Path(__file__).resolve().parent  # agent/ directory

_MARKERS = frozenset(
    ["go.mod", "package.json", "pyproject.toml", "Cargo.toml", ".git", "CLAUDE.md"]
)


def _load_config_env() -> None:
    """Load agent/config.env into os.environ early so env vars influence root detection."""
    config_path = _AGENT_DIR / "config.env"
    if not config_path.exists():
        return
    with open(config_path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                if value.strip():
                    os.environ[key.strip()] = value.strip()


_load_config_env()  # Must run before root detection so env vars override defaults


def _find_root(start: Path) -> Path:
    """Walk up from start looking for repo-root markers. Env var takes priority."""
    explicit = os.environ.get("PROJECT_ROOT", "").strip()
    if explicit:
        return Path(explicit).resolve()
    for parent in [start, *start.parents]:
        if any((parent / m).exists() for m in _MARKERS):
            return parent
    return start


# ── Exported paths ─────────────────────────────────────────────────────────────

# Agent package root (the repo that contains this agent/ directory)
PROJECT_ROOT: Path = _find_root(_AGENT_DIR.parent)

# Project being worked ON — may differ from PROJECT_ROOT in standalone deployment.
# Defaults to PROJECT_ROOT when the agent lives inside the target project (current setup).
_tgt = os.environ.get("TARGET_PROJECT_ROOT", "").strip()
TARGET_PROJECT_ROOT: Path = Path(_tgt).resolve() if _tgt else PROJECT_ROOT

# Where session.db and agent data files are stored
_data = os.environ.get("AGENT_DATA_DIR", "").strip()
AGENT_DATA_DIR: Path = Path(_data).resolve() if _data else (_AGENT_DIR / "communication")

# Where per-session git worktrees are created (sibling of the target project)
_wt = os.environ.get("AGENT_WORKTREES_DIR", "").strip()
AGENT_WORKTREES_DIR: Path = Path(_wt).resolve() if _wt else (TARGET_PROJECT_ROOT.parent / ".agent-worktrees")

# Idempotent sys.path insertion
_root_str = str(PROJECT_ROOT)
if _root_str not in sys.path:
    sys.path.insert(0, _root_str)
