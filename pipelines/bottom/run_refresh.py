#!/usr/bin/env python3
"""Seed published bottom JSON into the work dir, then refresh dashboard files."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("GITHUB_WORKSPACE") or HERE.parents[1])
WORK = HERE / "data"
FILES = ("bottom.json", "history.json", "extra_history.json", "score_history.json")


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        src = REPO / "data" / name
        if not src.is_file():
            print(f"missing published file: {src}", file=sys.stderr)
            return 1
        shutil.copy2(src, WORK / name)
    os.environ["BOTTOM_WORK_ROOT"] = str(HERE)
    sys.path.insert(0, str(HERE))
    import refresh_data

    refresh_data.main()
    missing = [name for name in FILES if not (REPO / "data" / name).is_file()]
    if missing:
        print(f"refresh did not write {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
