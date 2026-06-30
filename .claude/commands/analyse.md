# /analyse — Analyser Agent (auto-detect mode)

Auto-detects what phase is needed based on the current session state.

---

## Step 1 — Get ticket ID

Ask: "What is the Redmine ticket ID?"

Call `agent_get_session` with `ticket_id`.

---

## Step 2 — Detect phase and act

| Session state | What to do |
|---|---|
| `found=false` | Start a fresh decomposition. Follow /build Steps 3–6, then stop at `awaiting_direction`. |
| `status=awaiting_direction` | Remind the user the decomposition is ready and waiting for their direction. Show the pending sub-features from `agent_get_review_context`. |
| `status=implementing` | Report progress: call `agent_next_sub_feature` to show which sub-features are done vs pending. Ask if the user wants to continue building or move to review. |
| `status=builder_qa` | Run the review phase: follow /build Steps 9. |
| `status=completed` | Run a QA audit: call `agent_get_review_context`, review the final state, and present a QA summary without changing session status. |
| `status=failed` | Report the failure context from the session and ask the user how to proceed. |
