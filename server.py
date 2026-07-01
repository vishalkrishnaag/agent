#!/usr/bin/env python3
"""
Agent MCP Server.
Exposes all builder + analyser + utility functions as MCP tools.
Claude Code connects to this server instead of calling Python scripts directly.

All module functions return dicts and raise AgentError — no stdout redirect needed.
Errors are logged to stderr (which MCP does not intercept) and returned as structured responses.
"""

import asyncio
import json
import logging
import sys
import traceback
from pathlib import Path

# ── Project root bootstrap ─────────────────────────────────────────────────────
from agent._bootstrap import PROJECT_ROOT as _root  # noqa: E402

# ── MCP imports ────────────────────────────────────────────────────────────────

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types

# ── Agent module imports ───────────────────────────────────────────────────────

from agent.communication import db
from agent.communication.db import AgentError, get_project_config, set_project_config, list_project_config
from agent.utilities import redmine as redmine_util
from agent.utilities.codebase_scanner import check_stale, list_source_files, list_known_keys, resolve_patterns
from agent.builder import main as builder_main
from agent.builder import swagger as builder_swagger
from agent.builder import feature_writer as builder_fw
from agent.builder import qa as builder_qa
from agent.analyser.decomposer import main as decomposer
from agent.analyser.researcher import main as researcher
from agent.analyser.manager import main as manager
from agent.utilities import git_context as git_util
from agent.utilities import code_search as search_util
from agent.utilities import project_docs as project_docs_util
from agent.utilities.codebase_scanner import start_watcher, build_reverse_index
from agent.utilities import file_tools
from agent.utilities import tool_cache
from agent.utilities import git_agent

# ── Logging (stderr only — stdout is the MCP JSON-RPC wire) ───────────────────

logging.basicConfig(
    stream=sys.stderr,
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
_log = logging.getLogger("gini-agent")

# ── Server ─────────────────────────────────────────────────────────────────────

app = Server("gini-agent")


def _ok(data: dict) -> list[types.TextContent]:
    return [types.TextContent(type="text", text=json.dumps(data, default=str, indent=2))]


def _err(message: str, code: str = "ERROR") -> list[types.TextContent]:
    return [types.TextContent(type="text", text=json.dumps({"error": message, "code": code}))]


# ── Tool definitions ───────────────────────────────────────────────────────────

@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [

        # ── DB / Session ──────────────────────────────────────────────────────

        types.Tool(
            name="agent_init_db",
            description=(
                "Initialise the SQLite database (idempotent — safe to call at any time). "
                "Auto-detects project folder roles and seeds project_config defaults. "
                "Returns detected_folders and db_path."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="agent_get_session",
            description="Check whether an active (non-deleted) session exists for this Redmine ticket.",
            inputSchema={
                "type": "object",
                "properties": {"ticket_id": {"type": "string"}},
                "required": ["ticket_id"],
            },
        ),
        types.Tool(
            name="agent_reset_session",
            description="Soft-delete the active session (is_deleted=1). Used by /reset-agents.",
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        ),

        # ── Builder ───────────────────────────────────────────────────────────

        types.Tool(
            name="agent_init_session",
            description=(
                "Create a new build session. Fetches the Redmine ticket (cached 10 min), "
                "creates the session record, writes the first handoff to analyser.decomposer, "
                "and advances status to 'decomposing'. "
                "Returns {session_id, ticket, description_empty, status}.\n\n"
                "feature_ticket_id — parent feature ticket ID used as the commit prefix for ALL "
                "sub-task commits so git history is traceable per feature. Defaults to ticket_id.\n"
                "total_phases — divide large features into phases (1=no division). Phase N only "
                "starts when all phase<N sub-features are done/failed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "feature_name": {"type": "string"},
                    "no_cache": {"type": "boolean", "default": False},
                    "feature_ticket_id": {
                        "type": "string",
                        "description": "Parent feature ticket ID for commit prefixes (default = ticket_id)",
                    },
                    "total_phases": {
                        "type": "integer",
                        "default": 1,
                        "description": "Number of implementation phases for this feature",
                    },
                },
                "required": ["ticket_id", "feature_name"],
            },
        ),
        types.Tool(
            name="agent_apply_direction",
            description=(
                "Apply the user's direction to the sub-feature list. "
                "PRE-CHECK: session must be in 'awaiting_direction'. "
                "Advances session to 'implementing'. "
                "direction: {action: 'approve'} | {action: 'modify', changes: [{id, name?, description?, remove?}]} | "
                "{action: 'reorder', order: [id1, id2, ...]} | {action: 'abort'}"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "direction": {"type": "object"},
                },
                "required": ["session_id", "direction"],
            },
        ),
        types.Tool(
            name="agent_next_sub_feature",
            description=(
                "Get the next pending sub-feature to implement (respects order_index and dependencies). "
                "PRE-CHECK: session must be 'implementing'. "
                "Returns {all_done, next_sub_feature, cached_context, prompt_suggestion}."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        ),
        types.Tool(
            name="agent_complete_sub_feature",
            description="Mark a sub-feature implementation complete. Advances status to builder_qa.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_feature_id": {"type": "integer"},
                    "impl_notes": {"type": "string"},
                    "files_changed": {"type": "array", "items": {"type": "string"}},
                    "swagger_path": {"type": "string"},
                    "md_path": {"type": "string"},
                },
                "required": ["session_id", "sub_feature_id", "impl_notes", "files_changed"],
            },
        ),
        types.Tool(
            name="agent_complete_qa",
            description=(
                "Record QA results for a sub-feature. "
                "When all sub-features are done, writes handoff to analyser.decomposer and "
                "advances session to 'builder_qa'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_feature_id": {"type": "integer"},
                    "qa_result": {
                        "type": "object",
                        "description": "{tests_passed, lint_passed, swagger_ok, criteria_met, notes}",
                    },
                },
                "required": ["session_id", "sub_feature_id", "qa_result"],
            },
        ),

        types.Tool(
            name="agent_retry_sub_feature",
            description=(
                "Reset a failed or stuck sub-feature back to 'pending' so it can be reimplemented. "
                "Use when agent_next_sub_feature returns reason='sub_features_failed' or when a "
                "sub-feature is stuck in 'implementing' after a crash."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "sub_feature_id": {"type": "integer"},
                },
                "required": ["sub_feature_id"],
            },
        ),

        # ── Swagger + Feature docs ─────────────────────────────────────────────

        types.Tool(
            name="agent_write_swagger",
            description=(
                "Append/update endpoint definitions in api/swagger/<feature>.yaml (OpenAPI 3.0). "
                "Optional documentation/testing aid, not a build requirement — only call this for "
                "sub-features that add or change an HTTP endpoint, in projects that use OpenAPI docs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_feature_id": {"type": "integer"},
                    "feature_name": {"type": "string"},
                    "endpoints": {
                        "type": "array",
                        "description": "Each: {path, method, summary, tags, responses, request_body?, parameters?, description?}",
                    },
                },
                "required": ["session_id", "sub_feature_id", "feature_name", "endpoints"],
            },
        ),
        types.Tool(
            name="agent_write_feature_doc",
            description="Write/append a sub-feature section to docs/features/<feature>.md.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_feature_id": {"type": "integer"},
                    "feature_name": {"type": "string"},
                    "content": {"type": "string", "description": "Markdown content for this sub-feature"},
                },
                "required": ["session_id", "sub_feature_id", "feature_name", "content"],
            },
        ),

        # ── QA ────────────────────────────────────────────────────────────────

        types.Tool(
            name="agent_run_qa",
            description=(
                "Run project QA: vet → lint → test. Commands come from project_config "
                "(qa_vet_command, qa_lint_command, qa_test_command) so they work for any project type. "
                "Returns pass/fail per stage with stdout/stderr."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_feature_id": {"type": "integer"},
                },
                "required": ["session_id", "sub_feature_id"],
            },
        ),

        # ── Analyser: Decomposer ───────────────────────────────────────────────

        types.Tool(
            name="agent_get_decompose_context",
            description=(
                "PRE-CHECK: session must be 'decomposing' with a pending handoff from builder. "
                "Marks handoff as read. Returns ticket data, cached codebase analysis (fresh entries only), "
                "stale keys that need re-scanning (with source file lists capped at 50), and a prompt suggestion."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        ),
        types.Tool(
            name="agent_write_decomposition",
            description=(
                "Write the sub-feature breakdown, create Redmine sub-tasks (non-fatal on failure), "
                "advance session to 'awaiting_direction', write report for user."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "sub_features": {
                        "type": "array",
                        "description": (
                            "Each: {name, description, acceptance_criteria, order_index, "
                            "dependency_ids (0-based list indices), phase_number (1-based, default 1)}. "
                            "Use phase_number to group sub-features into sequential phases for large features."
                        ),
                    },
                    "handoff_message_id": {"type": "integer"},
                },
                "required": ["session_id", "sub_features"],
            },
        ),
        types.Tool(
            name="agent_get_review_context",
            description=(
                "PRE-CHECK: session must be 'builder_qa' with a pending handoff from builder. "
                "Returns all impl_summaries, original acceptance criteria, and a prompt suggestion."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        ),
        types.Tool(
            name="agent_write_review",
            description="Write review findings, mark session completed, send final report to user.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "findings": {
                        "type": "object",
                        "description": "{overall_passed, summary, sub_feature_reviews: [{name, passed, notes}]}",
                    },
                    "handoff_message_id": {"type": "integer"},
                },
                "required": ["session_id", "findings"],
            },
        ),

        # ── Analyser: Manager ─────────────────────────────────────────────────

        types.Tool(
            name="agent_register_doubt",
            description=(
                "Builder has a question it cannot resolve alone. "
                "Registers a doubt in agent_messages. Returns doubt_message_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "question": {"type": "string"},
                    "context": {"type": "string", "default": ""},
                },
                "required": ["session_id", "question"],
            },
        ),
        types.Tool(
            name="agent_write_decision",
            description="Write the manager's decision back to builder via agent_messages.",
            inputSchema={
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "decision": {
                        "type": "object",
                        "description": "{decision, rationale, guard_rails: [...]}",
                    },
                },
                "required": ["message_id", "decision"],
            },
        ),
        types.Tool(
            name="agent_standalone_manage",
            description="Record a standalone manager decision (called by user via /analyse.manage).",
            inputSchema={
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "decision": {
                        "type": "object",
                        "description": "{decision, rationale, guard_rails: [...]}",
                    },
                    "session_id": {"type": "string"},
                },
                "required": ["question", "decision"],
            },
        ),

        # ── Analyser: Researcher ──────────────────────────────────────────────

        types.Tool(
            name="agent_load_research",
            description="Load external data (Excel, CSV, web URL, plain text) for Claude to analyse.",
            inputSchema={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "File path or URL"},
                    "mode": {"type": "string", "enum": ["report", "summarize"]},
                    "session_id": {"type": "string"},
                },
                "required": ["source", "mode"],
            },
        ),
        types.Tool(
            name="agent_write_research_result",
            description="Save Claude's research output (report or summary) to analyser_data.",
            inputSchema={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["report", "summarize"]},
                    "content": {"type": "string"},
                    "source": {"type": "string"},
                    "session_id": {"type": "string"},
                },
                "required": ["mode", "content"],
            },
        ),

        # ── Analysis cache ────────────────────────────────────────────────────

        types.Tool(
            name="agent_get_analysis_cache",
            description=(
                "Retrieve a cached codebase analysis by key. "
                "Returns {found, entry} where entry.content is prior analysis. "
                "Returns found=false if missing or stale."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "cache_key": {
                        "type": "string",
                        "description": "e.g. codebase.state_machine | codebase.migrations | codebase.handlers.search",
                    }
                },
                "required": ["cache_key"],
            },
        ),
        types.Tool(
            name="agent_save_analysis_cache",
            description="Save Claude's codebase analysis for reuse in future sessions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "cache_key": {"type": "string"},
                    "content": {"type": "string"},
                    "source_files": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"path": {"type": "string"}, "last_modified": {"type": "number"}}},
                    },
                    "token_count": {"type": "integer", "default": 0},
                    "category": {"type": "string", "default": "codebase"},
                },
                "required": ["cache_key", "content"],
            },
        ),
        types.Tool(
            name="agent_check_stale",
            description="Check whether a cached analysis entry is stale (source files changed on disk).",
            inputSchema={
                "type": "object",
                "properties": {"cache_key": {"type": "string"}},
                "required": ["cache_key"],
            },
        ),

        # ── Prompt library ────────────────────────────────────────────────────

        types.Tool(
            name="agent_get_prompts",
            description="Retrieve reusable prompt templates for a phase, sorted by effectiveness score.",
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["decompose", "review", "manage", "research", "build", "qa"],
                    }
                },
                "required": ["category"],
            },
        ),
        types.Tool(
            name="agent_save_prompt",
            description="Save a reusable prompt template that proved effective.",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt_key": {"type": "string", "description": "Namespaced key e.g. decompose.ondc_callback"},
                    "category": {"type": "string", "enum": ["decompose", "review", "manage", "research", "build", "qa"]},
                    "prompt_text": {"type": "string"},
                    "variables": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["prompt_key", "category", "prompt_text"],
            },
        ),
        types.Tool(
            name="agent_score_prompt",
            description="Update effectiveness score of a saved prompt (0.0–1.0). Call after user approves output.",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt_key": {"type": "string"},
                    "score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["prompt_key", "score"],
            },
        ),

        # ── Redmine ───────────────────────────────────────────────────────────

        types.Tool(
            name="agent_fetch_ticket",
            description="Fetch a Redmine ticket (cached 10 min). Pass no_cache=true to force refresh.",
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "no_cache": {"type": "boolean", "default": False},
                },
                "required": ["ticket_id"],
            },
        ),
        types.Tool(
            name="agent_update_description",
            description="Update a Redmine ticket description (used when description is empty on init).",
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["ticket_id", "text"],
            },
        ),

        # ── Project config ────────────────────────────────────────────────────

        types.Tool(
            name="agent_list_project_config",
            description=(
                "List all project_config entries: folder roles, output paths, QA commands. "
                "Call this to understand how the agent is configured for this project."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="agent_get_project_config",
            description="Get a single project_config value by key.",
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "e.g. folder.source, swagger_output_dir, qa_test_command"},
                    "default": {"type": "string", "default": ""},
                },
                "required": ["key"],
            },
        ),
        types.Tool(
            name="agent_set_project_config",
            description=(
                "Set a project_config value. Use to customise folder roles, output paths, or QA commands.\n\n"
                "Common keys:\n"
                "  folder.source      → main source code dir (e.g. src, internal, lib)\n"
                "  folder.docs        → documentation dir\n"
                "  folder.migrations  → DB migrations dir\n"
                "  folder.tests       → test dir\n"
                "  folder.api         → API/swagger dir\n"
                "  folder.config      → configuration dir\n"
                "  folder.models      → data models dir\n"
                "  swagger_output_dir → where to write Swagger YAML files\n"
                "  docs_output_dir    → where to write feature MD files\n"
                "  qa_test_command    → e.g. npm test, pytest, go test ./...\n"
                "  qa_lint_command    → e.g. eslint ., ruff check ., golangci-lint run\n"
                "  qa_vet_command     → e.g. tsc --noEmit, go vet ./..."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["key", "value"],
            },
        ),
        types.Tool(
            name="agent_list_scan_keys",
            description="List all known codebase scan keys from scan_patterns.json.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="agent_show_scan_patterns",
            description="Show resolved glob patterns for a cache key (after {{folder.*}} substitution).",
            inputSchema={
                "type": "object",
                "properties": {"cache_key": {"type": "string"}},
                "required": ["cache_key"],
            },
        ),

        # ── Git context ───────────────────────────────────────────────────────

        types.Tool(
            name="agent_get_git_context",
            description=(
                "Get current branch, recent commits (with changed files), staged/unstaged changes, "
                "and files changed vs main. Call this before starting or resuming any feature "
                "implementation to understand the current repo state. "
                "Pass session_id to inspect that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "max_commits": {"type": "integer", "default": 15,
                                   "description": "Number of recent commits to return"},
                    "path_filter": {"type": "string",
                                   "description": "Restrict commits to those touching this path (e.g. 'internal/ondc')"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, inspect it there"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_get_file_history",
            description=(
                "Get the commit history for a specific file. Useful before editing a file "
                "to understand recent changes and who touched it. "
                "Pass session_id to look inside that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "Relative path from project root"},
                    "max_commits": {"type": "integer", "default": 10},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, look there"},
                },
                "required": ["file_path"],
            },
        ),

        # ── Code search ───────────────────────────────────────────────────────

        types.Tool(
            name="agent_search_code",
            description=(
                "Search the project codebase for a regex pattern. Returns file, line number, "
                "and matched text. Uses ripgrep if available, falls back to Python regex. "
                "Use this to find symbol definitions, usages, imports, and patterns. "
                "Set folder/extensions to scope the search to what's actually relevant to the current "
                "sub-feature rather than sweeping the whole repo by default — narrower searches are "
                "cheaper and return more useful results. "
                "Pass session_id to search inside that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern to search for"},
                    "folder": {"type": "string", "default": "",
                              "description": "Restrict search to sub-folder (e.g. 'internal/ondc')"},
                    "extensions": {
                        "type": "array", "items": {"type": "string"},
                        "description": "File extensions to include e.g. [\".go\", \".ts\"]. Default: all common types.",
                    },
                    "max_results": {"type": "integer", "default": 100},
                    "context_lines": {"type": "integer", "default": 0,
                                     "description": "Lines of context before/after each match"},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, search there"},
                },
                "required": ["pattern"],
            },
        ),
        types.Tool(
            name="agent_get_project_structure",
            description=(
                "Return a directory tree of the project (skips node_modules, .git, vendor, etc.). "
                "Call this at the start of a session to orient Claude to the project layout. "
                "Pass session_id to view that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "max_depth": {"type": "integer", "default": 4,
                                 "description": "How deep to recurse (1–6)"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, view it there"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_get_project_docs",
            description=(
                "List documentation the host project already has (README, docs/**/*.md, "
                "existing OpenAPI/Swagger specs) — path and size only, no content. "
                "Swagger is documentation/testing tooling, not a build requirement: use this "
                "to see what already exists before deciding whether a feature needs new docs, "
                "not to force swagger generation. Call agent_read_file on a specific path only "
                "if it turns out relevant — don't read everything this lists."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, look there"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_rebuild_watcher_index",
            description=(
                "Rebuild the file→cache_key reverse index used by the background file watcher. "
                "Call after adding new scan patterns or changing project_config folder roles."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),

        # ── File tools ────────────────────────────────────────────────────────
        # These let Claude read/write project files directly via MCP so it can
        # implement business logic without asking the user to copy-paste content.

        types.Tool(
            name="agent_read_file",
            description=(
                "Read a project file and return its content. "
                "Prefer offset_line + limit_lines to read only the range you actually need (1-based) "
                "instead of the whole file — full reads of large files burn tokens. Files over 60KB "
                "are truncated automatically (response includes total_lines/truncated so you can decide "
                "whether to read more). Binary files return a size note instead of content. "
                "Pass session_id to read from that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path from project root e.g. 'internal/ondc/callbacks/on_cancel.go'"},
                    "offset_line": {"type": "integer", "default": 0, "description": "Start at this line (1-based, 0 = beginning)"},
                    "limit_lines": {"type": "integer", "default": 0, "description": "Return at most N lines (0 = all)"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, resolve the path there"},
                },
                "required": ["path"],
            },
        ),
        types.Tool(
            name="agent_write_file",
            description=(
                "Write content to a project file (creates parent directories if needed). "
                "For targeted edits use agent_patch_file instead — this overwrites the whole file. "
                "Pass session_id to write into that session's worktree instead of the main project root — "
                "always do this once a worktree has been created for the session, so features stay isolated."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, write there"},
                },
                "required": ["path", "content"],
            },
        ),
        types.Tool(
            name="agent_patch_file",
            description=(
                "Replace the first (and only) occurrence of old_string with new_string in a file. "
                "Safer than agent_write_file for targeted edits. "
                "Raises STRING_NOT_FOUND if old_string is absent, AMBIGUOUS_MATCH if it appears more than once. "
                "Pass session_id to patch inside that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string", "description": "Exact text to find (must be unique in file)"},
                    "new_string": {"type": "string", "description": "Replacement text"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, patch there"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        ),
        types.Tool(
            name="agent_list_files",
            description=(
                "List files inside a project folder matching a glob pattern. "
                "Pass session_id to list inside that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "default": "", "description": "Sub-folder to list (empty = project root)"},
                    "pattern": {"type": "string", "default": "**/*", "description": "Glob pattern e.g. '**/*.go', '*.yaml'"},
                    "max_results": {"type": "integer", "default": 200},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, list there"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_get_diff",
            description=(
                "Return the current git diff (staged + unstaged). "
                "Pass path to scope to a single file. "
                "Use before agent_complete_sub_feature to confirm what changed. "
                "Pass session_id to diff that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path to scope the diff (optional)"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, diff there"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_format_file",
            description=(
                "Run the appropriate code formatter on a project file "
                "(gofmt for .go, prettier for .ts/.js, ruff for .py). "
                "Returns formatted=false with a note if no formatter is available. "
                "Pass session_id to format the file inside that session's worktree."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, format there"},
                },
                "required": ["path"],
            },
        ),
        types.Tool(
            name="agent_delete_file",
            description=(
                "Delete a project file. Only works on files, not directories. "
                "Pass session_id to delete inside that session's worktree instead of the main project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "session_id": {"type": "string", "description": "If set and the session has a worktree, delete there"},
                },
                "required": ["path"],
            },
        ),

        # ── Git Agent ─────────────────────────────────────────────────────────
        # Write operations (commit/push) require explicit user approval.
        # Protected branches (main, master, staging, prod, …) are blocked.
        # Commit format enforced: #{ticket_id} - {short desc} [{commit_type}]

        types.Tool(
            name="agent_git_status",
            description=(
                "Show working-tree status for the target project (or a session worktree). "
                "Returns branch, changed files, staged/unstaged stats, and last 10 commits."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "worktree_path": {
                        "type": "string",
                        "description": "Absolute path to a session worktree (omit for main project root)",
                    },
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_git_pull",
            description=(
                "Pull latest changes via --ff-only. Blocked on protected branches "
                "(main, master, staging, stage, prod, production, release, develop, dev). "
                "Use from a feature branch only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "worktree_path": {"type": "string"},
                    "remote": {"type": "string", "default": "origin"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_git_log_ticket",
            description=(
                "List all commits whose message starts with #{ticket_id}. "
                "Useful for feature tracing, PR description, and cherry-pick lists."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string", "description": "Redmine ticket ID (with or without #)"},
                    "worktree_path": {"type": "string"},
                },
                "required": ["ticket_id"],
            },
        ),
        types.Tool(
            name="agent_git_commit",
            description=(
                "Stage files and create a commit with enforced format:\n"
                "  #{ticket_id} - {short description} [{commit_type}]\n\n"
                "Always use the FEATURE ticket_id (not a sub-task id) so commits are traceable per feature.\n"
                "commit_type must be one of: feature, bug-fixed, review-fixes, refactor, chore, docs, test, hotfix, wip\n"
                "If files is omitted, stages all tracked modifications (git add -u).\n"
                "No Co-authored-by trailers are added."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string", "description": "Feature ticket ID used as commit prefix"},
                    "description": {"type": "string", "description": "Short description (< 72 chars)"},
                    "commit_type": {
                        "type": "string",
                        "enum": ["feature", "bug-fixed", "review-fixes", "refactor", "chore", "docs", "test", "hotfix", "wip"],
                    },
                    "worktree_path": {"type": "string"},
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Specific files to stage (omit = git add -u for all tracked changes)",
                    },
                },
                "required": ["ticket_id", "description", "commit_type"],
            },
        ),
        types.Tool(
            name="agent_git_push_request",
            description=(
                "Register a PUSH REQUEST for human approval. Does NOT push immediately.\n\n"
                "Requirements before calling this:\n"
                "  1. Run agent_get_review_context or agent_run_qa and review the diff.\n"
                "  2. Provide review_summary (≥ 20 chars) describing findings.\n"
                "  3. Branch must NOT be a protected branch.\n\n"
                "Returns approval_id. Human must call agent_git_push_confirm to execute the push, "
                "or agent_git_push_reject to cancel."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "review_summary": {
                        "type": "string",
                        "description": "Required ≥20-char summary of what was reviewed before requesting push",
                    },
                    "worktree_path": {"type": "string"},
                    "remote": {"type": "string", "default": "origin"},
                },
                "required": ["session_id", "review_summary"],
            },
        ),
        types.Tool(
            name="agent_git_push_confirm",
            description=(
                "HUMAN-ONLY: Confirm and execute a pending push approval. "
                "Performs a final protected-branch check before pushing. "
                "Pass reviewer_notes with any remarks about what was reviewed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "approval_id": {"type": "integer"},
                    "reviewer_notes": {"type": "string", "default": ""},
                },
                "required": ["approval_id"],
            },
        ),
        types.Tool(
            name="agent_git_push_reject",
            description="Reject a pending push approval. The push will not be executed.",
            inputSchema={
                "type": "object",
                "properties": {
                    "approval_id": {"type": "integer"},
                    "reason": {"type": "string", "default": ""},
                },
                "required": ["approval_id"],
            },
        ),
        types.Tool(
            name="agent_list_push_approvals",
            description=(
                "List push approvals. Filter by status: pending | approved | rejected | pushed. "
                "Omit status to list all. Used by dashboard and to check what is waiting for approval."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Filter by session (omit for all sessions)"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "approved", "rejected", "pushed"],
                        "description": "Filter by status (omit for all)",
                    },
                },
                "required": [],
            },
        ),
        types.Tool(
            name="agent_create_worktree",
            description=(
                "Create an isolated git worktree for a session under AGENT_WORKTREES_DIR/{session_id}/. "
                "Creates branch_name from base_branch if it does not already exist. "
                "Blocked if branch_name is a protected branch."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "branch_name": {"type": "string", "description": "Feature branch to create/checkout"},
                    "base_branch": {"type": "string", "default": "main", "description": "Branch to fork from"},
                },
                "required": ["session_id", "branch_name"],
            },
        ),
        types.Tool(
            name="agent_remove_worktree",
            description="Remove a session worktree and prune the worktree list.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "worktree_path": {"type": "string"},
                    "force": {"type": "boolean", "default": False},
                },
                "required": ["session_id", "worktree_path"],
            },
        ),
        types.Tool(
            name="agent_list_worktrees",
            description="List all active git worktrees for the target project.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),

        # ── Dashboard / session visibility ────────────────────────────────────

        types.Tool(
            name="agent_get_sessions_summary",
            description=(
                "List all sessions with sub-feature progress counts. "
                "Used by the dashboard and to orient Claude at conversation start."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="agent_get_session_full",
            description=(
                "Return a session's full detail: sub-features, agent messages, and analyser reports "
                "in a single call. Use to resume work on an existing session."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
            },
        ),

        # ── Tool result cache ─────────────────────────────────────────────────

        types.Tool(
            name="agent_tool_cache_stats",
            description=(
                "Return in-memory tool-result cache statistics: hit rate, entry count, TTLs, "
                "per-tool breakdown, and invalidation count. "
                "Results tagged _cached:true were served from cache without re-running the tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="agent_clear_tool_cache",
            description=(
                "Clear the in-memory tool-result cache. "
                "Use when you know project files changed outside the MCP server "
                "(e.g. manual git pull, external editor) and want guaranteed fresh reads."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]


# ── Tool dispatcher ────────────────────────────────────────────────────────────

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    try:
        # ── Cache read ────────────────────────────────────────────────────────
        hit, cached = tool_cache.get(name, arguments)
        if hit:
            data = json.loads(cached[0].text)
            data["_cached"] = True
            return [types.TextContent(type="text", text=json.dumps(data, default=str, indent=2))]

        result = _dispatch(name, arguments)

        # ── Auto-invalidate file cache on writes ──────────────────────────────
        if name in tool_cache.WRITE_TOOLS:
            path = arguments.get("path", "")
            if path:
                n = tool_cache.invalidate_path(path)
                if n:
                    _log.debug("tool_cache: invalidated %d entries for '%s'", n, path)

        # ── Auto-invalidate dependent cached reads on DB-mutating tools ───────
        # e.g. agent_set_project_config must not leave agent_get_project_config
        # serving a stale value for its TTL — see tool_cache.TOOL_INVALIDATES.
        for target in tool_cache.TOOL_INVALIDATES.get(name, ()):
            n = tool_cache.invalidate_tool(target)
            if n:
                _log.debug("tool_cache: invalidated %d entries for '%s' (triggered by '%s')", n, target, name)

        # ── Cache store ───────────────────────────────────────────────────────
        tool_cache.put(name, arguments, result)

        return result
    except AgentError as exc:
        return _err(str(exc), exc.code)
    except Exception as exc:
        _log.error("Unhandled error in tool '%s': %s", name, traceback.format_exc())
        return _err("An internal error occurred. Check server logs for details.", "UNEXPECTED_ERROR")


def _dispatch(name: str, arguments: dict) -> list[types.TextContent]:

    # ── DB / Session ──────────────────────────────────────────────────────────

    if name == "agent_init_db":
        return _ok(db.init_db())

    if name == "agent_get_session":
        return _ok(builder_main.cmd_get_session(arguments["ticket_id"]))

    if name == "agent_reset_session":
        db.soft_delete_session(arguments["session_id"])
        return _ok({"reset": True, "session_id": arguments["session_id"]})

    # ── Builder ───────────────────────────────────────────────────────────────

    if name == "agent_init_session":
        return _ok(builder_main.cmd_init(
            arguments["ticket_id"],
            arguments["feature_name"],
            no_cache=arguments.get("no_cache", False),
            feature_ticket_id=arguments.get("feature_ticket_id"),
            total_phases=arguments.get("total_phases", 1),
        ))

    if name == "agent_apply_direction":
        return _ok(builder_main.cmd_apply_direction(
            arguments["session_id"],
            arguments["direction"],
        ))

    if name == "agent_next_sub_feature":
        return _ok(builder_main.cmd_next_sub_feature(arguments["session_id"]))

    if name == "agent_complete_sub_feature":
        return _ok(builder_main.cmd_complete_sub_feature(
            arguments["session_id"],
            arguments["sub_feature_id"],
            arguments.get("impl_notes", ""),
            arguments.get("files_changed", []),
            swagger_path_str=arguments.get("swagger_path"),
            md_path_str=arguments.get("md_path"),
        ))

    if name == "agent_complete_qa":
        return _ok(builder_main.cmd_complete_qa(
            arguments["session_id"],
            arguments["sub_feature_id"],
            arguments["qa_result"],
        ))

    if name == "agent_retry_sub_feature":
        db.reset_sub_feature(arguments["sub_feature_id"])
        return _ok({"reset": True, "sub_feature_id": arguments["sub_feature_id"], "status": "pending"})

    # ── Swagger + Feature docs ─────────────────────────────────────────────────

    if name == "agent_write_swagger":
        rel = builder_swagger.append_endpoints(
            arguments["session_id"],
            arguments["sub_feature_id"],
            arguments["endpoints"],
            arguments["feature_name"],
        )
        return _ok({"swagger_path": rel})

    if name == "agent_write_feature_doc":
        rel = builder_fw.write_feature_doc(
            arguments["session_id"],
            arguments["sub_feature_id"],
            arguments["feature_name"],
            arguments["content"],
        )
        return _ok({"md_path": rel})

    # ── QA ────────────────────────────────────────────────────────────────────

    if name == "agent_run_qa":
        return _ok(builder_qa.run_qa(arguments["session_id"], arguments["sub_feature_id"]))

    # ── Analyser: Decomposer ──────────────────────────────────────────────────

    if name == "agent_get_decompose_context":
        return _ok(decomposer.cmd_get_decompose_context(arguments["session_id"]))

    if name == "agent_write_decomposition":
        return _ok(decomposer.cmd_write_decomposition(
            arguments["session_id"],
            arguments["sub_features"],
            handoff_message_id=arguments.get("handoff_message_id"),
        ))

    if name == "agent_get_review_context":
        return _ok(decomposer.cmd_get_review_context(arguments["session_id"]))

    if name == "agent_write_review":
        return _ok(decomposer.cmd_write_review(
            arguments["session_id"],
            arguments["findings"],
            handoff_message_id=arguments.get("handoff_message_id"),
        ))

    # ── Analyser: Manager ─────────────────────────────────────────────────────

    if name == "agent_register_doubt":
        return _ok(manager.cmd_register_doubt(
            arguments["session_id"],
            arguments["question"],
            context=arguments.get("context", ""),
        ))

    if name == "agent_write_decision":
        return _ok(manager.cmd_write_decision(arguments["message_id"], arguments["decision"]))

    if name == "agent_standalone_manage":
        return _ok(manager.cmd_standalone(
            arguments["question"],
            arguments["decision"],
            session_id=arguments.get("session_id"),
        ))

    # ── Analyser: Researcher ──────────────────────────────────────────────────

    if name == "agent_load_research":
        return _ok(researcher.cmd_load(
            arguments.get("session_id"),
            arguments["source"],
            arguments["mode"],
        ))

    if name == "agent_write_research_result":
        return _ok(researcher.cmd_write_result(
            arguments.get("session_id"),
            arguments["mode"],
            arguments["content"],
            source=arguments.get("source", ""),
        ))

    # ── Analysis cache ────────────────────────────────────────────────────────

    if name == "agent_get_analysis_cache":
        entry = db.get_analysis_cache(arguments["cache_key"])
        return _ok({"found": entry is not None, "entry": entry})

    if name == "agent_save_analysis_cache":
        db.save_analysis_cache(
            arguments["cache_key"],
            arguments["content"],
            arguments.get("source_files", []),
            arguments.get("token_count", 0),
            arguments.get("category", "codebase"),
        )
        return _ok({"saved": True})

    if name == "agent_check_stale":
        return _ok(check_stale(arguments["cache_key"]))

    # ── Prompt library ────────────────────────────────────────────────────────

    if name == "agent_get_prompts":
        return _ok({"prompts": db.get_prompts(arguments["category"])})

    if name == "agent_save_prompt":
        db.save_prompt(
            arguments["prompt_key"],
            arguments["category"],
            arguments["prompt_text"],
            arguments.get("variables", []),
        )
        return _ok({"saved": True})

    if name == "agent_score_prompt":
        db.score_prompt(arguments["prompt_key"], arguments["score"])
        return _ok({"scored": True})

    # ── Redmine ───────────────────────────────────────────────────────────────

    if name == "agent_fetch_ticket":
        ticket = redmine_util.fetch_ticket(
            arguments["ticket_id"],
            no_cache=arguments.get("no_cache", False),
        )
        return _ok({"ticket": ticket})

    if name == "agent_update_description":
        return _ok(redmine_util.update_description(arguments["ticket_id"], arguments["text"]))

    # ── Project config ────────────────────────────────────────────────────────

    if name == "agent_list_project_config":
        return _ok(list_project_config())

    if name == "agent_get_project_config":
        val = get_project_config(arguments["key"], arguments.get("default", ""))
        return _ok({"key": arguments["key"], "value": val})

    if name == "agent_set_project_config":
        set_project_config(arguments["key"], arguments["value"])
        return _ok({"set": True, "key": arguments["key"], "value": arguments["value"]})

    if name == "agent_list_scan_keys":
        return _ok({"keys": list_known_keys()})

    if name == "agent_show_scan_patterns":
        return _ok({
            "cache_key": arguments["cache_key"],
            "resolved_patterns": resolve_patterns(arguments["cache_key"]),
        })

    # ── Git context ───────────────────────────────────────────────────────────

    if name == "agent_get_git_context":
        return _ok(git_util.get_git_context(
            max_commits=arguments.get("max_commits", 15),
            path_filter=arguments.get("path_filter"),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_get_file_history":
        return _ok(git_util.get_file_history(
            arguments["file_path"],
            max_commits=arguments.get("max_commits", 10),
            session_id=arguments.get("session_id"),
        ))

    # ── Code search ───────────────────────────────────────────────────────────

    if name == "agent_search_code":
        return _ok(search_util.search_code(
            pattern=arguments["pattern"],
            folder=arguments.get("folder", ""),
            extensions=arguments.get("extensions"),
            max_results=arguments.get("max_results", 100),
            context_lines=arguments.get("context_lines", 0),
            case_sensitive=arguments.get("case_sensitive", False),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_get_project_structure":
        return _ok(search_util.get_project_structure(
            max_depth=arguments.get("max_depth", 4),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_get_project_docs":
        return _ok(project_docs_util.list_project_docs(session_id=arguments.get("session_id")))

    if name == "agent_rebuild_watcher_index":
        count = build_reverse_index()
        return _ok({"rebuilt": True, "indexed_file_paths": count})

    # ── File tools ────────────────────────────────────────────────────────────

    if name == "agent_read_file":
        return _ok(file_tools.read_file(
            arguments["path"],
            offset_line=arguments.get("offset_line", 0),
            limit_lines=arguments.get("limit_lines", 0),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_write_file":
        return _ok(file_tools.write_file(
            arguments["path"], arguments["content"],
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_patch_file":
        return _ok(file_tools.patch_file(
            arguments["path"],
            arguments["old_string"],
            arguments["new_string"],
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_list_files":
        return _ok(file_tools.list_files(
            folder=arguments.get("folder", ""),
            pattern=arguments.get("pattern", "**/*"),
            max_results=arguments.get("max_results", 200),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_get_diff":
        return _ok(file_tools.get_diff(
            rel_path=arguments.get("path"),
            session_id=arguments.get("session_id"),
        ))

    if name == "agent_format_file":
        return _ok(file_tools.format_file(arguments["path"], session_id=arguments.get("session_id")))

    if name == "agent_delete_file":
        return _ok(file_tools.delete_file(arguments["path"], session_id=arguments.get("session_id")))

    # ── Dashboard / session visibility ────────────────────────────────────────

    if name == "agent_get_sessions_summary":
        return _ok({"sessions": db.get_sessions_summary()})

    if name == "agent_get_session_full":
        result = db.get_session_full(arguments["session_id"])
        if not result:
            raise AgentError(f"Session {arguments['session_id']} not found", "SESSION_NOT_FOUND")
        return _ok(result)

    # ── Tool result cache ─────────────────────────────────────────────────────

    if name == "agent_tool_cache_stats":
        return _ok({
            "stats":   tool_cache.stats(),
            "entries": tool_cache.list_entries(),
        })

    if name == "agent_clear_tool_cache":
        n = tool_cache.clear()
        return _ok({"cleared": True, "entries_removed": n})

    # ── Git Agent ─────────────────────────────────────────────────────────────

    if name == "agent_git_status":
        return _ok(git_agent.git_status(
            worktree_path=arguments.get("worktree_path"),
        ))

    if name == "agent_git_pull":
        return _ok(git_agent.git_pull(
            worktree_path=arguments.get("worktree_path"),
            remote=arguments.get("remote", "origin"),
        ))

    if name == "agent_git_log_ticket":
        return _ok(git_agent.git_log_for_ticket(
            arguments["ticket_id"],
            worktree_path=arguments.get("worktree_path"),
        ))

    if name == "agent_git_commit":
        return _ok(git_agent.git_commit(
            ticket_id=arguments["ticket_id"],
            description=arguments["description"],
            commit_type=arguments["commit_type"],
            worktree_path=arguments.get("worktree_path"),
            files=arguments.get("files"),
        ))

    if name == "agent_git_push_request":
        return _ok(git_agent.request_push(
            session_id=arguments["session_id"],
            review_summary=arguments["review_summary"],
            worktree_path=arguments.get("worktree_path"),
            remote=arguments.get("remote", "origin"),
        ))

    if name == "agent_git_push_confirm":
        return _ok(git_agent.confirm_push(
            approval_id=arguments["approval_id"],
            reviewer_notes=arguments.get("reviewer_notes", ""),
        ))

    if name == "agent_git_push_reject":
        return _ok(git_agent.reject_push(
            approval_id=arguments["approval_id"],
            reason=arguments.get("reason", ""),
        ))

    if name == "agent_list_push_approvals":
        return _ok({
            "approvals": db.list_push_approvals(
                session_id=arguments.get("session_id"),
                status=arguments.get("status"),
            )
        })

    if name == "agent_create_worktree":
        result = git_agent.create_worktree(
            session_id=arguments["session_id"],
            branch_name=arguments["branch_name"],
            base_branch=arguments.get("base_branch", "main"),
        )
        db.update_session_worktree(arguments["session_id"], result["worktree_path"])
        return _ok(result)

    if name == "agent_remove_worktree":
        return _ok(git_agent.remove_worktree(
            session_id=arguments["session_id"],
            worktree_path=arguments["worktree_path"],
            force=arguments.get("force", False),
        ))

    if name == "agent_list_worktrees":
        return _ok(git_agent.list_worktrees())

    raise AgentError(f"Unknown tool: {name}", "UNKNOWN_TOOL")


# ── Entry point ────────────────────────────────────────────────────────────────

async def _run():
    db.init_db()          # ensure DB schema exists before accepting requests
    watcher_ok = start_watcher()  # background file watcher for cache staleness
    if not watcher_ok:
        _log.warning("watchdog not available — cache staleness will use on-demand mtime checks only")
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(_run())
