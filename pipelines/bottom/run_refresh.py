#!/usr/bin/env python3
"""Seed published bottom JSON into the work dir, then refresh dashboard files."""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("GITHUB_WORKSPACE") or HERE.parents[1])
WORK = HERE / "data"
FILES = ("bottom.json", "history.json", "extra_history.json", "score_history.json")
TZ = ZoneInfo("Asia/Shanghai")


def _write_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def _published_as_of() -> str | None:
    path = REPO / "data" / "bottom.json"
    if not path.is_file():
        return None
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("as_of") or "") or None
    except Exception:
        return None


def _trading_days() -> list[str]:
    import akshare as ak
    import ak_compat
    import refresh_guards as guards

    cal = ak_compat.trade_calendar(ak)
    raw = cal["trade_date"].tolist() if hasattr(cal, "__getitem__") else list(cal)
    return [guards._iso(x) for x in raw if guards._iso(x)]


def maybe_skip_non_trading_day() -> bool:
    """Holiday/weekend: skip when the latest trading day is already on main."""
    import refresh_guards as guards

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    published = _published_as_of()
    try:
        days = _trading_days()
    except Exception as exc:
        print(f"[calendar] unavailable, continuing with refresh: {type(exc).__name__}: {exc}")
        return False
    skip, last_trading = guards.should_skip_non_trading_refresh(today, days, published)
    if skip:
        print("non-trading day / already up to date")
        print(json.dumps({
            "skipped": True,
            "reason": "non-trading day / already up to date",
            "today": today,
            "lastTrading": last_trading,
            "publishedAsOf": published,
        }, ensure_ascii=False))
        _write_output("skip_publish", "true")
        return True
    if last_trading and today > last_trading:
        print(f"non-trading day {today}; latest trading day {last_trading} is not yet published")
    return False


def main() -> int:
    sys.path.insert(0, str(HERE))
    if maybe_skip_non_trading_day():
        return 0
    _write_output("skip_publish", "false")
    WORK.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        src = REPO / "data" / name
        if not src.is_file():
            print(f"missing published file: {src}", file=sys.stderr)
            return 1
        shutil.copy2(src, WORK / name)
    os.environ["BOTTOM_WORK_ROOT"] = str(HERE)
    import refresh_data

    refresh_data.main()
    latest = WORK / "latest.json"
    if latest.is_file():
        shutil.copy2(latest, WORK / "bottom.json")
    missing = [name for name in FILES if not (REPO / "data" / name).is_file()]
    if missing:
        print(f"refresh did not write {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
