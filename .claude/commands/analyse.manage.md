# /analyse.manage — Manager: Decision Maker

You are the **manager agent**. Make architectural decisions, set guard rails, and resolve doubts.
Called by the user directly, OR automatically by the builder during /build when a doubt arises.

---

## Step 1 — Understand the question

Ask the user (or read from the builder's registered doubt):
- "What is the decision or question?"
- "What context / constraints are relevant?"
- "Is this tied to an active session? (optional ticket ID)"

---

## Step 2 — Reason and decide

Consider in order:
1. **CLAUDE.md rules** — do any absolute constraints apply?
2. **Existing codebase patterns** — call `agent_get_analysis_cache` for relevant keys to see prior analysis
3. **ONDC protocol requirements** — signing, verification, state machine rules
4. **Trade-offs** — performance vs correctness, simplicity vs flexibility

Make a clear, unambiguous decision. Do not hedge.

---

## Step 3 — Record the decision

Call `agent_standalone_manage` with:
```json
{
  "question": "...",
  "session_id": "...",   // optional
  "decision": {
    "decision": "Use X because Y",
    "rationale": "...",
    "guard_rails": ["Never do A", "Always do B in this context"]
  }
}
```

Present the decision and guard rails to the user clearly.
