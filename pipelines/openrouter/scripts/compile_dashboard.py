#!/usr/bin/env python3
"""Compile weekly_embed.json (aggregate.py output) into data-dashboard openrouter.json
core fields: source.window, providers, kpis, incompleteWeek, token, revenue,
revenueIncompletePoint, providersLatest. Additive sections are left untouched
(enrich_dashboard.py / sync_gpu_rental_index.py own those). No API keys written."""
import json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = Path(__file__).resolve().parents[3] / "openrouter" / "data" / "openrouter.json"


def build(e, dash):
    P = e["providers"]
    weeks = e["weeks"]
    comp = [w for w in weeks if w["complete"]]
    inc = [w for w in weeks if not w["complete"] and w["week_start"] > comp[-1]["week_start"]]

    def shares(d, tot):
        return (round(100 * d["开源"] / tot, 2), round(100 * d["闭源"] / tot, 2), round(100 * d["其他长尾"] / tot, 2))

    tok = {"unit": "tokens_trillions", "labels": [], "starts": [], "series": {p: [] for p in P},
           "totals": [], "wowPct": [], "openSharePct": [], "closedSharePct": [], "otherSharePct": []}
    rev = {"unit": "USD_millions", "labels": [], "starts": [], "series": {p: [] for p in P},
           "totals": [], "wow": [], "openSharePct": [], "closedSharePct": [], "otherSharePct": []}
    for w in comp:
        for s in (tok, rev):
            s["labels"].append(w["week_start"][5:])
            s["starts"].append(w["week_start"])
        for p in P:
            tok["series"][p].append(round(w["tokens_by_provider"][p] / 1e12, 3))
            rev["series"][p].append(round(w["revenue_by_provider"][p] / 1e6, 3))
        tok["totals"].append(round(w["total_tokens"] / 1e12, 2))
        rev["totals"].append(round(w["total_revenue"] / 1e6, 2))
        tw, rw = w.get("tokens_wow_pct"), w.get("revenue_wow_pct")
        tok["wowPct"].append(None if tw is None else round(tw, 2))
        rev["wow"].append(None if rw is None else round(rw, 2))
        o, c, x = shares(w["open_tokens"], w["total_tokens"])
        tok["openSharePct"].append(o); tok["closedSharePct"].append(c); tok["otherSharePct"].append(x)
        o, c, x = shares(w["open_revenue"], w["total_revenue"])
        rev["openSharePct"].append(o); rev["closedSharePct"].append(c); rev["otherSharePct"].append(x)

    n = len(comp)
    lab = [w["week_start"][5:] if (i % 6 == 0 or i == n - 1 or (i >= n - 8 and i % 3 == 0)) else "" for i, w in enumerate(comp)]
    tok["labels"] = lab; rev["labels"] = list(lab)
    L = comp[-1]
    kpis = {
        "weekStart": L["week_start"], "weekEnd": L["week_end"],
        "tokens_T": round(L["total_tokens"] / 1e12, 2), "tokensWowPct": round(L["tokens_wow_pct"], 2),
        "revenue_M": round(L["total_revenue"] / 1e6, 2), "revenueWowPct": round(L["revenue_wow_pct"], 2),
        "openTokenSharePct": round(100 * L["open_tokens"]["开源"] / L["total_tokens"], 2),
        "closedTokenSharePct": round(100 * L["open_tokens"]["闭源"] / L["total_tokens"], 2),
        "openRevenueSharePct": round(100 * L["open_revenue"]["开源"] / L["total_revenue"], 2),
        "closedRevenueSharePct": round(100 * L["open_revenue"]["闭源"] / L["total_revenue"], 2),
    }
    pl = []
    for p in P:
        pl.append({"provider": p, "tokens_T": round(L["tokens_by_provider"][p] / 1e12, 3),
                   "tokenSharePct": round(100 * L["tokens_by_provider"][p] / L["total_tokens"], 2),
                   "revenue_M": round(L["revenue_by_provider"][p] / 1e6, 3),
                   "revSharePct": round(100 * L["revenue_by_provider"][p] / L["total_revenue"], 2)})
    pl.sort(key=lambda r: -r["tokens_T"])

    iw = rip = None
    if inc:
        I = inc[-1]
        iw = {"weekStart": I["week_start"], "nDays": I["n_days"],
              "tokens_T": round(I["total_tokens"] / 1e12, 2), "revenue_M": round(I["total_revenue"] / 1e6, 2),
              "note": "Trailing UTC week with fewer than 7 days; excluded from headline KPIs and complete series charts."}
        o, c, x = shares(I["open_tokens"], I["total_tokens"])  # legacy: token shares on this point
        rip = {"week_start": I["week_start"], "label": I["week_start"][5:] + "*", "n_days": I["n_days"],
               "totals_M": round(I["total_revenue"] / 1e6, 2),
               "series": {p: round(I["revenue_by_provider"][p] / 1e6, 3) for p in P},
               "openSharePct": o, "closedSharePct": c, "otherSharePct": x}

    out = dict(dash)
    out["providers"] = P
    out["kpis"] = kpis
    out["incompleteWeek"] = iw
    out["token"] = tok
    out["revenue"] = rev
    out["revenueIncompletePoint"] = rip
    out["providersLatest"] = pl
    src = dict(out.get("source") or {})
    src["window"] = {"dataStart": e["data_start"], "dataEnd": e["data_end"]}
    src["revenueFormula"] = e["revenue_formula"]
    out["source"] = src
    return out


if __name__ == "__main__":
    e = json.load(open(ROOT / "weekly_embed.json"))
    dash = json.load(open(DASH))
    out = build(e, dash)
    if "--check" in sys.argv:
        bad = [k for k in ["providers", "kpis", "incompleteWeek", "token", "revenue", "revenueIncompletePoint", "providersLatest", "source"] if out[k] != dash[k]]
        print("diff keys:", bad)
        for k in bad:
            a, b = out[k], dash[k]
            if isinstance(a, dict):
                print(k, {kk: (a.get(kk), b.get(kk)) for kk in set(a) | set(b) if a.get(kk) != b.get(kk)} if k != "token" and k != "revenue" else [kk for kk in a if a[kk] != b.get(kk)])
            else:
                print(k, a[:3], b[:3])
    else:
        DASH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        print("wrote", DASH, out["kpis"], out["incompleteWeek"])
