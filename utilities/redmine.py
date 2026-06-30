#!/usr/bin/env python3
"""Redmine API client with local cache, httpx, and tenacity retry. CLI + importable module."""

import argparse
import json
import os
import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception

from agent.communication import db as _db

_CONFIG_PATH = Path(__file__).parent.parent / "config.env"


def _load_config():
    if not _CONFIG_PATH.exists():
        return
    with open(_CONFIG_PATH) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, _, value = line.partition('=')
                if value.strip():
                    os.environ[key.strip()] = value.strip()


def _base_url() -> str:
    _load_config()
    url = os.environ.get("REDMINE_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("REDMINE_URL not set in agent/config.env")
    return url


def _api_key() -> str:
    _load_config()
    key = os.environ.get("REDMINE_API_KEY", "")
    if not key:
        raise RuntimeError("REDMINE_API_KEY not set in agent/config.env")
    return key


def _headers() -> dict:
    return {"X-Redmine-API-Key": _api_key(), "Content-Type": "application/json"}


def _is_transient(exc: BaseException) -> bool:
    """Only retry on network errors and 5xx — never on 4xx (client errors)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError))


_retry = retry(
    retry=retry_if_exception(_is_transient),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    reraise=True,
)


@_retry
def fetch_ticket(ticket_id: str, no_cache: bool = False) -> dict:
    """Fetch a Redmine issue. Returns the issue dict. Retries on 5xx/network errors."""
    if not no_cache:
        cached = _db.get_redmine_cache(ticket_id)
        if cached:
            return cached

    url = f"{_base_url()}/issues/{ticket_id}.json"
    with httpx.Client(timeout=15) as client:
        resp = client.get(url, headers=_headers())
    resp.raise_for_status()
    data = resp.json()["issue"]
    _db.save_redmine_cache(ticket_id, data)
    return data


@_retry
def update_description(ticket_id: str, description: str) -> dict:
    """Update an issue description and invalidate cache."""
    url = f"{_base_url()}/issues/{ticket_id}.json"
    payload = {"issue": {"description": description}}
    with httpx.Client(timeout=15) as client:
        resp = client.put(url, headers=_headers(), json=payload)
    resp.raise_for_status()
    fresh = fetch_ticket(ticket_id, no_cache=True)
    _db.save_redmine_cache(ticket_id, fresh)
    return {"updated": True, "ticket_id": ticket_id}


@_retry
def create_subtask(parent_id: str, subject: str, description: str,
                   tracker_id: int = 1, priority_id: int = 2) -> dict:
    """Create a child issue under parent_id. Retries on transient failures."""
    url = f"{_base_url()}/issues.json"
    payload = {
        "issue": {
            "subject": subject,
            "description": description,
            "parent_issue_id": int(parent_id),
            "tracker_id": tracker_id,
            "priority_id": priority_id,
        }
    }
    with httpx.Client(timeout=15) as client:
        resp = client.post(url, headers=_headers(), json=payload)
    resp.raise_for_status()
    return resp.json()["issue"]


@_retry
def update_ticket_status(ticket_id: str, status_id: int) -> dict:
    """Update issue status by status_id."""
    url = f"{_base_url()}/issues/{ticket_id}.json"
    payload = {"issue": {"status_id": status_id}}
    with httpx.Client(timeout=15) as client:
        resp = client.put(url, headers=_headers(), json=payload)
    resp.raise_for_status()
    return {"updated": True, "ticket_id": ticket_id, "status_id": status_id}


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Redmine API utility")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--fetch", action="store_true")
    g.add_argument("--update-description", action="store_true")
    g.add_argument("--create-subtask", action="store_true")
    g.add_argument("--update-status", action="store_true")

    p.add_argument("--ticket-id", type=str)
    p.add_argument("--parent-id", type=str)
    p.add_argument("--subject", type=str)
    p.add_argument("--description", type=str, default="")
    p.add_argument("--text", type=str)
    p.add_argument("--status-id", type=int)
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()

    try:
        if args.fetch:
            if not args.ticket_id:
                print(json.dumps({"error": "--ticket-id required", "code": "MISSING_ARG"}))
                sys.exit(1)
            print(json.dumps({"ticket": fetch_ticket(args.ticket_id, no_cache=args.no_cache)}))

        elif args.update_description:
            if not args.ticket_id or args.text is None:
                print(json.dumps({"error": "--ticket-id and --text required", "code": "MISSING_ARG"}))
                sys.exit(1)
            print(json.dumps(update_description(args.ticket_id, args.text)))

        elif args.create_subtask:
            if not all([args.parent_id, args.subject]):
                print(json.dumps({"error": "--parent-id and --subject required", "code": "MISSING_ARG"}))
                sys.exit(1)
            print(json.dumps({"subtask": create_subtask(args.parent_id, args.subject, args.description)}))

        elif args.update_status:
            if not args.ticket_id or args.status_id is None:
                print(json.dumps({"error": "--ticket-id and --status-id required", "code": "MISSING_ARG"}))
                sys.exit(1)
            print(json.dumps(update_ticket_status(args.ticket_id, args.status_id)))

    except httpx.HTTPStatusError as exc:
        print(json.dumps({"error": f"Redmine API error: {exc}", "code": "REDMINE_HTTP_ERROR",
                          "status_code": exc.response.status_code}))
        sys.exit(1)
    except Exception as exc:
        print(json.dumps({"error": str(exc), "code": "UNEXPECTED_ERROR"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
