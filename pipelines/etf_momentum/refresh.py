#!/usr/bin/env python3
"""Sync ETF daily bars and export momentum/data/momentum.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api.service import export_momentum_json, sync_dashboard_data  # noqa: E402


def main() -> int:
    result = sync_dashboard_data()
    print(json.dumps({"sync": result}, ensure_ascii=False))
    dest = export_momentum_json(result.get("latest_trade_date"))
    print(json.dumps({"exported": str(dest)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
