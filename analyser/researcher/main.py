#!/usr/bin/env python3
"""
Analyser — Researcher module.
Loads external data (Excel, CSV, web URL, plain text) for Claude to analyse.
Modes: report (structured analysis) | summarize (concise summary).

Library functions return dicts and raise AgentError on failure.
CLI main() wraps them with print/exit.
"""

import argparse
import csv
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication.db import AgentError
from agent.communication import db


# ── Source readers ─────────────────────────────────────────────────────────────

def _read_excel(path: Path) -> dict:
    try:
        import openpyxl
    except ImportError:
        raise AgentError("openpyxl not installed. Run: pip install openpyxl", "DEPENDENCY_MISSING")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheet_names = list(wb.sheetnames)  # capture before close
    sheets = {}
    for name in sheet_names:
        ws = wb[name]
        rows = [
            list(row) for row in ws.iter_rows(values_only=True)
            if any(cell is not None for cell in row)
        ]
        sheets[name] = rows
    wb.close()
    return {"type": "excel", "sheets": sheets, "sheet_names": sheet_names}


def _read_csv(path: Path) -> dict:
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        headers = list(reader.fieldnames or [])
    return {"type": "csv", "headers": headers, "rows": rows, "row_count": len(rows)}


def _read_text(path: Path) -> dict:
    content = path.read_text(encoding="utf-8", errors="replace")
    return {"type": "text", "content": content, "char_count": len(content)}


def _fetch_url(url: str) -> dict:
    try:
        import requests
        from bs4 import BeautifulSoup
    except ImportError:
        raise AgentError(
            "requests and beautifulsoup4 required. Run: pip install requests beautifulsoup4",
            "DEPENDENCY_MISSING",
        )

    resp = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    content_type = resp.headers.get("Content-Type", "")

    if "text/html" in content_type:
        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        text = soup.get_text(separator="\n", strip=True)
        title = soup.title.string.strip() if soup.title else urlparse(url).netloc
        return {"type": "webpage", "url": url, "title": title, "content": text}
    elif "application/json" in content_type:
        return {"type": "json", "url": url, "content": resp.json()}
    else:
        return {"type": "raw_text", "url": url, "content": resp.text}


def load_source(source: str) -> dict:
    """Load data from a file path or URL. Returns structured content dict."""
    if source.startswith("http://") or source.startswith("https://"):
        return _fetch_url(source)

    path = Path(source)
    if not path.exists():
        raise AgentError(f"File not found: {source}", "FILE_NOT_FOUND")

    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm", ".xltx"):
        return _read_excel(path)
    elif ext == ".csv":
        return _read_csv(path)
    else:
        return _read_text(path)


# ── Commands ───────────────────────────────────────────────────────────────────

def cmd_load(session_id: str | None, source: str, mode: str) -> dict:
    """Load source data and return it for Claude to analyse."""
    data = load_source(source)
    prompts = db.get_prompts(mode)

    return {
        "mode": mode,
        "session_id": session_id,
        "source": source,
        "data": data,
        "prompt_suggestion": prompts[0]["prompt_text"] if prompts else None,
        "instruction": (
            f"Analyse the data above and produce a "
            f"{'detailed report' if mode == 'report' else 'concise summary'}. "
            "Then run agent.analyser.researcher.main --write-result with your output."
        ),
    }


def cmd_write_result(session_id: str | None, mode: str, content: str, source: str = "") -> dict:
    """Persist the Claude-generated report/summary to analyser_data."""
    if session_id:
        db.insert_analyser_data(
            session_id=session_id,
            module="researcher",
            phase=mode,
            input_context=json.dumps({"source": source}),
            output=content,
            report_to_user=content,
        )

    return {
        "saved": True,
        "mode": mode,
        "session_id": session_id,
        "content_length": len(content),
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Analyser researcher CLI")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--load", action="store_true")
    g.add_argument("--write-result", action="store_true")

    p.add_argument("--mode", choices=["report", "summarize"], required=True)
    p.add_argument("--source", type=str)
    p.add_argument("--session-id", type=str)
    p.add_argument("--content", type=str)
    args = p.parse_args()

    try:
        if args.load:
            if not args.source:
                raise AgentError("--source required", "MISSING_ARG")
            result = cmd_load(args.session_id, args.source, args.mode)
        else:
            if not args.content:
                raise AgentError("--content required", "MISSING_ARG")
            result = cmd_write_result(args.session_id, args.mode, args.content, args.source or "")
        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        sys.exit(1)


if __name__ == "__main__":
    main()
