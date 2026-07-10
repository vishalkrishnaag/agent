#!/usr/bin/env python3
"""
Researcher — loads external data (Excel, CSV, web URL, plain text) for Claude to analyse.
Modes: report (structured analysis) | summarize (concise summary).
Claude presents the result directly to the user; nothing is persisted here by default.
"""

import argparse
import csv
import json
from pathlib import Path
from urllib.parse import urlparse

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.state import AgentError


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
    import httpx
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        raise AgentError("beautifulsoup4 not installed. Run: pip install beautifulsoup4", "DEPENDENCY_MISSING")

    with httpx.Client(timeout=20, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True) as client:
        resp = client.get(url)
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


def cmd_load(source: str, mode: str) -> dict:
    data = load_source(source)
    return {
        "mode": mode,
        "source": source,
        "data": data,
        "instruction": (
            f"Analyse the data above and produce a "
            f"{'detailed report' if mode == 'report' else 'concise summary'}. "
            "Present it directly to the user."
        ),
    }


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Researcher CLI — load external data for analysis")
    p.add_argument("--mode", choices=["report", "summarize"], required=True)
    p.add_argument("--source", type=str, required=True)
    args = p.parse_args()

    try:
        result = cmd_load(args.source, args.mode)
        print(json.dumps(result, default=str))
    except AgentError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
        import sys
        sys.exit(1)


if __name__ == "__main__":
    main()
