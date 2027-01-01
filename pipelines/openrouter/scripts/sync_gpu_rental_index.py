#!/usr/bin/env python3
"""Sync silicon_gpu_index → openrouter.json gpuRentalIndex with cumulative history.

Data owner: 研究方法学委. Do NOT modify series_30d.json.

On each run:
  1. Merge new points into append-only store gpu_rental_history.jsonl
     (dedupe by seriesKey+date; never delete older dates).
  2. Write gpuRentalIndex.history with the FULL cumulative dates/series.
  3. rows come from the latest export day.
"""
from __future__ import annotations

import gzip
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SILICON = Path(__file__).resolve().parents[2] / 'gpu'
SRC = SILICON / 'gpu_rental_index_latest.json'
SERIES_30D = SILICON / 'series_30d.json'
WAYBACK = SILICON / 'wayback'
HISTORY_JSONL = SILICON / 'gpu_rental_history.jsonl'
HISTORY_ALL = SILICON / 'history_all.json'
DASH = Path(__file__).resolve().parents[3] / 'openrouter' / 'data' / 'openrouter.json'

SH_TZ = ZoneInfo('Asia/Shanghai')


def _load_jsonl(path: Path) -> dict[tuple[str, str], float]:
    """seriesKey+date → price. Last write wins for duplicates."""
    out: dict[tuple[str, str], float] = {}
    if not path.exists():
        return out
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = row.get('seriesKey')
            date = row.get('date')
            price = row.get('price')
            if key is None or date is None or price is None:
                continue
            out[(str(key), str(date))] = float(price)
    return out


def _append_new(
    path: Path,
    existing: dict[tuple[str, str], float],
    incoming: dict[tuple[str, str], float],
    source: str,
) -> int:
    """Append only keys not already present. Does not overwrite or delete."""
    new_items = [(k, v) for k, v in sorted(incoming.items()) if k not in existing]
    if not new_items:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as f:
        for (series_key, date), price in new_items:
            f.write(json.dumps({
                'seriesKey': series_key,
                'date': date,
                'price': price,
                'source': source,
            }, ensure_ascii=False) + '\n')
            existing[(series_key, date)] = price
    return len(new_items)


def points_from_series_30d() -> dict[tuple[str, str], float]:
    if not SERIES_30D.exists():
        return {}
    raw = json.loads(SERIES_30D.read_text())
    out: dict[tuple[str, str], float] = {}
    for name, pts in (raw.get('series') or {}).items():
        for p in pts or []:
            if p.get('date') is None or p.get('price') is None:
                continue
            out[(str(name), str(p['date']))] = float(p['price'])
    return out


def points_from_latest(src: dict) -> dict[tuple[str, str], float]:
    out: dict[tuple[str, str], float] = {}
    hist = src.get('history30d') or {}
    dates = hist.get('dates') or []
    series = hist.get('series') or {}
    for name, arr in series.items():
        for i, val in enumerate(arr or []):
            if i >= len(dates) or val is None:
                continue
            out[(str(name), str(dates[i]))] = float(val)
    # also ingest latest rows as single-day points
    for r in src.get('latest') or []:
        name = r.get('name')
        date = r.get('asOf') or src.get('asOf')
        price = r.get('priceUsdPerGpuHr')
        if name and date and price is not None:
            out[(str(name), str(date))] = float(price)
    return out


def _decompress(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] == b'\x1f\x8b':
        return gzip.decompress(raw).decode('utf-8', errors='ignore')
    return raw.decode('utf-8', errors='ignore')


def points_from_wayback() -> dict[tuple[str, str], float]:
    """Extract H100 neo/hs points from wayback HTML snapshots if present."""
    out: dict[tuple[str, str], float] = {}
    if not WAYBACK.exists():
        return out
    pat = re.compile(
        r'\\"points\\":\[((?:\{\\"date\\":\\"\d{4}-\d{2}-\d{2}\\",\\"price\\":[0-9.]+\},?)+)\]'
    )
    for path in sorted(WAYBACK.glob('*.html')):
        try:
            text = _decompress(path)
        except OSError:
            continue
        for m in pat.finditer(text):
            try:
                pts = json.loads('[' + m.group(1).replace('\\"', '"') + ']')
            except json.JSONDecodeError:
                continue
            ctx = text[max(0, m.start() - 500):m.start()].lower()
            # wayback folder currently holds H100 product pages
            series_key = 'H100 hs' if 'hyperscaler' in ctx else 'H100 neo'
            for p in pts:
                out[(series_key, str(p['date']))] = float(p['price'])
    return out


def build_history(store: dict[tuple[str, str], float]) -> dict:
    """Align all series onto the union of dates; missing → null."""
    dates = sorted({d for (_, d) in store})
    series_keys = sorted({k for (k, _) in store})
    # Prefer a stable display order matching latest rows when possible
    preferred = [
        'H100 neo', 'H100 hs', 'A100 neo', 'A100 hs',
        'B200 neo', 'B300 neo', 'H200 neo', 'MI300X neo',
    ]
    ordered = [k for k in preferred if k in set(series_keys)]
    ordered += [k for k in series_keys if k not in ordered]
    series: dict[str, list[float | None]] = {}
    for key in ordered:
        series[key] = [store.get((key, d)) for d in dates]
    return {'dates': dates, 'series': series}


def write_history_all(history: dict, meta: dict) -> None:
    payload = {
        'schemaVersion': 1,
        'updatedAt': meta['updatedAt'],
        'asOf': meta.get('asOf'),
        'unit': meta.get('unit', '$/GPU-hr'),
        'note': 'Cumulative append-only mirror; source window remains ~30d. Never truncate on refresh.',
        'pathJsonl': str(HISTORY_JSONL),
        'nDates': len(history.get('dates') or []),
        'nSeries': len(history.get('series') or {}),
        'dateRange': [
            (history.get('dates') or [None])[0],
            (history.get('dates') or [None])[-1] if history.get('dates') else None,
        ],
        'history': history,
    }
    HISTORY_ALL.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')


def main() -> None:
    src = json.loads(SRC.read_text())
    dash = json.loads(DASH.read_text())
    now = datetime.now(SH_TZ).strftime('%Y-%m-%d %H:%M Asia/Shanghai')

    store = _load_jsonl(HISTORY_JSONL)
    added = 0
    # Seed / merge order: wayback (older), series_30d, then latest export
    added += _append_new(HISTORY_JSONL, store, points_from_wayback(), 'wayback')
    added += _append_new(HISTORY_JSONL, store, points_from_series_30d(), 'series_30d')
    added += _append_new(HISTORY_JSONL, store, points_from_latest(src), 'gpu_rental_index_latest')

    history = build_history(store)
    write_history_all(history, {'updatedAt': now, 'asOf': src.get('asOf'), 'unit': src.get('unit')})

    rows = []
    for r in src.get('latest') or []:
        rows.append({
            'name': r.get('name'),
            'segment': r.get('segment'),
            'gpu': r.get('gpu'),
            'price': r.get('priceUsdPerGpuHr'),
            'chg7dPct': r.get('chg7dPct'),
            'asOf': r.get('asOf') or src.get('asOf'),
        })

    n_dates = len(history['dates'])
    dash['gpuRentalIndex'] = {
        'asOf': src.get('asOf'),
        'updatedAt': now,
        'unit': src.get('unit', '$/GPU-hr'),
        'source': 'Silicon Data',
        'sourceNote': src.get('sourceNote') or src.get('source'),
        'pathCanonical': str(SRC),
        'historyStore': str(HISTORY_JSONL),
        'historyAll': str(HISTORY_ALL),
        # source publish window remains ~30d; displayed history is cumulative
        'windowDays': (src.get('refresh') or {}).get('windowDays', 30),
        'historyDays': n_dates,
        'historyCumulative': True,
        'refresh': src.get('refresh'),
        'rows': rows,
        'history': history,
    }
    dash['schemaVersion'] = 'openrouter-weekly-v2.1'
    dash['updatedAt'] = now
    DASH.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + '\n')

    dr = history['dates']
    print(json.dumps({
        'syncedRows': len(rows),
        'asOf': src.get('asOf'),
        'appendedPoints': added,
        'historyDateRange': [dr[0] if dr else None, dr[-1] if dr else None],
        'historyDays': n_dates,
        'seriesCount': len(history['series']),
        'seriesKeys': list(history['series'].keys()),
        'historyJsonl': str(HISTORY_JSONL),
        'historyAll': str(HISTORY_ALL),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
