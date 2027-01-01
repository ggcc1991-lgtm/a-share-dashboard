#!/usr/bin/env python3
"""Run the OpenRouter daily refresh. Missing key skips without touching JSON."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("GITHUB_WORKSPACE") or HERE.parents[1])
DASH = REPO / "openrouter" / "data" / "openrouter.json"


def main() -> int:
    key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not key:
        print("SKIP openrouter: OPENROUTER_API_KEY is not set; leaving openrouter/data/openrouter.json unchanged")
        return 0
    before = DASH.read_bytes()
    proc = subprocess.run(
        [sys.executable, str(HERE / "scripts" / "daily_refresh.py")],
        cwd=str(HERE),
        check=False,
    )
    if proc.returncode != 0:
        DASH.write_bytes(before)
        return proc.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
