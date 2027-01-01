#!/usr/bin/env python3
"""Rebuild data/score_history.json from history + extra_history + live bottom.json."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("BOTTOM_WORK_ROOT") or _HERE)
HIST_START = "2026-01-01"


def smap(arr):
    return {x["d"]: x for x in arr}


def main() -> None:
    h = json.loads((ROOT / "data/history.json").read_text(encoding="utf-8"))
    e = json.loads((ROOT / "data/extra_history.json").read_text(encoding="utf-8"))
    # refresh_data writes the live snapshot to latest.json; bottom.json in the
    # work dir is the seeded published copy and would keep a stale triggered_count.
    latest_path = ROOT / "data/latest.json"
    bottom_path = latest_path if latest_path.exists() else (ROOT / "data/bottom.json")
    b = json.loads(bottom_path.read_text(encoding="utf-8"))

    im = smap(h["im_level"])
    st = smap(h["star50"])
    bas = smap(h["im_basis"])
    mar = smap(h["margin_balance"])
    lsr = smap(h["large_small_ratio"])
    kline = h["csi1000_kline"]
    jq = smap(e["jiuquan"])
    vix = smap(e["csi1000_vix"])
    tech = {n: smap(arr) for n, arr in (e.get("tech") or {}).items() if isinstance(arr, list)}

    vix_ff = {}
    last = None
    for d in sorted(set(list(vix) + [x["d"] for x in h["im_level"]])):
        if d in vix:
            last = vix[d]["v"]
        if last is not None:
            vix_ff[d] = last

    def ratio_triggered(d: str) -> bool:
        vals = [lsr[x]["v"] for x in sorted(lsr) if x <= d]
        if len(vals) < 20:
            return False
        window = vals[-250:] if len(vals) >= 250 else vals
        mx = max(window)
        recent = vals[-60:]
        cur = vals[-1]
        return (mx in recent) or abs(cur - mx) < 1e-12

    def three_yin(d: str) -> bool:
        days = [x for x in kline if x["d"] <= d][-80:]
        if not days:
            return False
        peak_i = max(range(len(days)), key=lambda i: days[i]["h"])
        wave = days[peak_i:]
        return sum(1 for x in wave if x.get("big_yin")) >= 3

    def tech_triggered(d: str) -> bool:
        names = list(tech.keys())
        pool = [n for n in names if any(k in n for k in ("CPO", "通信", "半导体", "芯片"))]

        def dd_ok(n: str) -> bool:
            series = [tech[n][x]["v"] for x in sorted(tech[n]) if x <= d]
            if len(series) < 30:
                return False
            window = series[-120:]
            hi = max(window)
            cur = window[-1]
            return hi > 0 and (hi - cur) / hi >= 0.25

        return sum(1 for n in pool if dd_ok(n)) >= 2

    dates = [x["d"] for x in h["im_level"] if x["d"] >= HIST_START]
    points = []
    for d in dates:
        flags = {
            "csi1000_vix": (vix_ff.get(d) or 0) >= 35,
            "margin_balance": bool(mar.get(d) and mar[d]["v"] <= 2.45),
            "im_basis": bool(bas.get(d) and bas[d]["v"] >= 160),
            "three_yin": three_yin(d),
            "large_small_ratio": ratio_triggered(d),
            "im_level": bool(im.get(d) and im[d]["v"] <= 6600),
            "star50": bool(st.get(d) and st[d]["v"] <= 1250),
            "jiuquan_sentiment": bool(jq.get(d) and jq[d]["v"] <= 3),
            "tech_six": tech_triggered(d),
        }
        points.append({"d": d, "v": sum(1 for x in flags.values() if x)})

    live_v = int(b.get("triggered_count") or 0)
    live_at = b.get("generated_at") or ""
    live_d = (b.get("as_of") or live_at[:10] or dates[-1])[:10]
    overridden = False
    for p in points:
        if p["d"] == live_d:
            p["v"] = live_v
            p["live"] = True
            overridden = True
            break
    if not overridden:
        points.append({"d": live_d, "v": live_v, "live": True})
    points = [p for p in points if p["d"] >= HIST_START]
    # 保留此前已发布的 live 实值（去掉 live 标记），避免新截面把昨日收盘 8/9 改回近似重建值
    prev_path = ROOT / "data/score_history.json"
    if prev_path.exists():
        try:
            prev = json.loads(prev_path.read_text(encoding="utf-8"))
            prev_map = {x["d"]: x for x in prev.get("points") or []}
            for p in points:
                oldp = prev_map.get(p["d"]) or {}
                if p["d"] < live_d and "v" in oldp:
                    p["v"] = int(oldp["v"])
                    p.pop("live", None)
        except Exception as e:
            print("[warn] preserve prior live scores:", e)

    out = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "source": "reconstructed_from_history+live",
        "from": HIST_START,
        "note": "自2026-01-01起全部交易日红线触发根数；历史日由 history/extra_history 近似重建（未含缩量放量/加息/PCR），末日或当日用 bottom.json 实值",
        "total": int(b.get("total") or 12),
        "points": points,
    }
    path = ROOT / "data/score_history.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 不把 score 写入 history.json（发布以 score_history.json 为准）
    print(f"wrote {path} n={len(points)} last={points[-1]}")


if __name__ == "__main__":
    main()
