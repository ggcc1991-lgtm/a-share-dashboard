#!/usr/bin/env python3
"""Refresh GPU rental index and sync it into openrouter.json.

Missing SILICONDATA_TOKEN skips cleanly and leaves the published JSON untouched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("GITHUB_WORKSPACE") or HERE.parents[1])
DASH = REPO / "openrouter" / "data" / "openrouter.json"


def main() -> int:
    token = (os.environ.get("SILICONDATA_TOKEN") or "").strip()
    if not token:
        print("SKIP gpu: SILICONDATA_TOKEN is not set; leaving openrouter/data/openrouter.json unchanged")
        return 0
    before = DASH.read_bytes()
    seed = subprocess.run([sys.executable, str(HERE / "seed_history.py")], check=False)
    if seed.returncode != 0:
        print("gpu history seed failed; restoring published JSON", file=sys.stderr)
        DASH.write_bytes(before)
        return seed.returncode
    refresh = subprocess.run([sys.executable, str(HERE / "refresh_gpu_rental_index.py")], check=False)
    if refresh.returncode != 0:
        DASH.write_bytes(before)
        return refresh.returncode
    sync = subprocess.run(
        [sys.executable, str(REPO / "pipelines" / "openrouter" / "scripts" / "sync_gpu_rental_index.py")],
        check=False,
    )
    if sync.returncode != 0:
        DASH.write_bytes(before)
        return sync.returncode
    after = json.loads(DASH.read_text(encoding="utf-8"))
    gpu = after.get("gpuRentalIndex") or {}
    published_dates = (((json.loads(before).get("gpuRentalIndex") or {}).get("history") or {}).get("dates") or [])
    new_dates = ((gpu.get("history") or {}).get("dates") or [])
    if published_dates and len(new_dates) < len(published_dates):
        DASH.write_bytes(before)
        print("gpu history would shrink; restored published JSON", file=sys.stderr)
        return 2
    missing = [d for d in published_dates if d not in set(new_dates)]
    if missing:
        DASH.write_bytes(before)
        print(f"gpu history lost dates {missing[:5]}; restored published JSON", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
