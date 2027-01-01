#!/usr/bin/env python3
"""Enrich data-dashboard openrouter.json with high-value OpenRouter Data API sections.

Reads existing weekly Token/Revenue JSON, fetches additive datasets, writes
openrouter-weekly-v2. API key stays outside data-dashboard/.
"""
from __future__ import annotations

import json
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DASH_JSON = Path(__file__).resolve().parents[3] / "openrouter" / "data" / "openrouter.json"
KEY_PATH = ROOT / "openrouter_api_key.txt"
CATALOG_PATH = ROOT / "models_catalog.json"
RAW_DIR = ROOT / "enrich_raw"
RAW_DIR.mkdir(exist_ok=True)

BASE = "https://openrouter.ai/api/v1"
SH_TZ = ZoneInfo("Asia/Shanghai")

PROVIDER_ORDER = [
    "DeepSeek", "OpenAI", "Anthropic", "Google", "Meta",
    "智谱", "腾讯", "阶跃星辰", "Kimi", "小米", "Other",
]

CONTEXT_BUCKETS = ["1K", "10K", "100K", "1M", "10M"]


def provider_of(slug: str) -> str:
    if slug == "other":
        return "Other"
    author = slug.split("/")[0].lower()
    mapping = {
        "deepseek": "DeepSeek", "openai": "OpenAI", "anthropic": "Anthropic",
        "google": "Google", "meta": "Meta", "meta-llama": "Meta",
        "z-ai": "智谱", "zhipu": "智谱", "tencent": "腾讯",
        "stepfun": "阶跃星辰", "moonshotai": "Kimi", "moonshot": "Kimi",
        "kimi": "Kimi", "xiaomi": "小米",
    }
    return mapping.get(author, "Other")


def load_key() -> str:
    import os
    env_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if env_key:
        return env_key
    if KEY_PATH.exists():
        return KEY_PATH.read_text().strip()
    raise RuntimeError("missing OPENROUTER_API_KEY")


def api_get(path: str, params: dict, key: str, sleep_s: float = 2.2) -> dict:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{BASE}{path}?{qs}" if qs else f"{BASE}{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                data = json.loads(body)
            time.sleep(sleep_s)
            return data
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt < 4:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code} {url}: {body[:500]}") from e
    raise RuntimeError(f"failed {url}")


def tok_i(v) -> int:
    try:
        return int(str(v))
    except Exception:
        return 0


def round_pct(x: float | None, nd: int = 1) -> float | None:
    if x is None:
        return None
    return round(float(x), nd)


def now_labels() -> tuple[str, str]:
    now_utc = datetime.now(timezone.utc)
    now_sh = now_utc.astimezone(SH_TZ)
    as_of = now_sh.strftime("%Y-%m-%d %H:%M Asia/Shanghai")
    as_of_utc = now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return as_of, as_of_utc


def app_rows(data: list, limit: int | None = None) -> list[dict]:
    out = []
    for row in data[: limit or len(data)]:
        tokens = tok_i(row.get("total_tokens"))
        reqs = int(row.get("total_requests") or 0)
        out.append({
            "rank": row.get("rank"),
            "app_id": row.get("app_id"),
            "app_name": row.get("app_name"),
            "total_tokens": tokens,
            "total_tokens_T": round(tokens / 1e12, 3),
            "total_requests": reqs,
            "tok_per_req": round(tokens / reqs, 1) if reqs else None,
        })
    return out


def sum_provider_tokens(rows: list[dict]) -> dict[str, int]:
    totals = defaultdict(int)
    for r in rows:
        slug = r.get("model_permaslug") or "other"
        totals[provider_of(slug)] += tok_i(r.get("total_tokens"))
    return dict(totals)


def provider_share_list(totals: dict[str, int]) -> list[dict]:
    grand = sum(totals.values()) or 1
    items = []
    for p in PROVIDER_ORDER:
        t = totals.get(p, 0)
        items.append({
            "provider": p,
            "tokens": t,
            "tokens_T": round(t / 1e12, 3),
            "sharePct": round(100.0 * t / grand, 1),
        })
    # include any unexpected keys
    for p, t in sorted(totals.items(), key=lambda kv: -kv[1]):
        if p not in PROVIDER_ORDER:
            items.append({
                "provider": p,
                "tokens": t,
                "tokens_T": round(t / 1e12, 3),
                "sharePct": round(100.0 * t / grand, 1),
            })
    items.sort(key=lambda x: -x["tokens"])
    return items


def build_catalog_derived(cat: list[dict]) -> dict:
    n = len(cat)
    n_free_suffix = 0
    n_zero_price = 0
    n_hf = 0
    n_cache_read = 0
    n_cache_write = 0
    ratios = []

    def fprice(p):
        try:
            return float(p)
        except Exception:
            return None

    for m in cat:
        mid = m.get("id") or ""
        pricing = m.get("pricing") or {}
        prompt = fprice(pricing.get("prompt"))
        completion = fprice(pricing.get("completion"))
        if ":free" in mid:
            n_free_suffix += 1
        if (prompt is not None and prompt == 0) and (completion is not None and completion == 0):
            n_zero_price += 1
        if m.get("hugging_face_id"):
            n_hf += 1
        cr = fprice(pricing.get("input_cache_read"))
        cw = fprice(pricing.get("input_cache_write"))
        if cr is not None:
            n_cache_read += 1
        if cw is not None:
            n_cache_write += 1
        if prompt and prompt > 0 and cr is not None:
            ratios.append(cr / prompt)

    free_ids = n_free_suffix  # suffix is the marketplace free signal
    return {
        "nModels": n,
        "freeSuffixCount": free_ids,
        "freeSuffixSharePct": round_pct(100.0 * free_ids / n if n else None),
        "zeroPriceCount": n_zero_price,
        "huggingFaceIdCount": n_hf,
        "huggingFaceIdSharePct": round_pct(100.0 * n_hf / n if n else None),
        "cachePricing": {
            "withInputCacheRead": n_cache_read,
            "withInputCacheWrite": n_cache_write,
            "inputCacheReadShareOfCatalogPct": round_pct(100.0 * n_cache_read / n if n else None),
            "medianCacheReadToPromptRatio": round(statistics.median(ratios), 4) if ratios else None,
            "nRatioSample": len(ratios),
            "note": "Catalog list pricing only; ratio = input_cache_read / prompt when both present. Not traffic-weighted.",
        },
        "caveats": [
            "Light catalog metrics from GET /api/v1/models snapshot; not usage-weighted.",
            "hugging_face_id nonempty ≈ open-weight listing hint, not a legal OSS claim.",
            "`:free` suffix count ≠ free traffic share.",
        ],
        "source": "Source: OpenRouter (/api/v1/models)",
    }


def main():
    key = load_key()
    dash = json.loads(DASH_JSON.read_text())
    week_start = dash["kpis"]["weekStart"]
    week_end = dash["kpis"]["weekEnd"]
    all_site_tokens = int(round(dash["kpis"]["tokens_T"] * 1e12))

    as_of, as_of_utc = now_labels()
    citation_as_of = as_of_utc

    # ---------- 1) appsWeekly ----------
    apps_pop = api_get(
        "/datasets/app-rankings",
        {"sort": "popular", "start_date": week_start, "end_date": week_end, "limit": 25},
        key,
    )
    (RAW_DIR / "apps_popular.json").write_text(json.dumps(apps_pop))
    apps_coding = api_get(
        "/datasets/app-rankings",
        {
            "sort": "popular",
            "category": "coding",
            "start_date": week_start,
            "end_date": week_end,
            "limit": 15,
        },
        key,
    )
    (RAW_DIR / "apps_coding.json").write_text(json.dumps(apps_coding))
    apps_trend = api_get(
        "/datasets/app-rankings",
        {"sort": "trending", "start_date": week_start, "end_date": week_end, "limit": 10},
        key,
    )
    (RAW_DIR / "apps_trending.json").write_text(json.dumps(apps_trend))

    trending_note = None
    if apps_trend.get("data"):
        top = apps_trend["data"][0]
        trending_note = (
            f"Trending #1 (excess growth vs prior equal windows): {top.get('app_name')} "
            f"({tok_i(top.get('total_tokens'))/1e12:.2f}T tokens in window)."
        )

    apps_weekly = {
        "weekStart": week_start,
        "weekEnd": week_end,
        "popular": app_rows(apps_pop.get("data") or [], 25),
        "coding": app_rows(apps_coding.get("data") or [], 15),
        "trendingTop": app_rows(apps_trend.get("data") or [], 10),
        "trendingNote": trending_note,
        "meta": {
            "popular": apps_pop.get("meta"),
            "coding": apps_coding.get("meta"),
            "trending": apps_trend.get("meta"),
        },
        "citation": f"Source: OpenRouter (openrouter.ai/apps), as of {apps_pop.get('meta', {}).get('as_of') or citation_as_of}.",
        "caveats": [
            "Public apps marketplace only; hidden/private apps excluded; aliases merged.",
            "Tokenizers differ by upstream provider; cross-app token compares are approximate.",
            "trending uses excess growth vs three prior equal-length windows; may return <limit.",
        ],
    }

    # ---------- 2) contextMix ----------
    bucket_totals = {}
    bucket_meta = {}
    bucket_top = {}
    for b in CONTEXT_BUCKETS:
        payload = api_get(
            "/datasets/rankings-daily",
            {
                "start_date": week_start,
                "end_date": week_end,
                "period": "week",
                "context_bucket": b,
            },
            key,
        )
        (RAW_DIR / f"context_{b}.json").write_text(json.dumps(payload))
        rows = payload.get("data") or []
        total = sum(tok_i(r.get("total_tokens")) for r in rows)
        bucket_totals[b] = total
        bucket_meta[b] = payload.get("meta")
        # top 3 models excluding other
        tops = [r for r in rows if r.get("model_permaslug") != "other"][:3]
        bucket_top[b] = [
            {
                "model_permaslug": r.get("model_permaslug"),
                "tokens_T": round(tok_i(r.get("total_tokens")) / 1e12, 3),
            }
            for r in tops
        ]

    sum_buckets = sum(bucket_totals.values()) or 1
    context_mix = {
        "weekStart": week_start,
        "weekEnd": week_end,
        "period": "week",
        "buckets": [
            {
                "bucket": b,
                "tokens": bucket_totals[b],
                "tokens_T": round(bucket_totals[b] / 1e12, 3),
                "sharePct": round(100.0 * bucket_totals[b] / sum_buckets, 1),
                "topModels": bucket_top[b],
            }
            for b in CONTEXT_BUCKETS
        ],
        "totalTokens": sum_buckets,
        "totalTokens_T": round(sum_buckets / 1e12, 3),
        "vsAllSiteTokensPct": round_pct(100.0 * sum_buckets / all_site_tokens) if all_site_tokens else None,
        "metaByBucket": bucket_meta,
        "citation": f"Source: OpenRouter (openrouter.ai/rankings), as of {citation_as_of}.",
        "caveats": [
            "Exact context_bucket slices (1K/10K/100K/1M/10M); cannot combine with category/language_type.",
            "Each slice is top-50 models + other within that bucket; shares are among returned bucket totals.",
            "Sum of buckets may not equal all-site headline tokens (coverage / ranking truncation).",
        ],
    }

    # ---------- 3) taskMix7d ----------
    task_payload = api_get("/classifications/task", {"window": "7d"}, key)
    (RAW_DIR / "task_mix_7d.json").write_text(json.dumps(task_payload))
    task_data = task_payload.get("data") or {}
    classifications = []
    for c in task_data.get("classifications") or []:
        classifications.append({
            "tag": c.get("tag"),
            "display_name": c.get("display_name"),
            "macro_category": c.get("macro_category"),
            "usage_share": c.get("usage_share"),
            "token_share": c.get("token_share"),
            "usageSharePct": round_pct(100.0 * float(c.get("usage_share") or 0), 1),
            "tokenSharePct": round_pct(100.0 * float(c.get("token_share") or 0), 1),
            "category_usage_share": c.get("category_usage_share"),
            "category_token_share": c.get("category_token_share"),
            "topModels": (c.get("models") or [])[:5],
        })
    macros = []
    for m in task_data.get("macro_categories") or []:
        macros.append({
            "key": m.get("key"),
            "label": m.get("label"),
            "usage_share": m.get("usage_share"),
            "token_share": m.get("token_share"),
            "usageSharePct": round_pct(100.0 * float(m.get("usage_share") or 0), 1),
            "tokenSharePct": round_pct(100.0 * float(m.get("token_share") or 0), 1),
        })
    task_mix = {
        "window": "7d",
        "window_days": task_data.get("window_days", 7),
        "as_of": task_data.get("as_of"),
        "macroCategories": macros,
        "classifications": classifications,
        "citation": f"Source: OpenRouter (openrouter.ai/rankings), as of {task_data.get('as_of') or citation_as_of}.",
        "caveats": [
            "Sampled classifications; absolute volumes not exposed — shares of classified traffic only.",
            "Unclassified 'other' excluded from denominator; shares sum to ~1 across classifications.",
            "Trailing 7d window (not necessarily Mon–Sun complete week); only window=7d supported.",
        ],
    }

    # ---------- 4) programmingShare ----------
    prog = api_get(
        "/datasets/rankings-daily",
        {
            "start_date": week_start,
            "end_date": week_end,
            "period": "week",
            "language_type": "programming",
        },
        key,
    )
    (RAW_DIR / "programming_week.json").write_text(json.dumps(prog))
    all_week = api_get(
        "/datasets/rankings-daily",
        {
            "start_date": week_start,
            "end_date": week_end,
            "period": "week",
        },
        key,
    )
    (RAW_DIR / "all_week.json").write_text(json.dumps(all_week))

    prog_totals = sum_provider_tokens(prog.get("data") or [])
    all_totals = sum_provider_tokens(all_week.get("data") or [])
    prog_sum = sum(prog_totals.values())
    all_sum = sum(all_totals.values()) or 1

    prog_providers = provider_share_list(prog_totals)
    all_providers = provider_share_list(all_totals)
    all_share_map = {p["provider"]: p["sharePct"] for p in all_providers}
    for row in prog_providers:
        row["allSiteSharePct"] = all_share_map.get(row["provider"])
        if row["allSiteSharePct"] is not None:
            row["shareDeltaPp"] = round(row["sharePct"] - row["allSiteSharePct"], 1)
        else:
            row["shareDeltaPp"] = None

    programming_share = {
        "weekStart": week_start,
        "weekEnd": week_end,
        "period": "week",
        "filter": "language_type=programming",
        "programmingTokens": prog_sum,
        "programmingTokens_T": round(prog_sum / 1e12, 3),
        "allSiteTokens": all_sum,
        "allSiteTokens_T": round(all_sum / 1e12, 3),
        "programmingOfAllSitePct": round_pct(100.0 * prog_sum / all_sum),
        "providersProgramming": prog_providers,
        "providersAllSite": all_providers,
        "topModelsProgramming": [
            {
                "model_permaslug": r.get("model_permaslug"),
                "tokens_T": round(tok_i(r.get("total_tokens")) / 1e12, 3),
            }
            for r in (prog.get("data") or [])[:10]
            if r.get("model_permaslug") != "other"
        ][:8],
        "meta": {"programming": prog.get("meta"), "allSite": all_week.get("meta")},
        "citation": f"Source: OpenRouter (openrouter.ai/rankings), as of {prog.get('meta', {}).get('as_of') or citation_as_of}.",
        "caveats": [
            "language_type uses sampled/upsampled weekly-grain estimates; not exact day totals.",
            "Cannot combine language_type with context_bucket/category/modality; period=day rejected.",
            "Provider mapping matches replicate author-prefix rules (DeepSeek/OpenAI/…/Other).",
            "allSite here is period=week unfiltered rankings-daily for same window (may differ slightly from headline kpis.tokens_T grain).",
        ],
    }

    # ---------- 5) sessionCost ----------
    sc = api_get("/datasets/session-cost", {"limit": 200}, key)
    (RAW_DIR / "session_cost.json").write_text(json.dumps(sc))
    cells = sc.get("data") or []
    by_app = defaultdict(list)
    by_turn = defaultdict(list)
    for c in cells:
        cost = c.get("median_session_cost_usd")
        if cost is None:
            continue
        by_app[c.get("app_name") or c.get("app_slug") or "?"].append(float(cost))
        by_turn[c.get("turn_range") or "?"].append(float(cost))

    def summarize_costs(vals: list[float]) -> dict:
        return {
            "nCells": len(vals),
            "medianOfMedians_usd": round(statistics.median(vals), 4) if vals else None,
            "p25_usd": round(sorted(vals)[len(vals) // 4], 4) if vals else None,
            "p75_usd": round(sorted(vals)[(3 * len(vals)) // 4], 4) if vals else None,
            "min_usd": round(min(vals), 4) if vals else None,
            "max_usd": round(max(vals), 4) if vals else None,
        }

    app_summaries = []
    for name, vals in by_app.items():
        s = summarize_costs(vals)
        s["app_name"] = name
        app_summaries.append(s)
    app_summaries.sort(key=lambda x: -(x["medianOfMedians_usd"] or 0))

    turn_summaries = []
    turn_order = ["1-turn", "2-9-turns", "10-49-turns", "50-plus-turns"]
    for tr in turn_order:
        if tr in by_turn:
            s = summarize_costs(by_turn[tr])
            s["turn_range"] = tr
            turn_summaries.append(s)
    for tr, vals in by_turn.items():
        if tr not in turn_order:
            s = summarize_costs(vals)
            s["turn_range"] = tr
            turn_summaries.append(s)

    # keep a capped sample of raw cells for UI drill-down
    sample_cells = []
    for c in cells[:80]:
        sample_cells.append({
            "app_slug": c.get("app_slug"),
            "app_name": c.get("app_name"),
            "model_permaslug": c.get("model_permaslug"),
            "turn_range": c.get("turn_range"),
            "median_session_cost_usd": c.get("median_session_cost_usd"),
        })

    session_cost = {
        "meta": sc.get("meta"),
        "coverage": {
            "nCellsReturned": len(cells),
            "limitRequested": 200,
            "nApps": len(by_app),
            "window_days": (sc.get("meta") or {}).get("window_days"),
            "window_end_date": (sc.get("meta") or {}).get("window_end_date"),
            "note": "Published harnesses only; sessions never pooled across apps; privacy-preserving medians; weekly refresh.",
        },
        "byTurnRange": turn_summaries,
        "byApp": app_summaries[:20],
        "sampleCells": sample_cells,
        "citation": (
            f"Source: OpenRouter Data API (openrouter.ai/docs/cookbook/administration/data-api), "
            f"as of {(sc.get('meta') or {}).get('as_of') or citation_as_of}."
        ),
        "caveats": [
            "Not all apps/models; only published harness cells with enough privacy mass.",
            "Medians of per-session USD; not means; not platform-wide ARPU.",
            "Window typically ~30d ending window_end_date; independent of Mon–Sun rankings week.",
            "limit=200 may truncate long tail; use offset for more if needed.",
        ],
    }

    # ---------- 6) catalogDerived ----------
    catalog = json.loads(CATALOG_PATH.read_text())
    cat_list = catalog.get("data") or catalog
    catalog_derived = build_catalog_derived(cat_list)
    catalog_derived["catalogPath"] = str(CATALOG_PATH)
    catalog_derived["asOfLocal"] = as_of

    # ---------- merge ----------
    dash["schemaVersion"] = "openrouter-weekly-v2.1"
    dash["asOf"] = as_of
    dash["updatedAt"] = as_of
    dash["asOfUtc"] = as_of_utc

    src = dash.get("source") or {}
    src["name"] = "OpenRouter"
    src["citation"] = f"Source: OpenRouter (openrouter.ai/rankings), as of {citation_as_of}."
    src["license"] = "CC BY 4.0 (Data API aggregated datasets); cite OpenRouter when republishing."
    src["endpoints"] = [
        "https://openrouter.ai/api/v1/datasets/rankings-daily",
        "https://openrouter.ai/api/v1/datasets/app-rankings",
        "https://openrouter.ai/api/v1/datasets/session-cost",
        "https://openrouter.ai/api/v1/classifications/task",
        "https://openrouter.ai/api/v1/models",
    ]
    src["replicatePath"] = "pipelines/openrouter"
    # keep prior fields
    if "endpoint" not in src:
        src["endpoint"] = "https://openrouter.ai/api/v1/datasets/rankings-daily"
    src["notes"] = (
        "Fitted revenue + additive Data API sections. No API keys in this artifact. "
        "See SCHEMA.md and pipelines/openrouter methodology notes"
    )
    dash["source"] = src

    meta = dash.get("meta") or {}
    meta["schemaVersion"] = "openrouter-weekly-v2.1"
    meta["timezone"] = "Asia/Shanghai"
    meta["weekBoundary"] = "Mon–Sun UTC"
    meta["completeWeekRule"] = "exactly 7 UTC days"
    meta["refresh"] = (
        "Follow OpenRouter rankings-daily UTC day: rebuild after each new UTC day; "
        "re-fetch appsWeekly/contextMix/programmingShare for latest complete week; "
        "taskMix7d + sessionCost + catalogDerived are snapshots (trailing/weekly/catalog)."
    )
    meta["uiHint"] = (
        "Prefer kpis + token/revenue for provider Token/Revenue; "
        "use appsWeekly/contextMix/taskMix7d/programmingShare/sessionCost/catalogDerived as additive panels."
    )
    meta["additiveSections"] = [
        "appsWeekly", "contextMix", "taskMix7d", "programmingShare", "sessionCost", "catalogDerived",
    ]
    dash["meta"] = meta

    dash["appsWeekly"] = apps_weekly
    dash["contextMix"] = context_mix
    dash["taskMix7d"] = task_mix
    dash["programmingShare"] = programming_share
    dash["sessionCost"] = session_cost
    dash["catalogDerived"] = catalog_derived

    DASH_JSON.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + "\n")

    # also dump a small summary for the parent brief
    summary = {
        "schemaVersion": dash["schemaVersion"],
        "asOf": as_of,
        "week": f"{week_start}→{week_end}",
        "keys": list(dash.keys()),
        "appsTop3": [f"#{a['rank']} {a['app_name']} {a['total_tokens_T']}T" for a in apps_weekly["popular"][:3]],
        "contextShares": {b["bucket"]: b["sharePct"] for b in context_mix["buckets"]},
        "taskMacros": {m["label"]: m["tokenSharePct"] for m in task_mix["macroCategories"]},
        "programmingOfAllPct": programming_share["programmingOfAllSitePct"],
        "progTopProviders": [
            f"{p['provider']} {p['sharePct']}% (Δ{p['shareDeltaPp']}pp)"
            for p in programming_share["providersProgramming"][:5]
        ],
        "sessionApps": [f"{a['app_name']} med~${a['medianOfMedians_usd']}" for a in session_cost["byApp"][:5]],
        "catalog": {
            "nModels": catalog_derived["nModels"],
            "freeSuffixSharePct": catalog_derived["freeSuffixSharePct"],
            "hfSharePct": catalog_derived["huggingFaceIdSharePct"],
            "cacheReadMedianRatio": catalog_derived["cachePricing"]["medianCacheReadToPromptRatio"],
        },
        "kpisIntact": dash["kpis"],
    }
    (ROOT / "enrich_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
