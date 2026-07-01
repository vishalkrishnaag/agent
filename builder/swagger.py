#!/usr/bin/env python3
"""Append/update OpenAPI 3.0 endpoints for a feature's Swagger YAML file."""

import argparse
import json
import sys
from pathlib import Path

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
import yaml
from agent.communication import db
from agent.utilities.file_ops import swagger_path, ensure_dir
from agent.utilities.workroot import resolve_root

_OPENAPI_SKELETON = {
    "openapi": "3.0.3",
    "info": {"title": "", "version": "1.0.0", "description": ""},
    "paths": {},
    "components": {"schemas": {}, "securitySchemes": {
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    }},
    "security": [{"BearerAuth": []}],
}


def load_or_create(feature_name: str, session_id: str | None = None) -> dict:
    path = swagger_path(feature_name, session_id=session_id)
    if path.exists():
        with open(path) as f:
            doc = yaml.safe_load(f) or {}
        if "paths" not in doc:
            doc["paths"] = {}
        return doc, path

    doc = dict(_OPENAPI_SKELETON)
    doc["info"]["title"] = feature_name
    doc["info"]["description"] = f"API documentation for {feature_name}"
    ensure_dir(path.parent)
    return doc, path


def append_endpoints(session_id: str, sub_feature_id: int, endpoints: list, feature_name: str):
    """
    endpoints is a list of dicts:
    [
      {
        "path": "/payments/initiate",
        "method": "post",
        "summary": "Initiate payment",
        "tags": ["Payments"],
        "request_body": {...},    # optional, maps to requestBody
        "responses": {...},       # required
        "parameters": [...]       # optional
      }
    ]
    """
    doc, path = load_or_create(feature_name, session_id=session_id)

    for ep in endpoints:
        route = ep["path"]
        method = ep["method"].lower()
        if route not in doc["paths"]:
            doc["paths"][route] = {}

        operation = {
            "summary": ep.get("summary", ""),
            "tags": ep.get("tags", []),
            "responses": ep.get("responses", {"200": {"description": "Success"}}),
        }
        if ep.get("request_body"):
            operation["requestBody"] = ep["request_body"]
        if ep.get("parameters"):
            operation["parameters"] = ep["parameters"]
        if ep.get("description"):
            operation["description"] = ep["description"]

        doc["paths"][route][method] = operation

    with open(path, "w") as f:
        yaml.dump(doc, f, sort_keys=False, allow_unicode=True)

    # Update builder_data with swagger path
    root = resolve_root(session_id=session_id)
    rel = str(path.relative_to(root))
    db.update_sub_feature(sub_feature_id, swagger_path=rel)

    return rel


def main():
    p = argparse.ArgumentParser(description="Swagger YAML builder")
    p.add_argument("--session-id", required=True)
    p.add_argument("--sub-feature-id", required=True, type=int)
    p.add_argument("--feature-name", required=True)
    p.add_argument("--endpoints", required=True, help="JSON array of endpoint definitions")
    args = p.parse_args()

    endpoints = json.loads(args.endpoints)
    rel_path = append_endpoints(args.session_id, args.sub_feature_id, endpoints, args.feature_name)
    print(json.dumps({"swagger_path": rel_path, "endpoints_added": len(endpoints)}))


if __name__ == "__main__":
    main()
