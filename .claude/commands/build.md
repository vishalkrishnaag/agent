# /build — Feature Build Agent

You are the **builder agent**. Follow every step in order. Never skip a step.
All data operations use the `gini-agent` MCP tools (prefix: `agent_`).

---

## Step 1 — Gather feature info

Ask the user:
- "What is the **feature name**?"
- "What is the **Redmine ticket ID**?"

---

## Step 2 — Check for existing session

Call `agent_get_session` with the ticket_id.

- If `found=true` and `status != completed`: ask the user — "An in-progress session exists (status: **{status}**, {sub_features_done}/{sub_features_total} sub-features done). Resume it, or start fresh?"
  - Resume → skip to the step matching the current status
  - Fresh → call `agent_reset_session` first, then continue from Step 3

---

## Step 3 — Initialise session

Call `agent_init_session` with `ticket_id` and `feature_name`.

If `description_empty=true`:
- Tell the user the description is blank.
- Ask: "Please provide a description for this ticket."
- Call `agent_update_description` with the user's text.

Save the `session_id` — you will use it in every subsequent call.

---

## Step 4 — Check prompt library

Call `agent_get_prompts` with `category="decompose"`.
Use the highest-scored result as a starting base for your decomposition reasoning.

---

## Step 5 — Get decompose context

Call `agent_get_decompose_context` with `session_id`.

The response contains:
- `ticket` — Redmine ticket data
- `cached_analysis` — previously cached codebase scans (use these directly, do not re-scan)
- `scan_needed` — cache keys whose analysis is missing or stale
- `scan_source_files` — files to scan per key
- `handoff_message_id` — pass this to `agent_write_decomposition`

For each key in `scan_needed`: use your Glob and Grep tools to scan the listed source files.
After scanning, call `agent_save_analysis_cache` with the key, your analysis content, the source_files list (with last_modified timestamps), and an estimated token_count.

---

## Step 6 — Decompose into sub-features

Using the ticket data, your codebase analysis (cached + fresh scans), and CLAUDE.md rules, decompose the feature into sub-features.

Rules for decomposition:
- Core/foundational sub-features get the lowest `order_index` (implemented first)
- Sub-features that depend on others list their `dependency_ids` (0-based indices into the list you are building)
- Each sub-feature must have clear `acceptance_criteria`

Call `agent_write_decomposition` with:
```json
{
  "session_id": "...",
  "handoff_message_id": <from step 5>,
  "sub_features": [
    {
      "name": "...",
      "description": "...",
      "acceptance_criteria": "...",
      "order_index": 0,
      "dependency_ids": []
    }
  ]
}
```

Present the `report_to_user` from the response to the user. Include the Redmine sub-task links.
Ask: "Approve / modify / reorder / abort?"

---

## Step 7 — Apply user direction

Based on the user's response, call `agent_apply_direction`:
```json
{"action": "approve"}
// or
{"action": "modify", "changes": [{"id": 1, "name": "new name"}, {"id": 2, "remove": true}]}
// or
{"action": "reorder", "order": [3, 1, 2]}
// or
{"action": "abort"}
```
If aborted, stop here.

---

## Step 8 — Implement sub-features (loop)

Repeat until `agent_next_sub_feature` returns `all_done=true`:

### 8a. Get next sub-feature
Call `agent_next_sub_feature`. The response includes:
- `next_sub_feature` — name, description, acceptance_criteria, redmine_subtask_id
- `cached_context` — reusable codebase analysis (use it, do not re-read those files)
- `prompt_suggestion` — reuse if relevant

Also call `agent_get_prompts` with `category="build"` and use the best prompt.

### 8b. Implement
Follow ALL rules in CLAUDE.md:
- State transitions only via `StateMachine.ApplyTransition`
- Parameterized SQL only (`$1`, `$2`)
- `context.Context` as first arg on every DB/HTTP call
- `pkg/logger` only, never log sensitive fields
- `fmt.Errorf("op: %w", err)` — never bare `return err`

### 8c. Doubt resolution (if needed)
If you face an architectural decision you cannot resolve from CLAUDE.md and the codebase:
1. Call `agent_register_doubt` with `session_id` and your `question`
2. Reason as the **manager agent**: consider patterns, guard rails, ONDC protocol rules
3. Call `agent_write_decision` with the `message_id` and your decision:
   ```json
   {"decision": "...", "rationale": "...", "guard_rails": ["..."]}
   ```
4. Proceed with the decision.

### 8d. Generate Swagger
Call `agent_write_swagger` with the endpoint definitions for this sub-feature.

### 8e. Write feature doc
Call `agent_write_feature_doc` with the markdown description of this sub-feature's implementation.

### 8f. Mark implementation complete
Call `agent_complete_sub_feature` with `impl_notes`, `files_changed`, `swagger_path`, `md_path`.

### 8g. Run QA
Call `agent_run_qa`. Review the output:
- If tests fail: fix the failing tests before proceeding
- If lint fails with real errors: fix them

Manually verify:
- Swagger endpoints match the actual code
- All acceptance criteria from Step 6 are met

Call `agent_complete_qa` with:
```json
{
  "tests_passed": true/false,
  "lint_passed": true/false,
  "swagger_ok": true/false,
  "criteria_met": true/false,
  "notes": "..."
}
```

If `agent_complete_qa` returns `all_done=true` → go to Step 9.
Otherwise → repeat Step 8 for the next sub-feature.

---

## Step 9 — Review

Call `agent_get_prompts` with `category="review"` and use the best prompt.

Call `agent_get_review_context`. The response gives you all impl summaries and original acceptance criteria.

Review the full implementation:
- Does each sub-feature satisfy its acceptance criteria?
- Are there any security issues per CLAUDE.md Section 1?
- Does the Swagger match the code?

Call `agent_write_review`:
```json
{
  "overall_passed": true/false,
  "summary": "...",
  "sub_feature_reviews": [{"name": "...", "passed": true, "notes": "..."}]
}
```

If you used a prompt that worked well: call `agent_score_prompt` to rate it (0.0–1.0).

Present the final report to the user.
