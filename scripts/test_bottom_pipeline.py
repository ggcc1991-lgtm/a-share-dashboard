#!/usr/bin/env python3
"""Unit tests for bottom holiday skip, PCR dating, score history, and session checks."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipelines" / "bottom"))

import bottom_session  # noqa: E402
import refresh_guards as guards  # noqa: E402


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _indicator(iid: str, status: str = "watching", value=1):
    return {"id": iid, "name": iid, "value": value, "status": status}


def _snapshot(generated_at: str, as_of: str, triggered: int, score_v: int, pcr_last: str):
    ids = [
        "csi1000_vix", "margin_balance", "im_basis", "three_yin", "vol_pattern",
        "large_small_ratio", "hike_prob", "im_level", "star50", "jiuquan_sentiment",
        "pcr_3of4", "tech_six",
    ]
    indicators = []
    left = triggered
    for iid in ids:
        status = "triggered" if left > 0 else "watching"
        if status == "triggered":
            left -= 1
        indicators.append(_indicator(iid, status, 1))
    bottom = {
        "as_of": as_of,
        "generated_at": generated_at,
        "indicators": indicators,
        "triggered_count": triggered,
        "total": 12,
        "verdict": {"score": triggered},
    }
    history = {
        "csi1000_kline": [{"d": as_of, "o": 1, "c": 1, "l": 1, "h": 1, "v": 10}],
        "im_level": [{"d": as_of, "v": 1}],
        "im_basis": [{"d": as_of, "v": 1}],
        "star50": [{"d": as_of, "v": 1}],
        "large_small_ratio": [{"d": as_of, "v": 1}],
        "pcr": [{"d": pcr_last, "沪深300": 0.5}],
    }
    extra = {"hike_prob": [{"d": as_of, "v": 1}], "csi1000_vix": [{"d": as_of, "v": 1}], "jiuquan": [{"d": as_of, "v": 1}]}
    score = {"points": [{"d": as_of, "v": score_v}]}
    return bottom, history, extra, score


def main() -> int:
    results = []

    stamped = guards.stamp_pcr_history(
        [{"d": "2026-12-31", "沪深300": 0.7}, {"d": "2027-01-01", "沪深300": 0.8}],
        {"沪深300": 0.71, "中证1000": 0.9},
        "2026-12-31",
    )
    results.append({
        "test": "pcr_never_stamps_after_as_of",
        "ok": [row["d"] for row in stamped] == ["2026-12-31"] and stamped[-1]["沪深300"] == 0.71,
        "got": stamped,
    })

    skip, last = guards.should_skip_non_trading_refresh(
        "2027-01-01",
        ["2026-12-30", "2026-12-31"],
        "2026-12-31",
    )
    results.append({"test": "holiday_skip_when_latest_trading_published", "ok": skip is True and last == "2026-12-31"})

    skip, last = guards.should_skip_non_trading_refresh(
        "2027-01-01",
        ["2026-12-30", "2026-12-31"],
        "2026-12-30",
    )
    results.append({"test": "holiday_refresh_when_latest_trading_missing", "ok": skip is False and last == "2026-12-31"})

    skip, last = guards.should_skip_non_trading_refresh(
        "2026-12-31",
        ["2026-12-30", "2026-12-31"],
        "2026-12-31",
    )
    results.append({"test": "trading_day_does_not_skip", "ok": skip is False and last == "2026-12-31"})

    with tempfile.TemporaryDirectory() as td:
        data = Path(td)
        bottom, history, extra, score = _snapshot(
            "2026-12-31T14:46:41+08:00", "2026-12-31", 6, 6, "2026-12-31"
        )
        _write(data / "bottom.json", bottom)
        _write(data / "history.json", history)
        _write(data / "extra_history.json", extra)
        _write(data / "score_history.json", score)
        strict = bottom_session.validate("close", "2026-12-31", data, allow_off_session=False)
        relaxed = bottom_session.validate("close", "2026-12-31", data, allow_off_session=True)
        results.append({
            "test": "close_hour_guard_stays_strict_for_schedule",
            "ok": (not strict["ok"]) and any("close session" in p for p in strict["problems"]),
            "problems": strict["problems"],
        })
        results.append({
            "test": "manual_dry_run_allows_off_session_hour",
            "ok": relaxed["ok"] is True,
            "problems": relaxed["problems"],
        })

        bottom, history, extra, score = _snapshot(
            "2026-12-31T15:33:10+08:00", "2026-12-31", 6, 8, "2026-12-31"
        )
        _write(data / "bottom.json", bottom)
        _write(data / "history.json", history)
        _write(data / "extra_history.json", extra)
        _write(data / "score_history.json", score)
        mismatch = bottom_session.validate("close", "2026-12-31", data)
        results.append({
            "test": "score_history_mismatch_still_fails",
            "ok": (not mismatch["ok"]) and any("score last value" in p for p in mismatch["problems"]),
            "problems": mismatch["problems"],
        })

        bottom, history, extra, score = _snapshot(
            "2026-12-31T15:33:10+08:00", "2026-12-31", 8, 8, "2027-01-01"
        )
        _write(data / "bottom.json", bottom)
        _write(data / "history.json", history)
        _write(data / "extra_history.json", extra)
        _write(data / "score_history.json", score)
        future = bottom_session.validate("close", "2026-12-31", data)
        results.append({
            "test": "pcr_date_after_as_of_still_fails",
            "ok": (not future["ok"]) and any("history.pcr has date after" in p for p in future["problems"]),
            "problems": future["problems"],
        })

    published = bottom_session.validate("close", "2026-12-31", ROOT / "data")
    results.append({
        "test": "published_main_snapshot_still_validates",
        "ok": published["ok"] is True,
        "problems": published.get("problems"),
    })

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        data = work / "data"
        data.mkdir()
        for name in ("history.json", "extra_history.json", "bottom.json", "score_history.json"):
            shutil.copy2(ROOT / "data" / name, data / name)
        latest = json.loads((data / "bottom.json").read_text(encoding="utf-8"))
        latest["triggered_count"] = 6
        (data / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
        env = os.environ.copy()
        env["BOTTOM_WORK_ROOT"] = str(work)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "pipelines" / "bottom" / "build_score_history.py")],
            env=env,
            capture_output=True,
            text=True,
        )
        score = json.loads((data / "score_history.json").read_text(encoding="utf-8"))
        last = (score.get("points") or [{}])[-1]
        results.append({
            "test": "score_history_uses_live_latest_triggered_count",
            "ok": proc.returncode == 0 and last.get("d") == "2026-12-31" and last.get("v") == 6,
            "last": last,
            "stderr": proc.stderr,
        })

    print(json.dumps({"ok": all(r["ok"] for r in results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
