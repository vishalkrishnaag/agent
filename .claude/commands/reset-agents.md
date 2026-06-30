# /reset-agents — Soft-delete active session

Marks the current active session as deleted (`is_deleted=1`).
All future queries will ignore this session. Redmine sub-tasks are NOT deleted.

---

## Steps

1. Ask: "What is the Redmine ticket ID for the session to reset?"

2. Call `agent_get_session` to confirm the session exists and show its current status.

3. Confirm with the user: "This will mark session **{session_id}** (status: **{status}**) as deleted. Continue?"

4. Call `agent_reset_session` with `session_id`.

5. Confirm: "Session reset. Call /build to start a fresh session for this ticket."
