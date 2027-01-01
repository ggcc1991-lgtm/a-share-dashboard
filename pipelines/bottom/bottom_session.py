#!/usr/bin/env python3
"""Parameterized bottom-column checker.

Replaces the per-session /workspace/bottom-MMDD-{noon,close}-tools pattern for
validation and publish dry-run. It does not refresh market data and does not
rewrite production files. Existing routine paths are left untouched.

Usage:
  python3 bottom_session.py --session noon|close --date YYYY-MM-DD --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "data"
FILES = ["bottom.json", "history.json", "extra_history.json", "score_history.json"]
PUBLISHER = REPO / "scripts" / "auto_publish.py"


def load(path: Path):
    def bad(value):
        raise ValueError(value)
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=bad)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def series_map(obj):
    out = {}
    def walk(node, prefix):
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{prefix}.{key}" if prefix else str(key)
                if isinstance(value, list) and value and isinstance(value[0], dict) and "d" in value[0]:
                    out[child] = value
                elif isinstance(value, dict):
                    walk(value, child)
    walk(obj, "")
    return out


def validate(session: str, date: str, data_dir: Path | None = None, allow_off_session: bool = False) -> dict:
    problems = []
    notes = []
    root = data_dir or DATA
    paths = {name: root / name for name in FILES}
    for name, path in paths.items():
        if not path.is_file():
            problems.append(f"missing {path}")
    if problems:
        return {"ok": False, "problems": problems}

    bottom = load(paths["bottom.json"])
    history = load(paths["history.json"])
    extra = load(paths["extra_history.json"])
    score = load(paths["score_history.json"])

    if bottom.get("as_of") != date:
        problems.append(f"bottom.as_of {bottom.get('as_of')} != {date}")
    generated = str(bottom.get("generated_at") or "")
    if not generated.startswith(date):
        problems.append(f"generated_at {generated} is not on {date}")
    hour = None
    if "T" in generated:
        try:
            hour = int(generated.split("T", 1)[1][:2])
        except ValueError:
            hour = None
    if not allow_off_session:
        if session == "noon" and hour is not None and not (11 <= hour <= 13):
            problems.append(f"noon session but generated_at hour is {hour}")
        if session == "close" and hour is not None and hour < 15:
            problems.append(f"close session but generated_at hour is {hour}")

    indicators = bottom.get("indicators") or []
    if len(indicators) != 12:
        problems.append(f"indicator count {len(indicators)} != 12")
    ids = [item.get("id") for item in indicators]
    if len(ids) != len(set(ids)):
        problems.append("duplicate indicator ids")
    triggered = 0
    for item in indicators:
        if item.get("value") in (None, ""):
            problems.append(f"missing value: {item.get('name')}")
        if item.get("status") not in ("triggered", "watching"):
            problems.append(f"bad status: {item.get('name')}")
        if item.get("status") == "triggered":
            triggered += 1
    if triggered != bottom.get("triggered_count"):
        problems.append(f"triggered_count {bottom.get('triggered_count')} != counted {triggered}")
    verdict_score = ((bottom.get("verdict") or {}).get("score"))
    if verdict_score != bottom.get("triggered_count"):
        problems.append(f"verdict.score {verdict_score} != triggered_count {bottom.get('triggered_count')}")

    points = score.get("points") or []
    if not points:
        problems.append("score_history.points empty")
    else:
        last = points[-1]
        if last.get("d") != date:
            problems.append(f"score last date {last.get('d')} != {date}")
        if last.get("v") != bottom.get("triggered_count"):
            problems.append(f"score last value {last.get('v')} != triggered_count {bottom.get('triggered_count')}")

    for label, obj in (("history", history), ("extra_history", extra), ("score_history", score)):
        for name, arr in series_map(obj).items():
            dates = [row.get("d") for row in arr]
            if dates != sorted(dates) or len(dates) != len(set(dates)):
                problems.append(f"{label}.{name} dates not strictly increasing")
            if dates and dates[-1] > date:
                problems.append(f"{label}.{name} has date after {date}: {dates[-1]}")
            notes.append(f"{label}.{name} n={len(arr)} last={dates[-1] if dates else None}")

    kline = history.get("csi1000_kline") or []
    if kline:
        k = kline[-1]
        if not (k.get("l") <= min(k.get("o"), k.get("c")) <= max(k.get("o"), k.get("c")) <= k.get("h")):
            problems.append("latest kline OHLC inconsistent")
        if not (isinstance(k.get("v"), (int, float)) and k.get("v") > 0):
            problems.append("latest kline volume missing")

    by = {item.get("id"): item for item in indicators}
    for key, indicator in (
        ("im_level", "im_level"),
        ("im_basis", "im_basis"),
        ("star50", "star50"),
        ("large_small_ratio", "large_small_ratio"),
    ):
        arr = history.get(key) or []
        if arr and indicator in by and arr[-1].get("v") != by[indicator].get("value"):
            problems.append(f"history.{key} last value != indicator {indicator}")

    return {
        "ok": not problems,
        "problems": problems,
        "notes": notes,
        "as_of": bottom.get("as_of"),
        "generated_at": bottom.get("generated_at"),
        "triggered_count": bottom.get("triggered_count"),
        "total": bottom.get("total"),
        "files": {name: {"bytes": paths[name].stat().st_size, "sha256": sha256(paths[name])} for name in FILES},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", choices=["noon", "close"], required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--dry-run", action="store_true", default=True)
    ap.add_argument("--data-dir", help="Directory containing the four bottom JSON files")
    ap.add_argument(
        "--allow-off-session",
        action="store_true",
        help="Skip noon/close hour windows so a manual dry-run outside 15:xx can still validate.",
    )
    args = ap.parse_args()
    report = validate(
        args.session,
        args.date,
        Path(args.data_dir) if args.data_dir else None,
        allow_off_session=args.allow_off_session,
    )
    pub = subprocess.run(
        [sys.executable, str(PUBLISHER), "--column", "bottom", "--dry-run"],
        capture_output=True,
        text=True,
    )
    try:
        publish = json.loads(pub.stdout)
    except json.JSONDecodeError:
        publish = {"stdout": pub.stdout, "stderr": pub.stderr}
    report["publish_dry_run"] = publish
    report["publish_exit"] = pub.returncode
    report["session"] = args.session
    report["date"] = args.date
    report["mutated_production"] = False
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"] or pub.returncode != 0:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
