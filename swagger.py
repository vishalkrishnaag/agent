#!/usr/bin/env python3
"""Append/update OpenAPI 3.0 endpoints for a feature's Swagger YAML file."""

import argparse
import json

from agent._bootstrap import TARGET_PROJECT_ROOT  # sets sys.path
import yaml
from agent import state
from agent.file_ops import swagger_path, ensure_dir

_OPENAPI_SKELETON = {
    "openapi": "3.0.3",
    "info": {"title": "", "version": "1.0.0", "description": ""},
    "paths": {},
    "components": {"schemas": {}, "securitySchemes": {
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    }},
    "security": [{"BearerAuth": []}],
}


def load_or_create(feature_name: str):
    path = swagger_path(feature_name)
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


def append_endpoints(session_id: str, sub_feature_id: int, endpoints: list, feature_name: str) -> str:
    """
    endpoints: [{"path", "method", "summary", "tags", "request_body"?, "responses", "parameters"?}]
    """
    doc, path = load_or_create(feature_name)

    for ep in endpoints:
        route = ep["path"]
        method = ep["method"].lower()
        doc["paths"].setdefault(route, {})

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

    rel = str(path.relative_to(TARGET_PROJECT_ROOT))
    state.update_sub_feature(session_id, sub_feature_id, swagger_path=rel)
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
