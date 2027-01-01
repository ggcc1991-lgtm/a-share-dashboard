#!/usr/bin/env python3
"""Fail unless each repo-relative target file matches the fetch-job SHA-256."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True, help="JSON object of repo-relative path -> sha256")
    ap.add_argument("--root", default=".", help="Workspace root")
    args = ap.parse_args()
    try:
        manifest = json.loads(args.manifest)
    except json.JSONDecodeError as exc:
        print(f"invalid artifact_sha256 manifest: {exc}", file=sys.stderr)
        return 2
    if not isinstance(manifest, dict) or not manifest:
        print("artifact_sha256 manifest is empty", file=sys.stderr)
        return 2
    root = Path(args.root)
    problems = []
    for rel, expected in sorted(manifest.items()):
        path = root / rel
        if not path.is_file():
            problems.append(f"missing downloaded artifact at {rel}")
            continue
        got = sha256(path)
        if got != expected:
            problems.append(f"{rel} sha256 {got} != fetch {expected}")
        else:
            print(f"sha256 ok {rel} {got}")
    if problems:
        for item in problems:
            print(item, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
