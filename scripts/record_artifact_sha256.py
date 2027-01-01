#!/usr/bin/env python3
"""Record SHA-256 digests of freshly fetched files as a GitHub Actions output."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: record_artifact_sha256.py PATH [PATH ...]", file=sys.stderr)
        return 2
    manifest = {}
    for raw in argv[1:]:
        path = Path(raw)
        if not path.is_file():
            print(f"missing artifact source: {path}", file=sys.stderr)
            return 1
        digest = sha256(path)
        manifest[path.as_posix()] = digest
        print(f"{path.as_posix()} {digest}")
    payload = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"artifact_sha256={payload}\n")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
