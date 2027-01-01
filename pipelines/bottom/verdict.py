"""「整体判断」规则生成器：根据 latest.json 当前快照（+ 上次快照）生成中文结论，写入 payload['verdict']。
纯规则、确定性；不调用任何外部数据，不编造数值。
用法：
  由 refresh_data.py 自动调用；
  单独重算：.venv/bin/python verdict.py   （读取 data/latest.json + data/prev_latest.json，写回 latest.json 并重建 index.html）
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LATEST = ROOT / "data" / "latest.json"
PREV = ROOT / "data" / "prev_latest.json"

ST_CN = {"triggered": "红线", "watching": "观察", "unknown": "未知", "manual": "手动"}

# 数值型指标：方向 ge=值≥阈值为红，le=值≤阈值为红
NUMERIC = {
    "csi1000_vix": "ge",
    "im_basis": "ge",
    "jiuquan_sentiment": "le",
    "margin_balance": "le",
    "im_level": "le",
    "star50": "le",
}

GROUPS = [
    ("价格位置", ["im_level", "star50", "tech_six"]),
    ("恐慌程度", ["csi1000_vix", "im_basis", "jiuquan_sentiment", "pcr_3of4"]),
    ("杠杆资金", ["margin_balance"]),
    ("形态", ["three_yin", "vol_shrink_expand", "large_small_ratio"]),
    ("外部", ["hike_prob"]),
]


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _f(v, nd=None):
    if not _num(v):
        return str(v) if v not in (None, "") else "—"
    if nd is None:
        nd = 4 if abs(v) < 10 else (2 if abs(v) < 100 else 1)
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return s


def band_of(n: int) -> dict:
    if n >= 10:
        return {"key": "concentrated", "label": "信号高度集中", "color": "#ff3b4a",
                "rule": "10–12 项触发：信号高度集中", "next": None}
    if n == 9:
        return {"key": "strong", "label": "信号较强", "color": "#4c8dff",
                "rule": "9 项触发：信号较强", "next": 10}
    if n >= 6:
        return {"key": "rising", "label": "信号增多", "color": "#f5a623",
                "rule": "6–8 项触发：信号增多", "next": 9}
    return {"key": "wait", "label": "信号较少", "color": "#8b9bb4",
            "rule": "0–5 项触发：信号较少", "next": 6}


def dist(i: dict):
    """返回 (dist_pct, dist_abs, progress 0..1, 文本) ；非数值型返回 dist_pct=None。"""
    id_, v, t, st = i["id"], i.get("value"), i.get("threshold"), i.get("status")
    m = i.get("meta") or {}
    if id_ in NUMERIC and _num(v) and _num(t):
        d = NUMERIC[id_]
        gap = (t - v) if d == "ge" else (v - t)          # >0 表示还没到红线
        pct = gap / abs(t) * 100
        prog = (v / t) if d == "ge" else (t / v if v else 0)
        prog = max(0.0, min(1.0, prog))
        if st == "triggered" or gap <= 0:
            txt = f"已越过红线（{_f(v)} vs {_f(t)}）" if gap <= 0 else "已触发（粘性/曾触发）"
            return (0.0 if gap <= 0 else pct), gap, 1.0, txt
        word = "需再升" if d == "ge" else "需再降"
        return pct, gap, prog, f"距红线 {_f(abs(gap))}{i.get('unit') or ''}（{word} {pct:.2f}%）"
    if id_ == "hike_prob" and _num(v):
        rise = m.get("rise_pp")
        if st == "triggered":
            return 0.0, 0, 1.0, "已触发"
        if _num(rise):
            need_p = max(0.0, 50 - v)
            need_r = max(0.0, 10 - rise)
            if need_p == 0:
                pct = need_r / 10 * 100
                return pct, need_r, max(0, min(1, rise / 10)), f"概率 {_f(v)}% 已≥50%，30日升幅 +{_f(rise)}pp，距 +10pp 还差 {_f(need_r)}pp"
            return None, None, max(0, min(1, v / 50)), f"概率 {_f(v)}% 未达 50%"
        return None, None, 0.5, "定性观察中"
    if id_ == "pcr_3of4":
        pcr = m.get("pcr") or {}
        thr = m.get("extreme_threshold", 1.0)
        k = sum(1 for x in pcr.values() if _num(x) and x >= thr)
        return None, None, max(0, min(1, k / 3)), f"极端 {k}/4（需≥3），已测 {len(pcr)} 个品种"
    if st == "triggered":
        return None, None, 1.0, "已触发"
    if st in ("unknown", "manual"):
        return None, None, 0.0, "数据缺失/待手动录入"
    return None, None, 0.5, "定性观察中"


def _item(i):
    pct, gap, prog, txt = dist(i)
    v = i.get("value")
    vt = (_f(v) + (i.get("unit") or "")) if _num(v) else (v if v not in (None, "") else "—")
    t = i.get("threshold")
    tt = (("≥" if NUMERIC.get(i["id"]) == "ge" else "≤") + _f(t)) if _num(t) and i["id"] in NUMERIC else str(t)
    return {"id": i["id"], "name": i["name"], "status": i.get("status"), "status_cn": ST_CN.get(i.get("status"), i.get("status")),
            "value_text": vt, "threshold_text": tt, "dist_text": txt,
            "dist_pct": None if pct is None else round(pct, 2), "progress": round(prog, 3)}


def _group_read(name, by):
    g = lambda k: by.get(k) or {}
    tr = lambda k: g(k).get("status") == "triggered"
    if name == "价格位置":
        im, st, tk = g("im_level"), g("star50"), g("tech_six")
        parts = []
        if _num(im.get("value")):
            parts.append(f"IM {_f(im['value'])} " + ("已跌破 6600" if tr("im_level") else f"距 6600 仅差 {_f(im['value'] - 6600)} 点（{(im['value'] - 6600) / 6600 * 100:.2f}%）"))
        if _num(st.get("value")):
            parts.append(f"科创50 {_f(st['value'])} " + ("已跌破 1250" if tr("star50") else f"仍高于 1250 约 {(st['value'] - 1250) / 1250 * 100:.1f}%"))
        parts.append("科技板块回撤" + ("已到位" if tr("tech_six") else "未到位") + (f"（{tk.get('value')}）" if tk.get("value") else ""))
        k = sum(tr(x) for x in ("im_level", "star50", "tech_six"))
        head = "价格已全面到位" if k == 3 else ("价格接近但未全面到位" if k >= 1 or (_num(im.get("value")) and im["value"] - 6600 < 0.02 * 6600) else "价格位置尚未到位")
        return head + "：" + "；".join(parts)
    if name == "恐慌程度":
        vix, b, jq, pcr = g("csi1000_vix"), g("im_basis"), g("jiuquan_sentiment"), g("pcr_3of4")
        k = sum(tr(x) for x in ("csi1000_vix", "im_basis", "jiuquan_sentiment", "pcr_3of4"))
        hard = tr("csi1000_vix") or tr("im_basis")
        head = "恐慌已到极致" if k >= 3 else ("恐慌升温但未到极致" if k >= 1 and not hard else ("恐慌较明显" if hard else "恐慌未起"))
        segs = []
        if _num(b.get("value")): segs.append(f"贴水{'' if tr('im_basis') else '仅'} {_f(b['value'])} 点（红线 160）")
        if _num(vix.get("value")): segs.append(f"VIX{'(代理)' if (vix.get('meta') or {}).get('kind') == 'atm_iv_proxy' else ''} {_f(vix['value'])}（红线 35）")
        if _num(jq.get("value")): segs.append(f"韭圈情绪 {_f(jq['value'])}" + ("，已处极端恐惧" if tr("jiuquan_sentiment") else "（红线≤3）"))
        if pcr.get("value"): segs.append(f"PCR {pcr['value']}")
        return head + "：" + "；".join(segs)
    if name == "杠杆资金":
        m = g("margin_balance"); v = m.get("value"); md = m.get("meta") or {}
        if not _num(v):
            return "融资余额数据缺失"
        dd = md.get("date")
        a, bb = md.get("threshold_empty", 2.45), md.get("threshold_alt", 2.48)
        s = f"融资余额 {_f(v)} 万亿" + (f"（数据日 {dd}）" if dd else "")
        if v <= a:
            return "杠杆已明显出清：" + s + f"，已跌破 {a} 主门槛"
        if v <= bb:
            return "杠杆接近出清：" + s + f"，已低于 {bb} 备选门槛，距 {a} 主门槛仅 {_f(v - a)} 万亿（{(v - a) / a * 100:.2f}%）"
        return "杠杆仍偏高：" + s + f"，距 {bb} 还差 {_f(v - bb)}、距 {a} 还差 {_f(v - a)} 万亿"
    if name == "形态":
        k = sum(tr(x) for x in ("three_yin", "vol_shrink_expand", "large_small_ratio"))
        segs = [f"{g(x).get('name', x)}{'✓' if tr(x) else '✗'}" for x in ("three_yin", "vol_shrink_expand", "large_small_ratio")]
        head = "下跌形态已基本走完" if k == 3 else ("形态部分满足" if k else "形态未出现")
        return head + f"（{k}/3）：" + "、".join(segs)
    if name == "外部":
        h = g("hike_prob"); md = h.get("meta") or {}
        if not _num(h.get("value")):
            return "加息概率数据缺失"
        s = f"未来两次 FOMC 最高加息概率 {_f(h['value'])}%"
        if _num(md.get("rise_pp")):
            s += f"，30日变化 {md['rise_pp']:+.1f}pp（基线 {_f(md.get('baseline_30d'))}%）"
        return ("外部利空已兑现为红线：" if tr("hike_prob") else "外部压力存在但未达红线：") + s
    return ""


def _notes(by):
    self_def, proxy = [], []
    self_def.append("加息概率：『≥50% 且较30日前+10pp』为自定义量化口径（Polymarket）")
    self_def.append("6大科技点位：用 CPO/半导体指数与ETF 距120日高回撤≥25% 作启发式替代原始策略中的具体点位")
    ty = (by.get("three_yin") or {})
    self_def.append(f"大阴线：『{ty.get('threshold', '波段内≥3根大阴')}』的跌幅门槛为自定义；缩量（较前20日高点比例）/放量倍数亦为自定义判定")
    self_def.append("PCR：≥1.0 视为『极端』为启发式；大小盘比用 250日极值+90日粘性")
    vix = by.get("csi1000_vix") or {}
    if (vix.get("meta") or {}).get("kind") == "atm_iv_proxy":
        proxy.append(f"中证1000 VIX：官方QVIX不可达，使用 {vix['meta'].get('contract', 'MO')} 平值期权隐含波动率代理，非官方值")
    proxy.append("科技点位：ETF/行业指数代理，非完整6大点位")
    pcr = by.get("pcr_3of4") or {}
    miss = (pcr.get("meta") or {}).get("missing")
    if miss:
        proxy.append(f"PCR：缺 {'、'.join(miss)} 期权链，仅按已测品种计数")
    m = by.get("margin_balance") or {}
    if (m.get("meta") or {}).get("date"):
        proxy.append(f"融资余额为 T-1 披露数据（数据日 {m['meta']['date']}）")
    return self_def, proxy


def _advice(n):
    if n >= 10:
        label, rng = "信号高度集中", "10–12"
    elif n == 9:
        label, rng = "信号较强", "9"
    elif n >= 6:
        label, rng = "信号增多", "6–8"
    else:
        label, rng = "信号较少", "0–5"
    meaning = [f"当前 {n}/12 项触发，属于「{label}」档（{rng} 项）。"]
    caution = [
        "项数多为信号更集中，不代表一定或立刻见底；触发后仍可能继续下跌。",
        "以上为指标状态描述，仅供学习研究，不构成投资建议。",
    ]
    return meaning, caution


def _changes(cur_by, n, prev):
    if not prev or not prev.get("indicators"):
        return {"prev_at": None, "score_prev": None, "score_delta": None, "flipped": [], "moves": [],
                "text": "无上次快照，无法比较（下次刷新起开始记录）"}
    pby = {i["id"]: i for i in prev["indicators"]}
    pn = sum(1 for i in prev["indicators"] if i.get("status") == "triggered")
    flipped, moves = [], []
    for id_, c in cur_by.items():
        p = pby.get(id_)
        if not p:
            continue
        if p.get("status") != c.get("status"):
            flipped.append({"id": id_, "name": c["name"], "from": ST_CN.get(p.get("status"), p.get("status")),
                            "to": ST_CN.get(c.get("status"), c.get("status")),
                            "dir": "up" if c.get("status") == "triggered" else ("down" if p.get("status") == "triggered" else "flat")})
        pv, cv = p.get("value"), c.get("value")
        if _num(pv) and _num(cv) and pv != cv:
            moves.append({"id": id_, "name": c["name"], "prev": pv, "now": cv, "delta": round(cv - pv, 4)})
        elif not _num(pv) and pv != cv and cv not in (None, ""):
            moves.append({"id": id_, "name": c["name"], "prev": pv, "now": cv, "delta": None})
    d = n - pn
    parts = [f"红线 {pn} → {n}（{'+' if d > 0 else ''}{d}）" if d else f"红线数持平（{n}）"]
    if flipped:
        parts.append("状态翻转：" + "；".join(f"{x['name']} {x['from']}→{x['to']}" for x in flipped))
    else:
        parts.append("无指标状态翻转")
    return {"prev_at": prev.get("generated_at"), "score_prev": pn, "score_delta": d,
            "flipped": flipped, "moves": moves, "text": "；".join(parts)}


def build_verdict(payload: dict, prev: dict | None = None) -> dict:
    inds = payload["indicators"]
    by = {i["id"]: i for i in inds}
    n = sum(1 for i in inds if i.get("status") == "triggered")
    total = payload.get("total", len(inds))
    b = band_of(n)
    gap_next = (b["next"] - n) if b["next"] else 0
    sub = b["rule"] + ("" if not b["next"] else f"；距下一档（{b['next']} 项）还差 {gap_next} 项")
    headline = f"{b['label']}（{n}/{total}项触发）"

    groups = []
    for name, ids in GROUPS:
        items = [_item(by[x]) for x in ids if x in by]
        groups.append({"name": name, "triggered": sum(1 for x in items if x["status"] == "triggered"),
                       "total": len(items), "items": items, "read": _group_read(name, by)})

    # 最接近触发（仅数值型、未触发）
    cands = []
    for i in inds:
        if i.get("status") == "triggered":
            continue
        pct, gap, prog, txt = dist(i)
        if pct is not None and pct > 0:
            cands.append({"id": i["id"], "name": i["name"], "dist_pct": round(pct, 2), "dist_text": txt,
                          "value_text": _item(i)["value_text"], "threshold_text": _item(i)["threshold_text"],
                          "progress": round(prog, 3)})
    cands.sort(key=lambda x: x["dist_pct"])
    nearest = cands[:3]

    trig_names = [i["name"] for i in inds if i.get("status") == "triggered"]
    missing = [i["name"] for i in inds if i.get("status") in ("unknown", "manual")]
    summary = f"已触发：{'、'.join(trig_names) or '无'}。"
    if nearest:
        summary += "最接近触发：" + "、".join(f"{x['name']}（{x['dist_pct']:.2f}%）" for x in nearest) + "。"
    close = [x for x in nearest if x["dist_pct"] < 1]
    if close:
        pot = n + len(close)
        summary += f"若{'、'.join(x['name'] for x in close)}{'同时' if len(close) > 1 else ''}触发，触发项将升至 {pot}/{total}（{band_of(pot)['label']}）。"
    if missing:
        summary += f"数据缺失/待手动：{'、'.join(missing)}。"

    empty, hold = _advice(n)
    self_def, proxy = _notes(by)
    risks = [
        "触发项数增多只表示信号更集中，不代表立刻或一定见底；触发后仍可能继续下跌",
        "0 项触发不等于见底；未达更高档位前，不宜仅因『感觉便宜』下判断",
        "部分指标为自定义阈值或代理数据（见下方说明），可能与原始口径不同",
        "看板中手动覆盖（localStorage）不计入本段，本段仅基于 refresh_data.py 快照",
    ]
    if nearest and nearest[0]["dist_pct"] < 1:
        risks.insert(1, f"{nearest[0]['name']}距红线不足 1%，下一次刷新可能翻转，红线数随时变化")
    return {
        "generated_at": payload.get("generated_at"),
        "score": n, "total": total,
        "band": {**b, "headline": headline, "sub": sub, "gap_next": gap_next},
        "summary": summary,
        "groups": groups,
        "nearest": nearest,
        "changes": _changes(by, n, prev),
        "advice": {"empty": empty, "holding": hold},
        "risks": risks,
        "notes": {"self_defined": self_def, "proxy": proxy},
        "basis": "本段由 verdict.py 按固定规则从当前快照自动生成（0–5 信号较少、6–8 信号增多、9 信号较强、10–12 信号高度集中；项数多为信号集中，不代表一定见底），仅供学习研究，不构成投资建议。",
    }


def main():
    payload = json.loads(LATEST.read_text(encoding="utf-8"))
    prev = json.loads(PREV.read_text(encoding="utf-8")) if PREV.exists() else None
    payload["verdict"] = build_verdict(payload, prev)
    LATEST.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload["verdict"], ensure_ascii=False, indent=1))
    import build_dashboard
    build_dashboard.build()


if __name__ == "__main__":
    main()
