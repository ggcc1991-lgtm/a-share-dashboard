#!/usr/bin/env python3
"""Prove OpenRouter refresh rebuilds published JSON when cache is ahead of main."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "pipelines" / "openrouter" / "scripts" / "daily_refresh.py"
WORKFLOW = ROOT / ".github" / "workflows" / "refresh-openrouter.yml"
PUBLISHED_END = "2026-12-24"
CACHE_END = "2026-12-31"
TEST_KEY = "test-openrouter-key-123"


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def published_dash(data_end: str) -> dict:
    return {
        "schemaVersion": "openrouter-weekly-v2.1",
        "asOf": "2026-12-25 08:39 Asia/Shanghai",
        "updatedAt": "2026-12-25 08:39 Asia/Shanghai",
        "source": {"window": {"dataStart": "2025-10-01", "dataEnd": data_end}},
        "kpis": {"weekStart": "2026-12-14", "revenue_M": 110.93},
        "gpuRentalIndex": {"asOf": "2026-12-23"},
        "catalogDerived": {"nModels": 1},
    }


def write_rankings_cache(raw_dir: Path, start: str, end: str) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    jsonl = raw_dir / "all_rankings.jsonl"
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    with jsonl.open("w", encoding="utf-8") as fh:
        while day <= last:
            fh.write(json.dumps({
                "date": day.isoformat(),
                "model_permaslug": "deepseek/deepseek-chat",
                "total_tokens": "1000",
            }, ensure_ascii=False) + "\n")
            day += timedelta(days=1)


def stub_scripts(scripts_dir: Path) -> None:
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "aggregate.py").write_text(
        """#!/usr/bin/env python3
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
dates = []
with open(ROOT / "daily_rankings_raw" / "all_rankings.jsonl", encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if line:
            dates.append(json.loads(line)["date"])
embed = {
    "data_start": min(dates),
    "data_end": max(dates),
    "providers": ["DeepSeek"],
    "weeks": [{
        "week_start": "2026-12-21",
        "week_end": "2026-12-27",
        "n_days": 4,
        "complete": False,
        "tokens_by_provider": {"腾讯": 0, "DeepSeek": 1},
        "total_tokens": 1,
        "total_revenue": 1,
    }],
}
(ROOT / "weekly_embed.json").write_text(json.dumps(embed), encoding="utf-8")
""",
        encoding="utf-8",
    )
    (scripts_dir / "compile_dashboard.py").write_text(
        """#!/usr/bin/env python3
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
DASH = Path(__file__).resolve().parents[3] / "openrouter" / "data" / "openrouter.json"
embed = json.loads((ROOT / "weekly_embed.json").read_text(encoding="utf-8"))
dash = json.loads(DASH.read_text(encoding="utf-8"))
window = dict((dash.get("source") or {}).get("window") or {})
window["dataStart"] = embed["data_start"]
window["dataEnd"] = embed["data_end"]
src = dict(dash.get("source") or {})
src["window"] = window
dash["source"] = src
DASH.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    (scripts_dir / "enrich_dashboard.py").write_text(
        """#!/usr/bin/env python3
import json
from pathlib import Path
DASH = Path(__file__).resolve().parents[3] / "openrouter" / "data" / "openrouter.json"
dash = json.loads(DASH.read_text(encoding="utf-8"))
dash["schemaVersion"] = "openrouter-weekly-v2.1"
DASH.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )


def load_refresh(script_path: Path):
    spec = importlib.util.spec_from_file_location("daily_refresh_under_test", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fake_api(path: str, params: dict, key: str, timeout: int = 60) -> dict:
    if path == "/models":
        return {"data": [{"id": "deepseek/deepseek-chat"}]}
    # Incomplete payload: no new complete upstream day is fetched.
    return {"data": []}


def run_refresh(cache_end: str, published_end: str) -> tuple[int, dict, dict, dict]:
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        scripts = work / "pipelines" / "openrouter" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(SCRIPT, scripts / "daily_refresh.py")
        stub_scripts(scripts)
        dash_path = work / "openrouter" / "data" / "openrouter.json"
        write_json(dash_path, published_dash(published_end))
        write_rankings_cache(
            work / "pipelines" / "openrouter" / "daily_rankings_raw",
            "2026-12-20",
            cache_end,
        )
        write_json(
            work / "pipelines" / "openrouter" / "models_catalog.json",
            {"data": [{"id": "deepseek/deepseek-chat"}]},
        )
        before = json.loads(dash_path.read_text(encoding="utf-8"))
        old_key = os.environ.get("OPENROUTER_API_KEY")
        os.environ["OPENROUTER_API_KEY"] = TEST_KEY
        buf = io.StringIO()
        try:
            mod = load_refresh(scripts / "daily_refresh.py")
            mod.api_get = fake_api
            with redirect_stdout(buf):
                rc = mod.main()
        finally:
            if old_key is None:
                os.environ.pop("OPENROUTER_API_KEY", None)
            else:
                os.environ["OPENROUTER_API_KEY"] = old_key
        after = json.loads(dash_path.read_text(encoding="utf-8"))
        try:
            payload = json.loads(buf.getvalue().strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            payload = {"stdout": buf.getvalue()}
        return rc, before, after, payload


def data_end(dash: dict) -> str | None:
    return ((dash.get("source") or {}).get("window") or {}).get("dataEnd")


def main() -> int:
    results = []

    rc, before, after, payload = run_refresh(CACHE_END, PUBLISHED_END)
    results.append({
        "test": "cache_ahead_of_published_rebuilds_json",
        "ok": (
            rc == 0
            and payload.get("status") == "updated"
            and data_end(before) == PUBLISHED_END
            and data_end(after) == CACHE_END
        ),
        "rc": rc,
        "status": payload.get("status"),
        "beforeEnd": data_end(before),
        "afterEnd": data_end(after),
        "payload": payload,
    })

    rc, before, after, payload = run_refresh(PUBLISHED_END, PUBLISHED_END)
    results.append({
        "test": "cache_matches_published_stays_no_update",
        "ok": (
            rc == 0
            and payload.get("status") == "no_update"
            and data_end(after) == PUBLISHED_END
            and after == before
        ),
        "rc": rc,
        "status": payload.get("status"),
        "afterEnd": data_end(after),
    })

    workflow = WORKFLOW.read_text(encoding="utf-8")
    results.append({
        "test": "dry_run_restores_cache_without_saving",
        "ok": (
            "actions/cache/restore@v4" in workflow
            and "actions/cache/save@v4" in workflow
            and "inputs.dry_run != true" in workflow
            and "uses: actions/cache@v4" not in workflow
        ),
    })

    print(json.dumps({"ok": all(r["ok"] for r in results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
