#!/usr/bin/env python3
"""Write/update the feature markdown documentation file."""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import contextlib

from agent._bootstrap import PROJECT_ROOT as _root  # sets sys.path
from agent.communication import db
from agent.utilities.file_ops import feature_doc_path, ensure_dir, read_file, write_file
from agent.utilities.workroot import resolve_root


_SUB_FEATURE_HEADER = "## Sub-features\n"


def _sub_feature_section(sf_name: str, content: str) -> str:
    return f"### {sf_name}\n\n{content}\n"


def write_feature_doc(session_id: str, sub_feature_id: int,
                      feature_name: str, content: str):
    """
    Creates the feature MD on first call. On subsequent calls (one per sub-feature),
    appends a new sub-feature section under ## Sub-features.
    """
    path = feature_doc_path(feature_name, session_id=session_id)
    ensure_dir(path.parent)

    # Get sub-feature name from DB
    with contextlib.closing(db.get_conn()) as conn:
        row = conn.execute("SELECT * FROM builder_data WHERE id=?", (sub_feature_id,)).fetchone()
    sf_name = dict(row)["sub_feature_name"] if row else f"Sub-feature {sub_feature_id}"

    if not path.exists():
        # First sub-feature — create the document skeleton
        header = f"# {feature_name}\n\n"
        header += f"_Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}_\n\n"
        header += "## Overview\n\n_Add feature overview here._\n\n"
        header += _SUB_FEATURE_HEADER
        header += _sub_feature_section(sf_name, content)
        write_file(path, header)
    else:
        existing = read_file(path)
        section = _sub_feature_section(sf_name, content)
        if _SUB_FEATURE_HEADER in existing:
            existing += section
        else:
            existing += f"\n{_SUB_FEATURE_HEADER}{section}"
        write_file(path, existing)

    root = resolve_root(session_id=session_id)
    rel_path = str(path.relative_to(root))
    db.update_sub_feature(sub_feature_id, md_path=rel_path)
    return rel_path


def main():
    p = argparse.ArgumentParser(description="Feature documentation writer")
    p.add_argument("--session-id", required=True)
    p.add_argument("--sub-feature-id", required=True, type=int)
    p.add_argument("--feature-name", required=True)
    p.add_argument("--content", required=True, help="Markdown content for this sub-feature section")
    args = p.parse_args()

    rel_path = write_feature_doc(
        args.session_id, args.sub_feature_id, args.feature_name, args.content
    )
    print(json.dumps({"md_path": rel_path}))


if __name__ == "__main__":
    main()
