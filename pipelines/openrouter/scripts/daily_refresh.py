#!/usr/bin/env python3
"""Idempotent OpenRouter daily refresh. Never writes API keys into data-dashboard."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "daily_rankings_raw"
JSONL = RAW_DIR / "all_rankings.jsonl"
KEY_PATH = ROOT / "openrouter_api_key.txt"
CATALOG_PATH = ROOT / "models_catalog.json"
DASH = Path(__file__).resolve().parents[3] / "openrouter" / "data" / "openrouter.json"
SCHEMA = Path(__file__).resolve().parents[3] / "openrouter" / "SCHEMA.md"
SCRIPTS = ROOT / "scripts"
SILICON_LATEST = Path(__file__).resolve().parents[2] / "gpu" / "gpu_rental_index_latest.json"
SERIES_30D = Path(__file__).resolve().parents[2] / "gpu" / "series_30d.json"
BASE = "https://openrouter.ai/api/v1"
SH_TZ = ZoneInfo("Asia/Shanghai")
MIN_ROWS = 40

PROVIDER_MAP = {
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "meta": "Meta",
    "meta-llama": "Meta",
    "z-ai": "智谱",
    "zhipu": "智谱",
    "tencent": "腾讯",
    "stepfun": "阶跃星辰",
    "moonshotai": "Kimi",
    "moonshot": "Kimi",
    "kimi": "Kimi",
    "xiaomi": "小米",
}


def provider_of(slug: str) -> str:
    if slug == "other":
        return "Other"
    author = slug.split("/")[0].lower()
    return PROVIDER_MAP.get(author, "Other")


def out(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def load_key() -> str:
    import os
    key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not key and KEY_PATH.exists():
        # Local fallback only; never copy this file into the dashboard repo.
        key = KEY_PATH.read_text().strip()
    if not key or len(key) < 8:
        raise RuntimeError("missing OPENROUTER_API_KEY")
    return key


def api_get(path: str, params: dict, key: str, timeout: int = 60) -> dict:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{BASE}{path}?{qs}" if qs else f"{BASE}{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt < 4:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError("HTTP %s %s: %s" % (e.code, path, body[:300])) from e
    raise RuntimeError("failed %s" % path)


def jsonl_dates() -> set[str]:
    dates: set[str] = set()
    if not JSONL.exists():
        return dates
    with JSONL.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            d = row.get("date")
            if d:
                dates.add(str(d))
    return dates


def max_date(dates: set[str]) -> date | None:
    if not dates:
        return None
    return max(date.fromisoformat(d) for d in dates)


def is_complete_day(payload: dict, expected: str) -> tuple[bool, dict]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return False, {"n_rows": 0, "reason": "empty"}
    dates = {r.get("date") for r in rows}
    tokens = 0
    for r in rows:
        try:
            tokens += int(str(r.get("total_tokens") or 0))
        except Exception:
            pass
    info = {"n_rows": len(rows), "dates": sorted(str(d) for d in dates if d), "tokens_T": round(tokens / 1e12, 3)}
    ok = dates == {expected} and len(rows) >= MIN_ROWS and tokens > 0
    if not ok:
        info["reason"] = "incomplete_or_sparse"
    return ok, info


def day_highlights(rows: list, day: str) -> dict:
    by_prov: dict[str, int] = {}
    by_slug: list[tuple[int, str]] = []
    hy_flash = 0
    total = 0
    for r in rows:
        if r.get("date") != day:
            continue
        slug = str(r.get("model_permaslug") or "")
        try:
            t = int(str(r.get("total_tokens") or 0))
        except Exception:
            t = 0
        total += t
        prov = provider_of(slug)
        by_prov[prov] = by_prov.get(prov, 0) + t
        by_slug.append((t, slug))
        if "hy4-flash" in slug:
            hy_flash += t
    by_slug.sort(reverse=True)

    def T(x: int) -> float:
        return round(x / 1e12, 3)

    def pct(x: int) -> float:
        return round(100.0 * x / total, 1) if total else 0.0

    return {
        "date": day,
        "tokens_T": T(total),
        "providers": {k: {"tokens_T": T(v), "sharePct": pct(v)} for k, v in sorted(by_prov.items(), key=lambda kv: -kv[1])},
        "deepseek_T": T(by_prov.get("DeepSeek", 0)),
        "deepseekSharePct": pct(by_prov.get("DeepSeek", 0)),
        "tencent_T": T(by_prov.get("腾讯", 0)),
        "tencentSharePct": pct(by_prov.get("腾讯", 0)),
        "hy4flash_T": T(hy_flash),
        "hy4flashSharePct": pct(hy_flash),
        "top3": [{"slug": s, "tokens_T": T(t), "sharePct": pct(t)} for t, s in by_slug[:3]],
    }


def gpu_source_asof() -> str | None:
    for path, keys in (
        (SILICON_LATEST, ("asOf", "asof")),
        (SERIES_30D, ("asof", "asOf")),
    ):
        if not path.exists():
            continue
        raw = json.loads(path.read_text())
        for k in keys:
            if raw.get(k):
                return str(raw[k])[:10]
    return None


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    h.update(path.read_bytes())
    return h.hexdigest()


def contains_key(path: Path, key: str) -> bool:
    try:
        return key in path.read_text(errors="replace")
    except Exception:
        return False


def week_provider_T(week: dict, name: str) -> float:
    return round((week.get("tokens_by_provider") or {}).get(name, 0) / 1e12, 2)


def published_data_end(dash: dict) -> date | None:
    raw = ((dash.get("source") or {}).get("window") or {}).get("dataEnd")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def published_data_start(dash: dict) -> date | None:
    raw = ((dash.get("source") or {}).get("window") or {}).get("dataStart")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def cache_ahead_of_published(cache_max: date | None, published_end: date | None) -> bool:
    """True when restored rankings cache is newer than published openrouter.json."""
    if cache_max is None:
        return False
    if published_end is None:
        return True
    return cache_max > published_end


def main() -> int:
    if not DASH.exists():
        out({"status": "error", "reason": "missing dashboard json"})
        return 1
    try:
        key = load_key()
    except RuntimeError:
        out({
            "status": "skipped",
            "reason": "OPENROUTER_API_KEY is not set; leaving openrouter/data/openrouter.json unchanged",
        })
        return 0
    dash_before = json.loads(DASH.read_text())
    prev_data_end = ((dash_before.get("source") or {}).get("window") or {}).get("dataEnd")
    prev_gpu = dash_before.get("gpuRentalIndex") or {}
    prev_gpu_asof = str(prev_gpu.get("asOf") or "")[:10] or None
    prev_kpis = dash_before.get("kpis") or {}
    src_gpu_asof = gpu_source_asof()
    gpu_newer = bool(src_gpu_asof and (not prev_gpu_asof or src_gpu_asof > prev_gpu_asof))

    now_utc = datetime.now(timezone.utc)
    latest_complete = now_utc.date() - timedelta(days=1)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    have = jsonl_dates()
    have_max = max_date(have)
    published_end = published_data_end(dash_before)
    published_start = published_data_start(dash_before)
    if have_max:
        start = have_max + timedelta(days=1)
    elif published_start:
        # First run has no local jsonl: backfill from the published window so
        # compile cannot rebuild weekly series from a single new day.
        start = published_start
    else:
        start = latest_complete
    wanted: list[str] = []
    d = start
    while d <= latest_complete:
        wanted.append(d.isoformat())
        d += timedelta(days=1)

    fetched: list[str] = []
    skipped_incomplete: list[dict] = []
    new_day_rows: dict[str, list] = {}

    for day in wanted:
        payload = api_get("/datasets/rankings-daily", {"start_date": day, "end_date": day}, key)
        ok, info = is_complete_day(payload, day)
        if not ok:
            skipped_incomplete.append({"day": day, **info})
            continue
        raw_path = RAW_DIR / ("rankings_%s_%s.json" % (day, day))
        raw_path.write_text(json.dumps(payload, ensure_ascii=False) + chr(10))
        rows = payload.get("data") or []
        new_day_rows[day] = rows
        fetched.append(day)

    llm_new = bool(fetched)
    cache_dates = set(have)
    cache_dates.update(fetched)
    cache_max = max_date(cache_dates)
    published_lags_cache = cache_ahead_of_published(cache_max, published_end)
    # Rebuild from cache whenever published JSON is behind, even if no new
    # upstream day was fetched. A dry-run or failed publish can leave cache
    # ahead of main; treating that as no_update would freeze the dashboard.
    llm_rebuild = llm_new or published_lags_cache
    if not llm_rebuild and not gpu_newer:
        out({
            "status": "no_update",
            "dataEnd": prev_data_end,
            "cacheDataEnd": cache_max.isoformat() if cache_max else None,
            "gpuAsOf": prev_gpu_asof,
            "latestCompleteUtcDay": latest_complete.isoformat(),
            "skippedIncomplete": skipped_incomplete,
            "reason": "no new complete rankings day and no new GPU price day",
        })
        return 0

    now_sh = datetime.now(SH_TZ)
    stamp = now_sh.strftime("%Y%m%d-%H%M")
    backup = Path(__file__).resolve().parents[3] / "pipelines" / "scratch" / ("openrouter-daily-%s" % stamp)
    backup.mkdir(parents=True, exist_ok=True)
    for rel in [
        DASH,
        JSONL,
        CATALOG_PATH,
        ROOT / "weekly_embed.json",
        ROOT / "methodology_notes.md",
        ROOT / "enrich_summary.json",
        ROOT / "weekly_wow.csv",
        ROOT / "weekly_tokens_by_provider.csv",
        ROOT / "weekly_revenue_by_provider.csv",
        ROOT / "open_closed_weekly.csv",
    ]:
        if rel.exists():
            shutil.copy2(rel, backup / rel.name)
    (backup / "gpuRentalIndex.json").write_text(json.dumps(prev_gpu, ensure_ascii=False, indent=2) + chr(10))

    try:
        n_models = None
        if llm_rebuild:
            if fetched:
                with JSONL.open("a") as f:
                    for day in fetched:
                        for row in new_day_rows[day]:
                            f.write(json.dumps(row, ensure_ascii=False) + chr(10))
            if fetched or not CATALOG_PATH.exists():
                catalog = api_get("/models", {}, key, timeout=90)
                cat_list = catalog.get("data") if isinstance(catalog, dict) else catalog
                if not cat_list:
                    raise RuntimeError("models catalog empty")
                CATALOG_PATH.write_text(json.dumps(catalog, ensure_ascii=False) + chr(10))
                n_models = len(cat_list)
            if not JSONL.exists():
                raise RuntimeError("rankings jsonl missing; cannot rebuild openrouter/data/openrouter.json")
            if not CATALOG_PATH.exists():
                raise RuntimeError("models catalog missing; cannot rebuild openrouter/data/openrouter.json")
            for script in ("aggregate.py", "compile_dashboard.py", "enrich_dashboard.py"):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS / script)],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    timeout=900,
                )
                if proc.returncode != 0:
                    raise RuntimeError("%s failed rc=%s stderr=%s stdout=%s" % (
                        script, proc.returncode, (proc.stderr or "")[-1500:], (proc.stdout or "")[-800:]
                    ))

        if llm_rebuild:
            have_after = jsonl_dates()
            have_after_max = max_date(have_after)
            if published_end and (have_after_max is None or have_after_max < published_end):
                raise RuntimeError(
                    "rankings jsonl does not cover published dataEnd %s (have %s); refusing to rewrite history"
                    % (published_end.isoformat(), have_after_max)
                )

        gpu_synced = False
        if gpu_newer:
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "sync_gpu_rental_index.py")],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                raise RuntimeError("sync_gpu_rental_index.py failed rc=%s stderr=%s" % (
                    proc.returncode, (proc.stderr or "")[-1500:]
                ))
            gpu_synced = True

        dash = json.loads(DASH.read_text())
        if contains_key(DASH, key) or contains_key(SCHEMA, key):
            shutil.copy2(backup / "openrouter.json", DASH)
            raise RuntimeError("API key leaked into dashboard or SCHEMA; restored backup")

        schema = dash.get("schemaVersion")
        if schema != "openrouter-weekly-v2.1":
            raise RuntimeError("unexpected schemaVersion %s" % schema)

        gpu = dash.get("gpuRentalIndex") or {}
        gpu_changed = False
        if not gpu_synced:
            if gpu != prev_gpu:
                dash["gpuRentalIndex"] = prev_gpu
                DASH.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + chr(10))
                gpu = prev_gpu
            gpu_changed = False
        else:
            gpu_changed = True

        new_end = ((dash.get("source") or {}).get("window") or {}).get("dataEnd")
        kpis = dash.get("kpis") or {}
        inc = dash.get("incompleteWeek")
        catalog_n = ((dash.get("catalogDerived") or {}).get("nModels"))
        if catalog_n is None:
            catalog_n = n_models

        days_hl = [day_highlights(new_day_rows[day], day) for day in fetched]

        embed = json.loads((ROOT / "weekly_embed.json").read_text())
        weeks = embed.get("weeks") or []
        inc_week = next((w for w in reversed(weeks) if not w.get("complete")), None)
        wtd = None
        if inc_week:
            wtd = {
                "weekStart": inc_week["week_start"],
                "nDays": inc_week["n_days"],
                "tokens_T": round(inc_week["total_tokens"] / 1e12, 2),
                "revenue_M": round(inc_week["total_revenue"] / 1e6, 2),
                "tencent_T": week_provider_T(inc_week, "腾讯"),
                "deepseek_T": week_provider_T(inc_week, "DeepSeek"),
            }

        prev_rev = prev_kpis.get("revenue_M")
        rev_note = None
        if prev_kpis.get("weekStart") == kpis.get("weekStart") and prev_rev is not None and kpis.get("revenue_M") != prev_rev:
            rev_note = "catalog现价回填，收入由$%sM调至$%sM" % (prev_rev, kpis.get("revenue_M"))
        prev_models = ((dash_before.get("catalogDerived") or {}).get("nModels"))
        models_note = None
        if catalog_n is not None:
            if prev_models is not None and prev_models != catalog_n:
                models_note = "模型%s→%s" % (prev_models, catalog_n)
            else:
                models_note = "模型%s" % catalog_n

        result = {
            "status": "updated",
            "path": str(DASH),
            "md5": md5_file(DASH),
            "schemaVersion": schema,
            "asOf": dash.get("asOf"),
            "updatedAt": dash.get("updatedAt"),
            "asOfUtc": dash.get("asOfUtc"),
            "dataEnd": new_end,
            "prevDataEnd": prev_data_end,
            "kpis": kpis,
            "prevKpis": prev_kpis,
            "incompleteWeek": inc,
            "weekToDate": wtd,
            "newDays": days_hl,
            "catalogNModels": catalog_n,
            "prevCatalogNModels": prev_models,
            "revNote": rev_note,
            "modelsNote": models_note,
            "gpuAsOf": gpu.get("asOf"),
            "gpuUpdatedAt": gpu.get("updatedAt"),
            "gpuSynced": gpu_synced,
            "gpuChanged": gpu_changed,
            "gpuRows": gpu.get("rows"),
            "gpuHistoryDays": gpu.get("historyDays"),
            "schemaMdChanged": False,
            "apiKeyWritten": False,
            "pushedPages": False,
            "backupDir": str(backup),
            "skippedIncomplete": skipped_incomplete,
            "latestCompleteUtcDay": latest_complete.isoformat(),
        }
        out(result)
        return 0
    except Exception as e:
        for name, dest in (
            ("openrouter.json", DASH),
            ("all_rankings.jsonl", JSONL),
            ("models_catalog.json", CATALOG_PATH),
            ("weekly_embed.json", ROOT / "weekly_embed.json"),
            ("methodology_notes.md", ROOT / "methodology_notes.md"),
        ):
            src = backup / name
            if src.exists():
                shutil.copy2(src, dest)
        out({
            "status": "error",
            "reason": str(e)[:2000],
            "backupDir": str(backup),
        })
        return 1


if __name__ == "__main__":
    sys.exit(main())

