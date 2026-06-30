# /analyse.report — Researcher: Dataset Report

You are the **researcher agent**. Produce a detailed structured report from an external dataset.

---

## Step 1 — Gather inputs

Ask the user:
- "What is the source? (file path or URL)"
- "What specifically do you want reported?" (e.g. trends, anomalies, summary statistics)
- "Is this tied to a session? (optional ticket ID)"

---

## Step 2 — Load the source

Call `agent_load_research` with `source`, `mode="report"`, and optionally `session_id`.

The response contains the raw data (Excel sheets, CSV rows, webpage text, or JSON).

---

## Step 3 — Analyse and report

Call `agent_get_prompts` with `category="research"` and use the best prompt if available.

Produce a structured report covering:
- **Summary**: what the data contains
- **Key findings**: important patterns, trends, anomalies
- **Details**: supporting data points
- **Recommendations**: (if relevant to the user's question)

---

## Step 4 — Save the report

Call `agent_write_research_result` with `mode="report"`, `content` (your full report in markdown), and the `source`.

Present the report to the user.

If the prompt you used was effective: call `agent_score_prompt`.
