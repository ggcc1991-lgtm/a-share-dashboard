#!/usr/bin/env python3
"""Seed append-only GPU history from the published openrouter.json snapshot."""
from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("GITHUB_WORKSPACE") or HERE.parents[1])
DASH = REPO / "openrouter" / "data" / "openrouter.json"
JSONL = HERE / "gpu_rental_history.jsonl"


def main() -> int:
    dash = json.loads(DASH.read_text(encoding="utf-8"))
    gpu = dash.get("gpuRentalIndex") or {}
    hist = gpu.get("history") or {}
    dates = hist.get("dates") or []
    series = hist.get("series") or {}
    existing: set[tuple[str, str]] = set()
    if JSONL.exists():
        for line in JSONL.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            existing.add((str(row.get("seriesKey")), str(row.get("date"))))
    added = 0
    JSONL.parent.mkdir(parents=True, exist_ok=True)
    with JSONL.open("a", encoding="utf-8") as fh:
        for name, values in series.items():
            for i, day in enumerate(dates):
                if i >= len(values) or values[i] is None:
                    continue
                key = (str(name), str(day))
                if key in existing:
                    continue
                fh.write(json.dumps({
                    "seriesKey": name,
                    "date": day,
                    "price": values[i],
                    "source": "published_openrouter",
                }, ensure_ascii=False) + "\n")
                existing.add(key)
                added += 1
    print(json.dumps({"seeded": added, "publishedDates": len(dates), "store": str(JSONL)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
