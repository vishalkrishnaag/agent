"""
In-memory LRU cache for MCP tool call results.

Avoids re-running expensive operations (git subprocesses, filesystem scans,
ripgrep searches) when Claude calls the same read-only tool with the same
arguments within the TTL window.

Write tools (patch_file, write_file, delete_file, format_file) automatically
invalidate any cached entries that reference the modified file path so the
next read always sees fresh content.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any

# ── Per-tool TTLs (seconds). 0 = never expire until invalidated. ───────────────

TOOL_TTLS: dict[str, int] = {
    # File reads — short TTL; write tools invalidate these immediately
    "agent_read_file":              60,
    "agent_list_files":             60,
    # Search & structure — more expensive, slightly longer
    "agent_search_code":            120,
    "agent_get_project_structure":  120,
    "agent_get_project_docs":       120,
    # Git — state changes frequently, keep short
    "agent_get_git_context":        15,
    "agent_get_file_history":       30,
    # Stable config / prompt data
    "agent_get_project_config":     300,
    "agent_list_project_config":    300,
    "agent_get_prompts":            300,
    "agent_list_scan_keys":         300,
    "agent_show_scan_patterns":     300,
    # Session/dashboard reads (cheap DB queries, but avoid repeated hits)
    "agent_get_sessions_summary":   10,
    "agent_get_analysis_cache":     30,
}

# Write tools that should invalidate file-related cache entries on use.
WRITE_TOOLS: frozenset[str] = frozenset({
    "agent_write_file",
    "agent_patch_file",
    "agent_delete_file",
    "agent_format_file",
})

# Tools that mutate DB-backed data also read by a *cached* tool. Without this,
# e.g. agent_set_project_config would be invisible to agent_get_project_config
# for up to its 300s TTL — a stale-cache-hit, not a cache miss, which is worse:
# it looks like the write silently didn't take effect.
TOOL_INVALIDATES: dict[str, tuple[str, ...]] = {
    "agent_set_project_config":    ("agent_get_project_config", "agent_list_project_config"),
    "agent_save_prompt":           ("agent_get_prompts",),
    "agent_score_prompt":          ("agent_get_prompts",),
    "agent_save_analysis_cache":   ("agent_get_analysis_cache",),
    "agent_init_session":          ("agent_get_sessions_summary",),
    "agent_apply_direction":       ("agent_get_sessions_summary",),
    "agent_complete_sub_feature":  ("agent_get_sessions_summary",),
    "agent_complete_qa":           ("agent_get_sessions_summary",),
    "agent_reset_session":         ("agent_get_sessions_summary",),
    "agent_retry_sub_feature":     ("agent_get_sessions_summary",),
}

_MAX_ENTRIES = 128


class _Entry:
    __slots__ = ("value", "expires_at", "tool", "args_repr", "created_at")

    def __init__(self, value: Any, ttl: int, tool: str, args_repr: str):
        now = time.monotonic()
        self.value = value
        self.expires_at = now + ttl if ttl > 0 else float("inf")
        self.tool = tool
        self.args_repr = args_repr          # used for path-substring invalidation
        self.created_at = time.time()


class ToolCache:
    """Thread-safe LRU cache with per-tool TTLs."""

    def __init__(self, max_entries: int = _MAX_ENTRIES):
        self._store: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.Lock()
        self._max = max_entries
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._invalidations = 0

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _make_key(self, tool: str, args: dict) -> tuple[str, str]:
        """Returns (cache_key_hash, args_repr_for_invalidation)."""
        args_repr = tool + ":" + json.dumps(args, sort_keys=True, default=str)
        key = hashlib.sha256(args_repr.encode()).hexdigest()[:20]
        return key, args_repr

    # ── Public API ────────────────────────────────────────────────────────────

    def get(self, tool: str, args: dict) -> tuple[bool, Any]:
        """Return (hit, value). Value is None on miss or TTL expiry."""
        if tool not in TOOL_TTLS:
            return False, None
        key, _ = self._make_key(tool, args)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return False, None
            if time.monotonic() > entry.expires_at:
                del self._store[key]
                self._misses += 1
                return False, None
            self._store.move_to_end(key)   # LRU touch
            self._hits += 1
            return True, entry.value

    def put(self, tool: str, args: dict, value: Any) -> None:
        """Store value for the given tool+args. No-op for non-cacheable tools."""
        if tool not in TOOL_TTLS:
            return
        ttl = TOOL_TTLS[tool]
        key, args_repr = self._make_key(tool, args)
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = _Entry(value, ttl, tool, args_repr)
            # Evict expired entries first before falling back to LRU eviction
            now = time.monotonic()
            expired = [k for k, e in self._store.items() if e.expires_at <= now]
            for k in expired:
                del self._store[k]
                self._evictions += 1
            while len(self._store) > self._max:
                self._store.popitem(last=False)
                self._evictions += 1

    def invalidate_tool(self, tool: str) -> int:
        """Remove every cached entry for a given tool name, regardless of its args."""
        with self._lock:
            to_delete = [k for k, e in self._store.items() if e.tool == tool]
            for k in to_delete:
                del self._store[k]
            self._invalidations += len(to_delete)
        return len(to_delete)

    def invalidate_path(self, file_path: str) -> int:
        """
        Remove all cached entries whose args_repr contains the file path.
        Called automatically after any write tool to keep reads consistent.
        """
        # Normalise separators so both / and \\ variants match
        variants = {
            file_path,
            file_path.replace("/", "\\"),
            file_path.replace("\\", "/"),
        }
        to_delete = []
        with self._lock:
            for key, entry in self._store.items():
                if any(v in entry.args_repr for v in variants):
                    to_delete.append(key)
            for k in to_delete:
                del self._store[k]
            self._invalidations += len(to_delete)
        return len(to_delete)

    def clear(self) -> int:
        """Clear all entries and reset hit/miss counters. Returns count cleared."""
        with self._lock:
            n = len(self._store)
            self._store.clear()
            self._hits = 0
            self._misses = 0
            self._evictions = 0
            self._invalidations = 0
            return n

    def stats(self) -> dict:
        """Return cache performance stats."""
        with self._lock:
            total = self._hits + self._misses
            tool_counts: dict[str, int] = {}
            now = time.monotonic()
            ttl_remaining: list[float] = []
            for e in self._store.values():
                tool_counts[e.tool] = tool_counts.get(e.tool, 0) + 1
                rem = e.expires_at - now
                ttl_remaining.append(round(rem, 1) if rem != float("inf") else -1)
            return {
                "entries":       len(self._store),
                "max_entries":   self._max,
                "hits":          self._hits,
                "misses":        self._misses,
                "hit_rate":      round(self._hits / total, 3) if total else 0.0,
                "evictions":     self._evictions,
                "invalidations": self._invalidations,
                "by_tool":       tool_counts,
                "cacheable_tools": sorted(TOOL_TTLS.keys()),
                "write_tools":     sorted(WRITE_TOOLS),
            }

    def list_entries(self) -> list[dict]:
        """List all live (non-expired) entries for inspection."""
        now = time.monotonic()
        with self._lock:
            result = []
            for key, e in self._store.items():
                if time.monotonic() <= e.expires_at:
                    result.append({
                        "key":         key,
                        "tool":        e.tool,
                        "ttl_left_s":  round(e.expires_at - now, 1) if e.expires_at != float("inf") else None,
                        "cached_at":   e.created_at,
                        "args_preview": e.args_repr[len(e.tool) + 1:][:120],
                    })
            return result


# Module-level singleton — server.py imports and uses this directly.
_cache = ToolCache()

get              = _cache.get
put              = _cache.put
invalidate_path  = _cache.invalidate_path
invalidate_tool  = _cache.invalidate_tool
clear            = _cache.clear
stats            = _cache.stats
list_entries     = _cache.list_entries
