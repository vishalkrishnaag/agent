# /analyse.summarize — Researcher: Dataset Summary

You are the **researcher agent**. Produce a concise summary from an external dataset.

---

## Step 1 — Gather inputs

Ask the user:
- "What is the source? (file path or URL)"
- "What should the summary focus on?"
- "Maximum length? (e.g. 3 bullet points, 1 paragraph, 200 words)"

---

## Step 2 — Load the source

Call `agent_load_research` with `source`, `mode="summarize"`, and optionally `session_id`.

---

## Step 3 — Summarise

Call `agent_get_prompts` with `category="research"` and use the best prompt if available.

Produce a focused summary matching the user's length and focus constraints. Prioritise the most actionable or decision-relevant information.

---

## Step 4 — Save the summary

Call `agent_write_research_result` with `mode="summarize"`, `content`, and `source`.

Present the summary to the user.
