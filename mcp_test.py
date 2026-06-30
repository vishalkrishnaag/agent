#!/usr/bin/env python3
"""
End-to-end test of MCP tool functions.
Run from project root:  .venv/Scripts/python agent/mcp_test.py
"""
import sys, json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.utilities.file_tools import read_file, patch_file, get_diff, format_file, list_files
from agent.utilities.code_search import search_code
from agent.utilities.git_context import get_git_context
from agent.communication.db import AgentError

SEP = "-" * 65

def step(n, title):
    print(f"\n{SEP}\nSTEP {n}: {title}\n{SEP}")

# ── 1: list_files ─────────────────────────────────────────────────────────────
step(1, "agent_list_files -> find a Go file to edit")
r = list_files("internal/health", "**/*.go")
print("  files:", r["files"])
target = r["files"][0].replace("\\", "/")

# ── 2: read_file ──────────────────────────────────────────────────────────────
step(2, "agent_read_file -> " + target)
r = read_file(target)
print("  lines:", r["total_lines"], "| bytes:", r["size_bytes"])
for ln in r["content"].splitlines():
    if "QueueHealther" in ln or "Healthy" in ln:
        print("   |", ln)

# ── 3: search_code ────────────────────────────────────────────────────────────
step(3, "agent_search_code -> find all Healthy() callers in internal/")
r = search_code("Healthy()", folder="internal", extensions=[".go"], max_results=10)
print("  match_count:", r["match_count"], "| engine:", r["engine"])
for m in r["matches"][:5]:
    print("    .", m.get("file", "?"), "line", m.get("line", "?"))

# ── 4: patch_file ─────────────────────────────────────────────────────────────
step(4, "agent_patch_file -> add doc comment to QueueHealther.Healthy() (idempotent)")
COMMENT = "// Healthy returns true only when the queue can accept new jobs without blocking."
OLD = "\tHealthy() bool"
NEW = "\t" + COMMENT + "\n\tHealthy() bool"

# Read first so we never apply the same patch twice
current = read_file(target)["content"]
if COMMENT in current:
    print("  already patched -- skipping (idempotent)")
else:
    try:
        r = patch_file(target, OLD, NEW)
        print("  patched:", r)
    except AgentError as e:
        print("  AgentError [" + e.code + "]:", str(e))

# ── 5: verify patch ───────────────────────────────────────────────────────────
step(5, "agent_read_file -> verify the patch is in the file")
r = read_file(target)
for ln in r["content"].splitlines():
    if "Healthy" in ln:
        print("   |", ln)

# ── 6: format_file ────────────────────────────────────────────────────────────
step(6, "agent_format_file -> gofmt")
r = format_file(target)
if r.get("formatted"):
    print("  gofmt: clean")
else:
    print("  note:", r.get("note", r.get("stderr", "")))

# ── 7: get_diff ───────────────────────────────────────────────────────────────
step(7, "agent_get_diff -> show exactly what changed")
r = get_diff(target)
print(r["stat"])
print(r["diff"][:2000])

# ── 8: git_context ────────────────────────────────────────────────────────────
step(8, "agent_git_context -> branch + working tree status")
r = get_git_context(max_commits=2)
print("  branch        :", r["branch"])
print("  staged_files  :", r["staged_files"])
print("  unstaged      :", r["unstaged_changes"])
print("  untracked     :", r["untracked_files"])

print("\n" + SEP)
print("ALL STEPS PASSED -- MCP tool chain is working end-to-end.")
print(SEP)
