#!/usr/bin/env python3
"""Refresh Silicon Data GPU rental index (~30d window) + latest export + append-only full history."""
from __future__ import annotations

import json
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
API = "https://api.silicondata.com/backend/api/gpu-index/limited/index"
import os
TOKEN = os.environ.get("SILICONDATA_TOKEN", "").strip()
if not TOKEN:
    print("SKIP gpu: SILICONDATA_TOKEN is not set; leaving openrouter/data/openrouter.json unchanged")
    raise SystemExit(0)
SERIES = [
    ("H100 neo", "H100", "neo"),
    ("H100 hs", "H100", "hs"),
    ("A100 neo", "A100", "neo"),
    ("A100 hs", "A100", "hs"),
    ("B200 neo", "B200", "neo"),
    ("B300 neo", "B300", "neo"),
    ("H200 neo", "H200", "neo"),
    ("MI300X neo", "MI300X", "neo"),
]
TZ = ZoneInfo("Asia/Shanghai")
JSONL = ROOT / "gpu_rental_history.jsonl"
HIST_ALL = ROOT / "history_all.json"


def fetch(gpu: str, index_version: str) -> dict:
    body = json.dumps({"gpu": gpu, "index_version": index_version}).encode()
    req = urllib.request.Request(
        API,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Request-Source": "web",
            "Authorization": f"Bearer {TOKEN}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode())
    if payload.get("meta", {}).get("code") != 0:
        raise RuntimeError(f"{gpu}/{index_version}: {payload.get('meta')}")
    return payload["data"]


def build_exports(series: dict[str, list[dict]], asof: str) -> None:
    rows = []
    for name, _, _ in SERIES:
        pts = {p["date"]: p["price"] for p in series[name]}
        dates = sorted(pts)
        last = dates[-1]
        target = (date.fromisoformat(last) - timedelta(days=7)).isoformat()
        prev = None
        for d in reversed(dates[:-1]):
            if d <= target:
                prev = pts[d]
                break
        if prev is None and len(dates) > 1:
            prev = pts[dates[max(0, len(dates) - 8)]]
        price = pts[last]
        chg7 = None if prev in (None, 0) else round((price - prev) / prev * 100, 2)
        rows.append(
            {
                "name": name,
                "segment": "hs" if name.endswith(" hs") else "neo",
                "gpu": name.split()[0],
                "priceUsdPerGpuHr": price,
                "chg7dPct": chg7,
                "asOf": last,
            }
        )

    dates = sorted({p["date"] for s in series.values() for p in s})
    history30d = {
        "dates": dates,
        "series": {
            name: [
                next((p["price"] for p in series[name] if p["date"] == d), None)
                for d in dates
            ]
            for name, _, _ in SERIES
        },
    }
    latest = {
        "schemaVersion": 1,
        "asOf": asof,
        "updatedAt": datetime.now(TZ).isoformat(timespec="seconds"),
        "unit": "$/GPU-hr",
        "source": "Silicon Data public product pages / limited API (~30d rolling window)",
        "sourceNote": "Rolling window ~30d. Cumulative history: history_all.json / gpu_rental_history.jsonl",
        "pathCanonical": str(ROOT / "series_30d.json"),
        "pathHistoryAll": str(HIST_ALL),
        "pathHistoryJsonl": str(JSONL),
        "refresh": {
            "cadence": "weekdays after 20:00 Asia/Shanghai",
            "method": "POST api.silicondata.com/backend/api/gpu-index/limited/index",
            "owner": "研究方法学委",
            "windowDays": 30,
        },
        "latest": rows,
        "history30d": history30d,
    }
    (ROOT / "gpu_rental_index_latest.json").write_text(
        json.dumps(latest, ensure_ascii=False, indent=2) + "\n"
    )
    slim = {
        "asOf": asof,
        "unit": "$/GPU-hr",
        "source": latest["source"],
        "columns": ["序列", "$/GPU-hr", "7D", "口径"],
        "rows": [
            [
                r["name"],
                f"{r['priceUsdPerGpuHr']:.2f}",
                (f"{r['chg7dPct']:+.1f}%" if r["chg7dPct"] is not None else "—"),
                "Hyperscaler" if r["segment"] == "hs" else "Neo-cloud",
            ]
            for r in rows
        ],
    }
    (ROOT / "gpu_rental_index_table.json").write_text(
        json.dumps(slim, ensure_ascii=False, indent=2) + "\n"
    )


def merge_append_history(series: dict[str, list[dict]], asof: str, source: str = "series_30d") -> dict:
    """Append-only merge into history_all.json + gpu_rental_history.jsonl; never truncate."""
    existing: dict[tuple[str, str], dict] = {}
    if JSONL.exists():
        for line in JSONL.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            existing[(row["seriesKey"], row["date"])] = row

    added = 0
    for name, pts in series.items():
        for pt in pts:
            key = (name, pt["date"])
            if key in existing:
                if existing[key].get("source") == "wayback" and source != "wayback":
                    existing[key] = {
                        "seriesKey": name,
                        "date": pt["date"],
                        "price": pt["price"],
                        "source": source,
                    }
                continue
            existing[key] = {
                "seriesKey": name,
                "date": pt["date"],
                "price": pt["price"],
                "source": source,
            }
            added += 1

    rows = sorted(existing.values(), key=lambda r: (r["seriesKey"], r["date"]))
    JSONL.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))

    dates = sorted({r["date"] for r in rows})
    series_names = [n for n, _, _ in SERIES]
    # keep any extra series keys already present
    for n in sorted({r["seriesKey"] for r in rows}):
        if n not in series_names:
            series_names.append(n)
    price_map = {(r["seriesKey"], r["date"]): r["price"] for r in rows}
    history = {
        "dates": dates,
        "series": {name: [price_map.get((name, d)) for d in dates] for name in series_names},
    }
    payload = {
        "schemaVersion": 1,
        "updatedAt": datetime.now(TZ).strftime("%Y-%m-%d %H:%M Asia/Shanghai"),
        "asOf": asof,
        "unit": "$/GPU-hr",
        "note": "Cumulative append-only mirror; source window remains ~30d. Never truncate on refresh.",
        "pathJsonl": str(JSONL),
        "nDates": len(dates),
        "nSeries": len(series_names),
        "dateRange": [dates[0], dates[-1]] if dates else [],
        "history": history,
    }
    HIST_ALL.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return {"added": added, "nDates": len(dates), "dateRange": payload["dateRange"]}


def main() -> dict:
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "raw").mkdir(exist_ok=True)
    series: dict[str, list[dict]] = {}
    ending_dates: list[str] = []
    for name, gpu, ver in SERIES:
        data = fetch(gpu, ver)
        (ROOT / "raw" / f"{gpu.lower()}_{ver}_api.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
        indexes = data.get("indexes") or {}
        pts = [{"date": d, "price": round(float(v), 4)} for d, v in sorted(indexes.items())]
        series[name] = pts
        if data.get("ending_date"):
            ending_dates.append(data["ending_date"])
        elif pts:
            ending_dates.append(pts[-1]["date"])

    asof = max(ending_dates) if ending_dates else datetime.now(TZ).date().isoformat()
    out = {
        "asof": asof,
        "unit": "$/GPU-hr",
        "source": "silicondata.com product pages public 30d window",
        "series": series,
    }
    (ROOT / "series_30d.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    build_exports(series, asof)
    hist = merge_append_history(series, asof, source="series_30d")
    return {
        "asOf": asof,
        "series": list(series),
        "nDates30d": max((len(v) for v in series.values()), default=0),
        "history": hist,
    }


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False))
