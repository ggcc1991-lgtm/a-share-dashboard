#!/usr/bin/env python3
"""
大A抄底红线监控 — 数据刷新脚本
数据源：akshare + 新浪为主（不依赖 tushare）；可选 tushare 仅作软回退。
盘中/收盘自动用新浪实时纠偏日线滞后（禁昨收现货配今日期货贴水）。
csi1000_vix / hike_prob / jiuquan 走 auto_extra（QVIX/ATM IV / Polymarket / 韭圈）。
用法: .venv/bin/python refresh_data.py
"""
from __future__ import annotations

import json
import math
import re
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import socket
socket.setdefaulttimeout(20)

ROOT = Path(__file__).resolve().parent
DATA_PATH = ROOT / "data" / "latest.json"
TZ = ZoneInfo("Asia/Shanghai")
HEADERS_SINA = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (compatible; AShareBottomDash/1.0)",
}

try:
    import akshare as ak
except ImportError:
    print("请先: python3 -m venv .venv && .venv/bin/pip install akshare pandas requests")
    sys.exit(1)

import ak_compat


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as e:
        print(f"[warn] {label or fn}: {type(e).__name__}: {e}")
        return default



def _ts_idx(symbol: str, limit: int = 400):
    """可选软回退：tushare 挂了就返回 None，不阻断主路径。"""
    code = symbol[2:] if symbol[:2] in ("sh", "sz") else symbol
    market = "SH" if symbol.startswith("sh") else "SZ"
    ts_code = f"{code}.{market}"
    try:
        import ts_source

        df = ts_source.index_daily(ts_code, limit=limit)
        if df is not None and len(df):
            return df
    except Exception as e:
        print(f"[warn] ts_idx(soft) {ts_code}: {type(e).__name__}: {e}")
    return None


def _idx_daily(symbol: str, limit: int = 400, label: str = ""):
    """akshare 日线为主 → 新浪实时纠偏；tushare 仅软回退。返回 (df, source)。"""
    import live_overlay as lo

    df = safe(lambda: ak_compat.index_daily(ak, symbol), label=label or symbol)
    src = f"akshare.index_daily({symbol})" if df is not None and len(df) else None
    if df is None or not len(df):
        df = _ts_idx(symbol, limit=limit)
        if df is not None and len(df):
            src = f"tushare.index_daily:{symbol}"
    if df is None or not len(df):
        return None, "none"
    if limit and len(df) > limit:
        df = df.tail(limit).reset_index(drop=True)
    df2, corrected, note = lo.overlay_index_daily(df, symbol)
    if corrected:
        src = (src or "index") + "+sina_live_overlay"
        print(f"[纠偏] {symbol}: {note}")
    return df2, src or "index"


def _ts_margin():
    try:
        import ts_source

        return ts_source.margin_rzye_wan_yi()
    except Exception as e:
        print(f"[warn] ts_margin(soft): {type(e).__name__}: {e}")
        return None


def _ts_fut_im():
    try:
        import ts_source

        return ts_source.fut_daily_last("IM.CFX")
    except Exception as e:
        print(f"[warn] ts_fut_im(soft): {type(e).__name__}: {e}")
        return None


def _ts_fund_last(ts_code: str):
    try:
        import ts_source

        df = ts_source.fund_daily(ts_code, limit=5)
        if df is not None and len(df):
            return float(df.iloc[-1]["close"])
    except Exception as e:
        print(f"[warn] ts_fund(soft) {ts_code}: {type(e).__name__}: {e}")
    return None


def sina_hq(symbols: list[str]) -> dict[str, list[str]]:
    import live_overlay as lo
    return lo.sina_hq(symbols)


def indicator(
    id_,
    name,
    value,
    threshold,
    status,
    note="",
    source="",
    unit="",
    meta=None,
):
    return {
        "id": id_,
        "name": name,
        "value": value,
        "threshold": threshold,
        "status": status,  # triggered | watching | unknown | manual
        "note": note,
        "source": source,
        "unit": unit,
        "meta": meta or {},
        "updated_at": now_iso(),
    }


# ---------- 1. 中证1000 VIX / QVIX ----------
def fetch_csi1000_vix():
    import signal
    def _qvix():
        signal.signal(signal.SIGALRM, lambda s, f: (_ for _ in ()).throw(TimeoutError("qvix timeout")))
        signal.alarm(8)
        try:
            return ak.index_option_1000index_qvix()
        finally:
            signal.alarm(0)
    df = safe(_qvix, label="qvix")
    if df is not None and len(df):
        # typical cols: date, close / 收盘价
        col = None
        for c in ("close", "收盘价", "qvix", "QVIX", "中证1000QVIX"):
            if c in df.columns:
                col = c
                break
        if col is None:
            num = [c for c in df.columns if c not in ("date", "日期", "time")]
            col = num[-1] if num else None
        if col is not None:
            val = float(pd.to_numeric(df.iloc[-1][col], errors="coerce"))
            status = "triggered" if val >= 35 else "watching"
            return indicator(
                "csi1000_vix",
                "中证1000 VIX",
                round(val, 2),
                35,
                status,
                note="红线 ≥35；来自中证1000期权QVIX",
                source="akshare.index_option_1000index_qvix",
                unit="",
            )
    # fallback: 20日年化实现波动率（仅参考，非正式VIX）
    df = safe(lambda: ak_compat.index_daily(ak, "sh000852"), label="rvol")
    if df is not None and len(df) > 25:
        rets = df["close"].pct_change().dropna().tail(20)
        rvol = float(rets.std() * math.sqrt(242) * 100)
        return indicator(
            "csi1000_vix",
            "中证1000 VIX",
            None,
            35,
            "manual",
            note=f"QVIX接口暂不可用。参考：20日实现波动率≈{rvol:.1f}%（非VIX，请手动录入QVIX）",
            source="fallback_realized_vol_note",
            unit="",
            meta={"realized_vol_20d": round(rvol, 2)},
        )
    return indicator(
        "csi1000_vix",
        "中证1000 VIX",
        None,
        35,
        "manual",
        note="暂无自动源，请手动录入中证1000 QVIX；红线≥35",
        source="none",
    )


# ---------- 2. 融资余额 ----------
# 主源：上交所 + 深交所官方接口。金十 CDN 长期停在 2026-11-05，不得再把「有返回」当成新鲜数据。
# 东财 RPTA_RZRQ_LSHJ 仅作回退/交叉校验（口径可能含北交所，与沪+深约差 70 亿，禁止混用当同一口径）。
SSE_MARGIN_URL = "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do"
SZSE_MARGIN_URL = "https://www.szse.cn/api/report/ShowReport/data"
EM_MARGIN_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
# 2026-11-05 及更早的 history 已与官方逐日核对；此日之后必须用官方补点，不能沿用金十停更截面。
MARGIN_OFFICIAL_GAP_FROM = "2026-11-06"


def _margin_http(url, params=None, headers=None, timeout=25):
    h = {
        "User-Agent": "Mozilla/5.0 (compatible; AShareBottomDash/1.0)",
    }
    if headers:
        h.update(headers)
    r = requests.get(url, params=params, headers=h, timeout=timeout)
    r.raise_for_status()
    return r


def fetch_sse_margin_map(start: str, end: str) -> dict[str, float]:
    """上交所官方融资余额：日期 YYYY-MM-DD -> 元。"""
    import refresh_guards as guards

    params = {
        "isPagination": "true",
        "beginDate": guards._iso(start).replace("-", ""),
        "endDate": guards._iso(end).replace("-", ""),
        "tabType": "",
        "stockCode": "",
        "pageHelp.pageSize": "5000",
        "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": "5",
    }
    r = _margin_http(SSE_MARGIN_URL, params=params, headers={"Referer": "https://www.sse.com.cn/"}, timeout=25)
    j = r.json()
    res = j.get("result") or (j.get("pageHelp") or {}).get("data") or []
    out: dict[str, float] = {}
    for row in res:
        d = guards._iso(row.get("opDate") or "")
        try:
            ye = float(row.get("rzye") or 0)
        except (TypeError, ValueError):
            continue
        if d and ye > 0:
            out[d] = ye
    return out


def fetch_szse_margin_one(date_s: str) -> float | None:
    """深交所官方单日融资余额（元）。接口以亿元两位小数返回。"""
    import refresh_guards as guards

    d = guards._iso(date_s)
    params = {
        "SHOWTYPE": "JSON",
        "CATALOGID": "1837_xxpl",
        "tab1PAGENO": "1",
        "txtDate": d,
        "random": "0.1",
    }
    r = _margin_http(
        SZSE_MARGIN_URL,
        params=params,
        headers={"Referer": "https://www.szse.cn/disclosure/margin/margin/index.html"},
        timeout=20,
    )
    j = r.json()
    data = (j[0].get("data") or []) if isinstance(j, list) else []
    if not data:
        return None
    raw = str(data[0].get("jrrzye") or "").replace(",", "").strip()
    if not raw:
        return None
    yi = float(raw)
    if yi <= 0:
        return None
    return yi * 1e8


def fetch_szse_margin_map(dates: list[str]) -> dict[str, float]:
    import refresh_guards as guards

    uniq = [guards._iso(d) for d in dates if guards._iso(d)]
    uniq = list(dict.fromkeys(uniq))
    out: dict[str, float] = {}
    if not uniq:
        return out

    def one(d):
        try:
            return d, fetch_szse_margin_one(d)
        except Exception as e:
            print(f"[warn] margin_szse {d}: {type(e).__name__}: {e}")
            return d, None

    with ThreadPoolExecutor(max_workers=6) as ex:
        for d, v in ex.map(one, uniq):
            if v is not None:
                out[d] = v
    return out


def fetch_em_margin_rows(n: int = 15) -> list[dict]:
    """东财两融余额合计（可能含北交所）。返回 [{d, v万亿, yuan}]，仅回退/交叉校验。"""
    import refresh_guards as guards

    params = {
        "reportName": "RPTA_RZRQ_LSHJ",
        "columns": "ALL",
        "source": "WEB",
        "client": "WEB",
        "pageNumber": 1,
        "pageSize": n,
        "sortTypes": -1,
        "sortColumns": "DIM_DATE",
    }
    r = _margin_http(
        EM_MARGIN_URL,
        params=params,
        headers={"Referer": "https://data.eastmoney.com/rzrq/total.html"},
        timeout=20,
    )
    j = r.json()
    data = (j.get("result") or {}).get("data") or []
    rows = []
    for row in data:
        d = guards._iso(row.get("DIM_DATE") or "")
        try:
            ye = float(row.get("RZYE") or 0)
        except (TypeError, ValueError):
            continue
        if d and ye > 0:
            rows.append({"d": d, "v": ye / 1e12, "yuan": ye})
    rows.sort(key=lambda x: x["d"])
    return rows


_OFFICIAL_MARGIN_MEMO: dict = {}


def official_margin_history_rows(existing: list[dict] | None, start: str, end: str) -> tuple[list[dict] | None, str]:
    """沪+深官方序列。11-05 及更早可沿用已核过的 history；11-06 起必须用交易所补点。"""
    import refresh_guards as guards

    start, end = guards._iso(start), guards._iso(end)
    exist_sig = tuple((x.get("d"), x.get("v")) for x in (existing or [])[-3:])
    memo_key = (start, end, exist_sig)
    if memo_key in _OFFICIAL_MARGIN_MEMO:
        return _OFFICIAL_MARGIN_MEMO[memo_key]
    sse = safe(lambda: fetch_sse_margin_map(start, end), default={}, label="margin_sse") or {}
    if not sse:
        # SSE 整体超时/失败时，不要直接掉到东财混用口径；沿用已核官方序列。
        existing_rows = []
        for x in (existing or []):
            d = guards._iso(x.get("d"))
            if d and start <= d <= end and x.get("v") is not None:
                row = {"d": d, "v": round(float(x["v"]), 4)}
                if x.get("sse") is not None:
                    row["sse"] = x["sse"]
                if x.get("szse") is not None:
                    row["szse"] = x["szse"]
                existing_rows.append(row)
        if existing_rows:
            print(f"[warn] margin_sse failed, kept existing official n={len(existing_rows)} last={existing_rows[-1]}")
            out = (existing_rows, "sse.queryMargin+szse.1837_xxpl")
            _OFFICIAL_MARGIN_MEMO[memo_key] = out
            return out
        return None, ""
    existing_map = {guards._iso(x.get("d")): x["v"] for x in (existing or []) if x.get("d") is not None and x.get("v") is not None}
    need_sz = [d for d in sorted(sse) if start <= d <= end and (d >= MARGIN_OFFICIAL_GAP_FROM or d not in existing_map)]
    sz = fetch_szse_margin_map(need_sz) if need_sz else {}
    rows: list[dict] = []
    for d in sorted(sse):
        if d < start or d > end:
            continue
        sh = sse[d]
        if d in sz:
            ye = sh + sz[d]
            rows.append({
                "d": d,
                "v": round(ye / 1e12, 4),
                "sse": round(sh / 1e12, 4),
                "szse": round(sz[d] / 1e12, 4),
            })
        elif d in existing_map:
            # 深交所补点失败时保留已核过的官方点，避免交易日空洞（例如单日 SSL 超时）。
            if d >= MARGIN_OFFICIAL_GAP_FROM:
                print(f"[warn] margin {d}: SZSE refetch missed, kept existing official {existing_map[d]}")
            rows.append({"d": d, "v": round(float(existing_map[d]), 4)})
    if not rows:
        _OFFICIAL_MARGIN_MEMO[memo_key] = (None, "")
        return None, ""
    out = (rows, "sse.queryMargin+szse.1837_xxpl")
    _OFFICIAL_MARGIN_MEMO[memo_key] = out
    return out


def _margin_indicator(wan_yi, date_s, source, note, meta):
    thr = 2.45
    status = "triggered" if wan_yi is not None and wan_yi <= thr else ("watching" if wan_yi is not None else "manual")
    meta = dict(meta or {})
    meta.setdefault("threshold_empty", 2.45)
    meta.setdefault("threshold_alt", 2.48)
    meta["date"] = date_s
    return indicator(
        "margin_balance",
        "融资余额",
        None if wan_yi is None else round(float(wan_yi), 4),
        thr,
        status,
        note=note,
        source=source,
        unit="万亿",
        meta=meta,
    )


def fetch_margin():
    """融资余额：上交所+深交所为主；东财仅回退（须标明口径）；金十最后回退且同样过期检查。"""
    import live_overlay as lo
    import refresh_guards as guards

    as_of = lo.as_of()
    existing = []
    if HIST_PATH.exists():
        try:
            existing = json.loads(HIST_PATH.read_text(encoding="utf-8")).get("margin_balance") or []
        except Exception:
            existing = []
    # 日历：已有融资/指数历史日 + as_of，用于过期判断
    cal = [x.get("d") for x in existing if x.get("d")]
    try:
        h = json.loads((ROOT / "data" / "history.json").read_text(encoding="utf-8"))
        cal += [x.get("d") for x in (h.get("csi1000_kline") or []) if x.get("d")]
    except Exception:
        pass
    cal = list(dict.fromkeys([*cal, as_of]))

    official, src = official_margin_history_rows(existing, HIST_START, as_of)
    em_rows = safe(lambda: fetch_em_margin_rows(20), default=[], label="margin_em") or []
    em_latest = em_rows[-1] if em_rows else None

    def attach_em(meta: dict, date_s: str) -> dict:
        if not em_latest:
            return meta
        meta = dict(meta)
        meta["em_date"] = em_latest["d"]
        meta["em_v"] = round(float(em_latest["v"]), 4)
        meta["em_note"] = "东财RPTA_RZRQ_LSHJ口径可能含北交所，与沪+深约差70亿量级，仅交叉校验不混用"
        if em_latest["d"] == date_s and meta.get("value_official") is not None:
            meta["em_diff"] = round(float(em_latest["v"]) - float(meta["value_official"]), 4)
        return meta

    if official:
        last = official[-1]
        date_s, wan_yi = last["d"], last["v"]
        lag = guards.trading_days_lag(date_s, as_of, cal + [x["d"] for x in official])
        stale = not guards.margin_date_is_fresh(date_s, as_of, cal + [x["d"] for x in official])
        note = (
            f"沪+深两市合计（上交所+深交所官方），数据日 {date_s}；"
            f"空仓阈值2.45万亿 / 备选2.48万亿；红线≤阈值"
        )
        if stale:
            note += f"；【过期】数据日落后 as_of {as_of} 达 {lag} 个交易日，超过{guards.MAX_MARGIN_LAG_TRADING_DAYS}日，不得视为T+1正常滞后"
            print(f"[warn] margin official stale: date={date_s} as_of={as_of} lag={lag}")
        else:
            print(f"[margin] official {date_s} {wan_yi} 万亿 lag={lag} vs as_of={as_of} n_hist={len(official)}")
        if em_latest and em_latest["d"] == date_s:
            print(f"[margin] eastmoney crosscheck {em_latest['d']} {round(em_latest['v'],4)} (可能含北交所，不混用)")
        meta = {
            "sse": last.get("sse"),
            "szse": last.get("szse"),
            "stale": stale,
            "lag_trading_days": lag,
            "value_official": wan_yi,
        }
        return _margin_indicator(wan_yi, date_s, src, note, attach_em(meta, date_s))

    # 官方失败：东财回退（标明口径，不做沪+深混用）
    if em_latest:
        date_s, wan_yi = em_latest["d"], round(float(em_latest["v"]), 4)
        lag = guards.trading_days_lag(date_s, as_of, cal + [r["d"] for r in em_rows])
        stale = not guards.margin_date_is_fresh(date_s, as_of, cal + [r["d"] for r in em_rows])
        note = (
            f"东财两融余额合计（RPTA_RZRQ_LSHJ，口径可能含北交所，与沪+深约差70亿量级，非沪+深混用），"
            f"数据日 {date_s}；空仓阈值2.45万亿 / 备选2.48万亿；红线≤阈值"
        )
        if stale:
            note += f"；【过期】数据日落后 as_of {as_of} 达 {lag} 个交易日，不得视为T+1正常滞后"
        return _margin_indicator(
            wan_yi,
            date_s,
            "eastmoney.RPTA_RZRQ_LSHJ (maybe incl. BSE, not SSE+SZSE)",
            note,
            {"stale": stale, "lag_trading_days": lag, "calibre": "eastmoney_maybe_incl_bse"},
        )

    # tushare 软回退
    ts_m = _ts_margin()
    if ts_m is not None:
        date_s, wan_yi = ts_m
        date_s = guards._iso(date_s)
        lag = guards.trading_days_lag(date_s, as_of, cal)
        stale = not guards.margin_date_is_fresh(date_s, as_of, cal)
        note = f"沪+深两市合计(tushare软回退)，数据日 {date_s}；空仓阈值2.45万亿 / 备选2.48万亿；红线≤阈值"
        if stale:
            note += f"；【过期】数据日落后 as_of {as_of} 达 {lag} 个交易日，不得视为T+1正常滞后"
        return _margin_indicator(
            wan_yi, date_s, "tushare.margin(soft)", note,
            {"stale": stale, "lag_trading_days": lag},
        )

    # 金十/akshare 最后回退，同样过期检查（不得再把停更截面当成最新）
    sh = safe(lambda: ak.macro_china_market_margin_sh(), label="margin_sh_jin10")
    sz = safe(lambda: ak.macro_china_market_margin_sz(), label="margin_sz_jin10")
    if sh is not None and sz is not None and len(sh) and len(sz):
        sh, sz = sh.copy(), sz.copy()
        sh["日期"] = pd.to_datetime(sh["日期"])
        sz["日期"] = pd.to_datetime(sz["日期"])
        common = sorted(set(sh["日期"]) & set(sz["日期"]))
        if common:
            d = common[-1]
            total = float(sh.loc[sh["日期"] == d, "融资余额"].iloc[0]) + float(
                sz.loc[sz["日期"] == d, "融资余额"].iloc[0]
            )
            date_s = str(d.date())
            wan_yi = total / 1e12
            lag = guards.trading_days_lag(date_s, as_of, cal)
            stale = not guards.margin_date_is_fresh(date_s, as_of, cal)
            note = f"沪+深两市合计（金十CDN最后回退），数据日 {date_s}；空仓阈值2.45万亿 / 备选2.48万亿；红线≤阈值"
            if stale:
                note += f"；【过期】数据日落后 as_of {as_of} 达 {lag} 个交易日，不得视为T+1正常滞后；金十有返回不代表数据新鲜"
                print(f"[warn] margin jin10 stale: date={date_s} as_of={as_of} lag={lag}")
            return _margin_indicator(
                wan_yi,
                date_s,
                "akshare.macro_china_market_margin_sh+sz (jin10 last-resort)",
                note,
                {
                    "stale": stale,
                    "lag_trading_days": lag,
                    "sse": round(float(sh.loc[sh["日期"] == d, "融资余额"].iloc[0]) / 1e12, 4),
                    "szse": round(float(sz.loc[sz["日期"] == d, "融资余额"].iloc[0]) / 1e12, 4),
                },
            )

    return _margin_indicator(
        None,
        None,
        "none",
        "沪深融资余额官方/回退源均失败，请手动录入（万亿）",
        {"stale": True},
    )


# ---------- 3. IM贴水 ----------
# ---------- 3. IM贴水 ----------
def fetch_im_basis():
    """贴水约定: 贴水点数 = 现货指数 - 期货价格。禁止昨收现货配今日期货。"""
    import live_overlay as lo

    idx = None
    fut = None
    idx_date = None
    fut_date = None
    src_bits = []
    idf, idx_src = _idx_daily("sh000852", limit=5, label="idx_ts")
    if idf is not None and len(idf):
        idx = float(idf.iloc[-1]["close"])
        idx_date = str(pd.to_datetime(idf.iloc[-1]["date"]).date())
        src_bits.append(idx_src)
    # 软回退 tushare 期货（若日与 asOf 不符会被 align 丢掉）
    fdf_ts = _ts_fut_im()
    if fdf_ts is not None and len(fdf_ts) and "close" in fdf_ts.columns:
        fut = float(fdf_ts.iloc[-1]["close"])
        if "trade_date" in fdf_ts.columns:
            fut_date = str(fdf_ts.iloc[-1]["trade_date"])
            if len(fut_date) == 8:
                fut_date = f"{fut_date[:4]}-{fut_date[4:6]}-{fut_date[6:]}"
        src_bits.append("tushare.fut_daily")
    im = lo.live_im()
    if im:
        if fut is None:
            fut = float(im["last"])
            fut_date = im["date"]
            src_bits.append("sina.nf_IM0")
        elif not fut_date:
            fut_date = im["date"]
    if fut is None:
        fdf = safe(lambda: ak.futures_main_sina(symbol="IM0"), label="IM0")
        if fdf is not None and len(fdf):
            fut = float(fdf.iloc[-1]["收盘价"])
            fut_date = str(fdf.iloc[-1]["日期"])[:10]
            src_bits.append("akshare.futures_main_sina")
    spot2, fut2, align_note, corrected = lo.align_spot_fut_for_basis(idx, idx_date, fut, fut_date)
    if corrected:
        src_bits.append("sina_live_align")
        print(f"[纠偏] im_basis: {align_note}")
    if spot2 is None or fut2 is None:
        return indicator(
            "im_basis",
            "IM贴水",
            None,
            160,
            "manual",
            note=("无法对齐同日现货/期货；" + (align_note or "贴水=指数−期货，恐慌≥160"))
            + f"；asOf={lo.as_of()}",
            source=" + ".join(src_bits) or "none",
            unit="点",
            meta={"correction": corrected, "as_of": lo.as_of(), "align_note": align_note},
        )
    idx, fut = spot2, fut2
    discount = idx - fut
    status = "triggered" if discount >= 160 else "watching"
    corr_tag = f"；【纠偏已触发】{align_note}" if corrected else "；【纠偏未触发】日线与asOf已对齐"
    return indicator(
        "im_basis",
        "IM贴水",
        round(discount, 1),
        160,
        status,
        note=(
            f"约定：贴水=现货(中证1000 {idx:.1f}@{lo.as_of()}) − IM连续 {fut:.1f}；"
            f"正数=期货贴水；恐慌≥160点{corr_tag}"
        ),
        source=" + ".join(src_bits) or "mixed",
        unit="点",
        meta={
            "index": round(idx, 2),
            "futures": round(fut, 2),
            "convention": "index - futures",
            "as_of": lo.as_of(),
            "correction": corrected,
            "align_note": align_note,
        },
    )


# ---------- 4. 3根大阴线 ----------
def fetch_three_yin():
    df, src = _idx_daily("sh000852", limit=80, label="yin_ohlc")
    if df is None or len(df) < 20:
        return indicator(
            "three_yin",
            "3根大阴线",
            None,
            "≥3根大阴",
            "unknown",
            note="K线获取失败",
            source="none",
        )
    d = df.tail(40).copy()
    d["prev"] = d["close"].shift(1)
    d["chg"] = (d["close"] - d["prev"]) / d["prev"] * 100
    d["body"] = d["open"] - d["close"]  # 阳为正？阴线 body>0 when open>close
    d["yin"] = d["close"] < d["open"]
    d["down"] = d["close"] < d["prev"]
    # 大阴：阴线 + 跌幅绝对值 >= 近期20日跌幅75分位 或 |chg|>=1.5
    down_mags = (-d["chg"]).clip(lower=0)
    thr_chg = max(1.5, float(down_mags.tail(20).quantile(0.75)))
    d["big_yin"] = d["yin"] & d["down"] & (d["chg"] <= -thr_chg)

    # 在最近10个交易日找连续或近似连续的3根大阴；允许中间夹1根非大阴
    recent = d.tail(12).reset_index(drop=True)
    hits = []
    for i in range(len(recent)):
        if not bool(recent.loc[i, "big_yin"]):
            continue
        group = [i]
        j = i + 1
        while j < len(recent) and len(group) < 3:
            gap = j - group[-1]
            if gap > 2:
                break  # 相邻大阴最多隔1根
            if bool(recent.loc[j, "big_yin"]):
                group.append(j)
            j += 1
        # 组合须落在不超过5个交易日的窗口内
        if len(group) >= 3 and group[2] - group[0] <= 4:
            bodies = [float(recent.loc[k, "body"]) for k in group[:3]]
            # 第1根不得是最大实体
            if bodies[0] < max(bodies[1], bodies[2]) or bodies[0] != max(bodies):
                # 1st must NOT be the largest
                if bodies[0] < max(bodies):
                    dates = [str(recent.loc[k, "date"])[:10] for k in group[:3]]
                    chgs = [round(float(recent.loc[k, "chg"]), 2) for k in group[:3]]
                    hits.append({"dates": dates, "chgs": chgs, "bodies": [round(b, 1) for b in bodies]})

    # also check last 3 big_yin occurrences regardless of gaps (hard signal window)
    by = recent[recent["big_yin"]].tail(3)
    hard = False
    detail = ""
    confidence = "low"
    if len(hits):
        hard = True
        h = hits[-1]
        detail = f"检测到大阴组合 {h['dates']} 跌幅{h['chgs']}%"
        confidence = "medium"
    elif len(by) >= 3:
        bodies = list((by["open"] - by["close"]).astype(float))
        if bodies[0] < max(bodies):
            hard = True
            detail = f"近窗3根大阴 {list(by['date'].astype(str))} 跌幅{[round(x,2) for x in by['chg']]}"
            confidence = "medium"
        else:
            detail = "近有大阴但第1根实体最大，硬信号不满足"
            confidence = "low"
    else:
        last3 = recent.tail(3)
        detail = (
            f"近3日跌幅{[round(float(x),2) for x in last3['chg']]}；"
            f"大阴阈值约{thr_chg:.2f}%；大阴日数={int(recent['big_yin'].sum())}"
        )
        confidence = "heuristic"

    # softer: count consecutive down yin in last 5
    last5 = recent.tail(5)
    n_big = int(last5["big_yin"].sum())
    status = "triggered" if hard else ("watching" if n_big >= 2 else "watching")
    return indicator(
        "three_yin",
        "3根大阴线",
        f"{'是' if hard else '否'}({n_big}/近5大阴)",
        "≥3根且首根非最大",
        status if hard else "watching",
        note=detail + f"；置信度={confidence}；标的=中证1000",
        source=src,
        meta={"hard": hard, "confidence": confidence, "thr_chg": round(thr_chg, 2), "hits": hits[-1] if hits else None},
    )


# ---------- 5. 成交量 缩+放 ----------
def fetch_vol_pattern():
    df, src = _idx_daily("sh000852", limit=60, label="vol")
    if df is None or len(df) < 30:
        return indicator(
            "vol_shrink_expand",
            "成交量 缩+放",
            None,
            "缩量过程+急跌放量",
            "unknown",
            note="成交量数据失败",
            source="none",
        )
    d = df.tail(20).copy()
    d["chg"] = d["close"].pct_change() * 100
    vols = d["volume"].values
    chgs = d["chg"].values
    dates = d["date"].astype(str).values
    # shrink process: last 5-8 days before last day have declining vol trend
    # then last day: sharp drop + vol expansion vs prior day / vs shrink avg
    triggered = False
    note_parts = []
    # look at window ending today
    for end in range(len(d) - 1, max(8, len(d) - 6), -1):
        window = vols[end - 6 : end]  # before last
        last_v = vols[end]
        last_c = chgs[end]
        if any(math.isnan(x) for x in list(window) + [last_v, last_c]):
            continue
        # shrink: at least 3 of last 5 pre-days declining vs their prev, or vol slope negative
        pre = vols[end - 5 : end]
        declines = sum(1 for i in range(1, len(pre)) if pre[i] < pre[i - 1])
        shrink_avg = float(sum(pre) / len(pre))
        expand = last_v > shrink_avg * 1.15 and last_v > pre[-1] * 1.1
        sharp = last_c <= -2.0
        if declines >= 2 and expand and sharp:
            triggered = True
            note_parts.append(
                f"{dates[end][:10]} 急跌{last_c:.2f}%且放量(量={last_v/1e8:.1f}亿手)；"
                f"前序缩量天数≈{declines}"
            )
            break
    # today snapshot
    last_c = float(d.iloc[-1]["chg"])
    last_v = float(d.iloc[-1]["volume"])
    prev_v = float(d.iloc[-2]["volume"])
    ma5 = float(d["volume"].tail(5).mean())
    status = "triggered" if triggered else "watching"
    if not note_parts:
        note_parts.append(
            f"最新{dates[-1][:10]} 跌幅{last_c:.2f}% 量比昨{last_v/prev_v:.2f} vs5日均{last_v/ma5:.2f}；"
            f"启发式未完全满足「缩量过程→急跌放量」"
        )
    return indicator(
        "vol_shrink_expand",
        "成交量 缩+放",
        "触发" if triggered else "观察中",
        "缩量后急跌放量",
        status,
        note="；".join(note_parts) + "；标的中证1000；弱转强换手启发式",
        source=src,
        meta={"last_chg": round(last_c, 2), "vol_vs_prev": round(last_v / prev_v, 2)},
    )


# ---------- 6. 大盘小盘比 MAX ----------
def fetch_large_small_ratio():
    d3, src3 = _idx_daily("sh000300", limit=300, label="hs300")
    d1, src1 = _idx_daily("sh000852", limit=300, label="csi1000")
    if d3 is None or d1 is None:
        return indicator(
            "large_small_ratio",
            "大盘小盘比 MAX",
            None,
            "历史极值/高分位",
            "manual",
            note="沪深300/中证1000比值计算失败",
            source="none",
        )
    m = d3[["date", "close"]].rename(columns={"close": "c300"}).merge(
        d1[["date", "close"]].rename(columns={"close": "c1000"}), on="date"
    )
    m["ratio"] = m["c300"] / m["c1000"]
    win = m.tail(250)
    cur = float(m.iloc[-1]["ratio"])
    mx = float(win["ratio"].max())
    pct = float((win["ratio"] <= cur).mean())
    # once hit extreme (pct>=0.98 or within 1% of max) stays "triggered" flag in meta
    extreme_now = pct >= 0.98 or cur >= mx * 0.99
    # recent 60d ever hit
    win60 = m.tail(60)
    hit_recent = bool((win60["ratio"] >= win["ratio"].quantile(0.98)).any())
    status = "triggered" if extreme_now or hit_recent else "watching"
    return indicator(
        "large_small_ratio",
        "大盘小盘比 MAX",
        round(cur, 4),
        "250日≥98分位或近峰值",
        status if extreme_now else ("watching" if hit_recent else "watching"),
        note=(
            f"比值=沪深300/中证1000；当前{cur:.4f}，250日分位{pct*100:.1f}%，"
            f"250日峰值{mx:.4f}；近60日曾触极端={hit_recent}；"
            f"{'当前近极值(触发)' if extreme_now else '未到MAX，观察'}；触发后逻辑上持续有效需主观确认"
        ),
        source=f"{src3}|{src1}",
        meta={
            "percentile_250": round(pct, 4),
            "max_250": round(mx, 4),
            "hit_recent_60d": hit_recent,
            "extreme_now": extreme_now,
        },
    )


# ---------- 7. 加息概率 ----------
def fetch_hike_prob():
    # CME FedWatch page reachable but JSON API often SSL-blocked; leave manual with link
    return indicator(
        "hike_prob",
        "加息概率提升",
        None,
        "CPI窗口概率抬升",
        "manual",
        note="请对照 CME FedWatch / 多加息路径概率；触发后标红可回落仍需监控。链接: https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
        source="manual+CME FedWatch",
        meta={"link": "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html"},
    )


# ---------- 8. IM指数点位 ----------
def fetch_im_level():
    import live_overlay as lo

    val = None
    src = "none"
    im = lo.live_im()
    if im:
        val = float(im["last"])
        src = f"sina.nf_IM0@{im['date']}"
    if val is None:
        fdf_ts = _ts_fut_im()
        if fdf_ts is not None and len(fdf_ts) and "close" in fdf_ts.columns:
            val = float(fdf_ts.iloc[-1]["close"])
            src = "tushare.fut_daily"
    if val is None:
        fdf = safe(lambda: ak.futures_main_sina(symbol="IM0"), label="IM0lvl")
        if fdf is not None and len(fdf):
            val = float(fdf.iloc[-1]["收盘价"])
            src = "akshare.futures_main_sina"
    if val is None:
        return indicator(
            "im_level",
            "IM指数点位",
            None,
            6600,
            "manual",
            note="IM连续合约点位获取失败；红线≤6600（语境6400–6700）",
            source="none",
            unit="点",
        )
    status = "triggered" if val <= 6600 else "watching"
    return indicator(
        "im_level",
        "IM指数点位",
        round(val, 1),
        6600,
        status,
        note="IM连续；红线≤6600；观察带6400–6700",
        source=src,
        unit="点",
        meta={"range": [6400, 6700]},
    )


# ---------- 9. 科创50 ----------
def fetch_star50():
    import live_overlay as lo

    val = None
    src = "none"
    df_ts, src_ts = _idx_daily("sh000688", limit=5, label="000688")
    if df_ts is not None and len(df_ts):
        val = float(df_ts.iloc[-1]["close"])
        src = src_ts
    if val is None:
        px = lo.live_index_px("sh000688")
        if px is not None:
            val = px
            src = f"sina@{lo.as_of()}"
    if val is None:
        return indicator(
            "star50",
            "科创50",
            None,
            1250,
            "manual",
            note="科创50(000688)获取失败；红线≤1250（1200–1300）",
            source="none",
        )
    status = "triggered" if val <= 1250 else "watching"
    return indicator(
        "star50",
        "科创50",
        round(val, 2),
        1250,
        status,
        note="000688；红线≤1250；观察带1200–1300",
        source=src,
        meta={"range": [1200, 1300]},
    )


# ---------- 10. 韭圈情绪 ----------
def fetch_jiuquan():
    return indicator(
        "jiuquan_sentiment",
        "韭圈情绪指数",
        None,
        3,
        "manual",
        note="已排查：韭圈儿(funddb/jiucaishuo)无公开文档化接口，需登录/签名，本机请求返回500；暂无可靠免费源，请手动录入。红线≤3（极端）；若曾触及3后即使回升>10仍记「曾触发」状态——请在面板勾选曾触发",
        source="manual",
        meta={"ever_triggered_logic": True},
    )


# ---------- 11. PCR 3/4 ----------
def _pcr_oi(df) -> float | None:
    if df is None or len(df) == 0:
        return None
    call = pd.to_numeric(df.get("看涨合约-持仓量"), errors="coerce").fillna(0).sum()
    put = pd.to_numeric(df.get("看跌合约-持仓量"), errors="coerce").fillna(0).sum()
    if call <= 0:
        return None
    return float(put / call)


def _pcr_etf_sina(underlying: str, months: tuple[str, ...] | None = None) -> dict | None:
    """上交所 ETF 期权：OP_UP/OP_DOWN 合约列表 + CON_OP 持仓量 → Put/Call。"""
    import live_overlay as lo

    if months is None:
        # 近月+次月+季月：用当前 asOf 推 YYMM
        asof = lo.as_of()
        y, m = int(asof[:4]) % 100, int(asof[5:7])
        cand = []
        yy, mm = y, m
        for _ in range(6):
            cand.append(f"{yy:02d}{mm:02d}")
            mm += 1
            if mm > 12:
                mm = 1
                yy += 1
        months = tuple(cand[:4])
    call_codes: list[str] = []
    put_codes: list[str] = []
    for ym in months:
        hq = safe(lambda ym=ym: lo.sina_hq([f"OP_UP_{underlying}{ym}", f"OP_DOWN_{underlying}{ym}"]),
                  label=f"op_{underlying}_{ym}")
        if not hq:
            continue
        up = hq.get(f"OP_UP_{underlying}{ym}")
        dn = hq.get(f"OP_DOWN_{underlying}{ym}")
        if up:
            call_codes += [x for x in ",".join(up).split(",") if x.startswith("CON_OP_")]
        if dn:
            put_codes += [x for x in ",".join(dn).split(",") if x.startswith("CON_OP_")]
    call_codes = list(dict.fromkeys(call_codes))
    put_codes = list(dict.fromkeys(put_codes))
    allc = call_codes + put_codes
    if not allc:
        return None
    data = {}
    for i in range(0, len(allc), 80):
        chunk = allc[i : i + 80]
        part = safe(lambda c=chunk: lo.sina_hq(c), label=f"con_op_{underlying}")
        if part:
            data.update(part)

    def oi_sum(codes):
        s = 0.0
        for c in codes:
            parts = data.get(c)
            if parts and len(parts) > 5:
                try:
                    s += float(parts[5])
                except (TypeError, ValueError):
                    pass
        return s

    c_oi, p_oi = oi_sum(call_codes), oi_sum(put_codes)
    if c_oi <= 0:
        return None
    return {
        "pcr": round(p_oi / c_oi, 3),
        "call_oi": c_oi,
        "put_oi": p_oi,
        "n_call": len(call_codes),
        "n_put": len(put_codes),
        "underlying": underlying,
    }


def _pcr_cffex_leg(list_fn, spot_fn, list_key: str, as_of: str, label: str) -> dict | None:
    """对 list_sina 给出的未到期合约按持仓量汇总 PCR；禁止使用 akshare 默认到期合约。"""
    import refresh_guards as guards

    raw = list_fn()
    listed = ak_compat.listed_contracts(raw, list_key)
    contracts = guards.select_active_cffex_contracts(list(listed or []), as_of)
    if not contracts:
        print(f"[warn] pcr_{label}: no active contracts after filtering expired defaults")
        return None
    tot_call = 0.0
    tot_put = 0.0
    per = []
    for sym in contracts:
        # 必须显式传 symbol，绝不能调用 spot_fn() 使用 io2204/mo2208/ho2303 默认值
        df = safe(lambda s=sym: spot_fn(symbol=s), label=f"pcr_{label}_{sym}")
        p, c, u = None, 0.0, 0.0
        if df is not None and len(df):
            call = pd.to_numeric(df.get("看涨合约-持仓量"), errors="coerce").fillna(0).sum()
            put = pd.to_numeric(df.get("看跌合约-持仓量"), errors="coerce").fillna(0).sum()
            c, u = float(call), float(put)
            if c > 0:
                p = u / c
        per.append({"contract": sym, "pcr": None if p is None else round(p, 3), "call_oi": c, "put_oi": u})
        tot_call += c
        tot_put += u
    if tot_call <= 0:
        return None
    near = contracts[0]
    near_info = next((x for x in per if x["contract"] == near), None)
    return {
        "pcr": round(tot_put / tot_call, 3),
        "call_oi": tot_call,
        "put_oi": tot_put,
        "contracts": contracts,
        "per_contract": per,
        "near": near,
        "near_pcr": None if not near_info else near_info["pcr"],
        "as_of": as_of,
    }


def fetch_pcr():
    """PCR≈认沽持仓/认购持仓。目标腿：沪深300/中证1000/中证500/科创。

    - CFFEX：IO/MO/(HO参考)
    - ETF代理：510500→中证500，588000→科创50（新浪持仓量）
    - 触发：可得目标腿中极端(≥1.0)占比 ≥3/4；若可得<3 则不虚增触发（unknown/watching）
    - 缺失腿标 unknown，不假装有数据
    """
    series: dict[str, float] = {}
    sources: dict[str, str] = {}
    detail: dict[str, dict] = {}
    cffex_contracts: dict[str, list[str]] = {}
    cffex_detail: dict[str, dict] = {}
    # CFFEX 指数期权：必须显式传入未到期合约。未传 symbol 时 akshare 默认 io2204/mo2208/ho2303（已到期），
    # 会得到长期冻结的 0.674/1.036/0.347，造成假「1/4 极端」。
    import live_overlay as lo
    import refresh_guards as guards

    as_of = lo.as_of()
    cffex_specs = [
        ("沪深300", "hs300", "沪深300指数"),
        ("中证1000", "zz1000", "中证1000指数"),
        ("上证50", "sz50", "上证50指数"),
    ]
    for key, kind, list_key in cffex_specs:
        list_fn = ak_compat.cffex_option_list_fn(ak, kind)
        spot_fn = ak_compat.cffex_option_spot(ak, kind)
        if list_fn is None or spot_fn is None:
            print(f"[warn] pcr_{key}: CFFEX option API unavailable or renamed; skipping leg")
            continue
        info = safe(lambda lf=list_fn, sf=spot_fn, lk=list_key, k=key: _pcr_cffex_leg(lf, sf, lk, as_of, k),
                    label=f"pcr_{key}")
        if not info or info.get("pcr") is None:
            continue
        series[key] = float(info["pcr"])
        sources[key] = "cffex_sina"
        cffex_contracts[key] = list(info.get("contracts") or [])
        cffex_detail[key] = info

    # 中证500 / 科创 — ETF 期权代理腿
    etf_legs = [("中证500", "510500"), ("科创", "588000")]
    for key, und in etf_legs:
        info = safe(lambda u=und: _pcr_etf_sina(u), label=f"pcr_etf_{und}")
        if info and info.get("pcr") is not None:
            series[key] = float(info["pcr"])
            sources[key] = f"sse_etf_sina:{und}"
            detail[key] = info
        else:
            detail[key] = {"status": "unavailable", "underlying": und}

    TARGET = ["沪深300", "中证1000", "中证500", "科创"]
    REF = ["上证50"]  # 参考腿，不计入 3/4 分母
    extreme_thr = 1.0
    available = [k for k in TARGET if k in series]
    missing = [k for k in TARGET if k not in series]
    extreme_legs = [k for k in available if series[k] >= extreme_thr]
    n_avail = len(available)
    n_ext = len(extreme_legs)
    # 口径：可得目标腿中 ≥3/4 为极端 → 触发；可得<3 不虚增
    need = max(1, -(-n_avail * 3 // 4)) if n_avail else 3  # ceil(3/4 * n)
    if n_avail >= 3 and n_ext >= need:
        status = "triggered"
    elif n_avail == 0:
        status = "manual"
    else:
        status = "watching"
    # 展示：极端数/可得数（并注明目标4）
    value = f"{n_ext}/{n_avail}极端(目标4腿)" if n_avail else None
    thr_txt = f"可得目标腿中≥3/4极端(阈值PCR≥{extreme_thr})；缺腿=unknown不虚增"
    note = (
        f"目标腿PCR(持仓Put/Call)：{{{', '.join(f'{k}:{series[k]}' for k in TARGET if k in series)}}}"
        f"；参考腿：{{{', '.join(f'{k}:{series[k]}' for k in REF if k in series)}}}"
        f"；缺失目标腿={missing or '无'}（标unknown，不计入触发分母）。"
        f"启发式≥{extreme_thr}为偏极端；当前可得{n_avail}/4，极端{n_ext}，需≥{need}才触发。"
        f"中证500/科创为ETF期权代理(510500/588000)，非CFFEX指数期权。"
    )
    if cffex_contracts:
        bits = []
        for k, cs in cffex_contracts.items():
            near = (cffex_detail.get(k) or {}).get("near")
            bits.append(f"{k}:{','.join(cs)}" + (f"(近月{near})" if near else ""))
        note += " CFFEX为未到期合约持仓汇总，已禁用默认到期合约。" + "；".join(bits) + "。"
    return indicator(
        "pcr_3of4",
        "PCR 3/4",
        value,
        thr_txt,
        status,
        note=note,
        source="cffex_sina+sse_etf_sina",
        meta={
            "pcr": series,
            "sources": sources,
            "target_legs": TARGET,
            "ref_legs": REF,
            "available": available,
            "missing": missing,
            "extreme_legs": extreme_legs,
            "extreme_threshold": extreme_thr,
            "need_extreme": need,
            "rule": "≥3/4 of available target legs; missing=unknown no inflate",
            "etf_detail": detail,
            "cffex_contracts": cffex_contracts,
            "cffex_detail": cffex_detail,
        },
    )


# ---------- 12. 6大科技点位 ----------
def fetch_tech():
    syms = {
        "s_sh512480": "半导体ETF",
        "s_sz159995": "芯片ETF",
        "s_sz159516": "半导设备",
        "s_sh512760": "芯片ETF国泰",
        "s_sz159819": "AI智能",
        "s_sh588000": "科创50ETF",
    }
    ts_map = {
        "半导体ETF": "512480.SH",
        "芯片ETF": "159995.SZ",
        "半导设备": "159516.SZ",
        "芯片ETF国泰": "512760.SH",
        "AI智能": "159819.SZ",
        "科创50ETF": "588000.SH",
    }
    levels = {}
    src = "sina ETF proxies"
    hq = safe(lambda: sina_hq(list(syms.keys())), label="tech")
    if hq:
        for k, name in syms.items():
            if k in hq:
                levels[name] = {
                    "price": float(hq[k][1]),
                    "chg_pct": float(hq[k][3]),
                }
    if not levels:
        for name, ts_code in ts_map.items():
            px = _ts_fund_last(ts_code)
            if px is not None:
                levels[name] = {"price": px, "chg_pct": 0.0}
        if levels:
            src = "tushare.fund_daily(soft)"
    if not levels:
        return indicator(
            "tech_six",
            "6大科技点位",
            None,
            "CPO+半导体关键位",
            "manual",
            note="代理ETF行情失败；请手动标注CPO/半导体关键点位",
            source="none",
        )
    summary = "；".join(f"{n} {v['price']}({v['chg_pct']:+.2f}%)" for n, v in levels.items())
    return indicator(
        "tech_six",
        "6大科技点位",
        "代理行情已更新",
        "CPO+半导体关键位",
        "manual",
        note=f"仅ETF代理参考（非完整6大点位）：{summary}。CPO专用指数/个股关键位请手动维护。",
        source=src,
        meta={"proxies": levels},
    )


# ---------- 历史数据（自 HIST_START 起的全部交易日） ----------
HIST_PATH = ROOT / "data" / "history.json"
HIST_START = "2026-01-01"
# 拉取上限：覆盖年初至今并留缓冲（约 200+ 交易日）
N_HIST_FETCH = 260


def _hist_since(rows):
    """保留 d >= HIST_START 的点。"""
    return [x for x in rows if str(x.get("d", ""))[:10] >= HIST_START]


def fetch_history(latest_inds):
    h = {"generated_at": now_iso(), "from": HIST_START}
    idx, _ = _idx_daily("sh000852", limit=N_HIST_FETCH, label="h_1000")
    if idx is None:
        idx = safe(lambda: ak_compat.index_daily(ak, "sh000852"), label="h_1000")
    if idx is not None:
        d = idx.copy()
        d["d"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
        d["chg"] = d["close"].pct_change() * 100
        # 阈值用全样本近20日；写出时再按 HIST_START 过滤
        thr = max(1.5, float((-d["chg"]).clip(lower=0).tail(20).quantile(0.75)))
        d = d[d["d"] >= HIST_START]
        h["csi1000_kline"] = [
            {"d": r.d, "o": round(r.open, 2), "c": round(r.close, 2), "l": round(r.low, 2),
             "h": round(r.high, 2), "v": float(r.volume), "chg": round(float(r.chg) if pd.notna(r.chg) else 0.0, 2),
             "big_yin": bool(r.close < r.open and pd.notna(r.chg) and r.chg <= -thr)}
            for r in d.itertuples()
        ]
        fut = safe(lambda: ak.futures_main_sina(symbol="IM0"), label="h_IM0")
        import live_overlay as lo
        live = lo.fetch_live()
        asof = live["as_of"]
        fm = {}
        if fut is not None:
            f = fut[["日期", "收盘价"]].copy()
            f["d"] = pd.to_datetime(f["日期"]).dt.strftime("%Y-%m-%d")
            fm = dict(zip(f["d"], f["收盘价"]))
        # 用 sina IM 覆盖/追加 asOf 点，避免历史贴水用昨收现货
        im = live.get("im")
        if im:
            fm[asof] = float(im["last"])
            if asof not in [k["d"] for k in h.get("csi1000_kline", [])]:
                # kline 应由 overlay 已追加；若仍缺则跳过 basis 当日
                pass
            else:
                print(f"[纠偏] history IM@{asof}={im['last']}")
        h["im_level"] = [{"d": k["d"], "v": round(float(fm[k["d"]]), 1)} for k in h["csi1000_kline"] if k["d"] in fm]
        h["im_basis"] = []
        for k in h["csi1000_kline"]:
            if k["d"] not in fm:
                continue
            # 硬门禁：现货点日期必须有对应同日期货
            h["im_basis"].append({"d": k["d"], "v": round(k["c"] - float(fm[k["d"]]), 1)})
    star, _ = _idx_daily("sh000688", limit=N_HIST_FETCH, label="h_star")
    if star is None:
        star = safe(lambda: ak_compat.index_daily(ak, "sh000688"), label="h_star")
    if star is not None:
        star = star.copy()
        star["d"] = pd.to_datetime(star["date"]).dt.strftime("%Y-%m-%d")
        star = star[star["d"] >= HIST_START]
        h["star50"] = [{"d": r.d, "v": round(r.close, 2)} for r in star.itertuples()]
    hs, _ = _idx_daily("sh000300", limit=N_HIST_FETCH, label="h_300")
    if hs is None:
        hs = safe(lambda: ak_compat.index_daily(ak, "sh000300"), label="h_300")
    if hs is not None and idx is not None:
        m = hs[["date", "close"]].merge(idx[["date", "close"]], on="date", suffixes=("_3", "_1"))
        m["r"] = m["close_3"] / m["close_1"]
        m["d"] = pd.to_datetime(m["date"]).dt.strftime("%Y-%m-%d")
        m = m[m["d"] >= HIST_START]
        h["large_small_ratio"] = [{"d": r.d, "v": round(r.r, 4)} for r in m.itertuples()]
    # 融资余额历史：官方沪+深补齐 11-05 之后缺失交易日，不只改最新一点。
    old = {}
    if HIST_PATH.exists():
        try:
            old = json.loads(HIST_PATH.read_text(encoding="utf-8"))
        except Exception:
            old = {}
    existing_margin = old.get("margin_balance") or []
    official_rows, official_src = official_margin_history_rows(existing_margin, HIST_START, datetime.now(TZ).strftime("%Y-%m-%d"))
    if official_rows:
        h["margin_balance"] = [{"d": r["d"], "v": round(float(r["v"]), 4)} for r in official_rows]
        print(f"[margin] history official {official_src} n={len(h['margin_balance'])} last={h['margin_balance'][-1]}")
    else:
        # 官方失败才退回已有序列，避免用金十把 11-06 之后的点抹掉
        if existing_margin:
            h["margin_balance"] = [{"d": x["d"], "v": x["v"]} for x in existing_margin if str(x.get("d", "")) >= HIST_START]
            print(f"[warn] margin history official empty, kept existing n={len(h['margin_balance'])}")
        else:
            print("[warn] margin history official empty and no existing series")
    # PCR 无完整官方历史：每次运行追加快照；剔除由过期默认合约产生的冻结三腿，以免污染序列
    import refresh_guards as guards
    pcr_hist = old.get("pcr", [])
    cleaned = []
    for row in pcr_hist:
        r = dict(row)
        if guards.pcr_values_are_frozen_defaults(r):
            for k in guards.FROZEN_CFFEX_PCR:
                r.pop(k, None)
        cleaned.append(r)
    pcr_hist = cleaned
    pcr_ind = next((i for i in latest_inds if i["id"] == "pcr_3of4"), None)
    pcr_now = (pcr_ind.get("meta") or {}).get("pcr") if pcr_ind else None
    if pcr_now and not guards.pcr_values_are_frozen_defaults(pcr_now):
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        pcr_hist = [x for x in pcr_hist if x.get("d") != today] + [{"d": today, **pcr_now}]
    h["pcr"] = _hist_since(pcr_hist)
    h["n"] = len(h.get("csi1000_kline") or h.get("im_level") or [])
    HIST_PATH.write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")
    print("已写入", HIST_PATH, {k: len(v) for k, v in h.items() if isinstance(v, list)}, "from", HIST_START)


def _validate(payload, hist_path, extra_path):
    """刷新后校验：贴水同日、VIX历史、PCR口径。返回 (ok, lines)。"""
    import live_overlay as lo
    lines = []
    ok = True
    asof = payload.get("as_of") or lo.as_of()
    lines.append(f"as_of={asof} generated_at={payload.get('generated_at')}")
    # 纠偏日志
    if lo.CORRECTION_LOG:
        lines.append("纠偏触发: YES")
        for x in lo.CORRECTION_LOG:
            lines.append(f"  - {x}")
    else:
        lines.append("纠偏触发: NO（日线已含 asOf 或无可用新浪价）")
    # IM 贴水同日
    im = next((i for i in payload["indicators"] if i["id"] == "im_basis"), None)
    if im:
        meta = im.get("meta") or {}
        lines.append(
            f"im_basis value={im.get('value')} correction={meta.get('correction')} "
            f"index={meta.get('index')} fut={meta.get('futures')} note_ok={asof in (im.get('note') or '')}"
        )
        if im.get("value") is not None and meta.get("index") and meta.get("futures"):
            # 粗检：贴水=现货-期货
            expect = round(float(meta["index"]) - float(meta["futures"]), 1)
            if abs(expect - float(im["value"])) > 0.2:
                ok = False
                lines.append(f"FAIL im_basis arithmetic {im['value']} vs {expect}")
            else:
                lines.append("PASS im_basis 算术/同日对齐")
        elif im.get("status") == "manual":
            lines.append("WARN im_basis manual")
    # VIX 历史
    try:
        eh = json.loads(extra_path.read_text(encoding="utf-8"))
        vix = eh.get("csi1000_vix") or []
        days = [x["d"] for x in vix]
        lines.append(f"vix_hist n={len(vix)} last={vix[-1] if vix else None}")
        if asof not in days:
            lines.append(f"WARN vix_hist missing asOf {asof}")
        else:
            lines.append(f"PASS vix_hist contains asOf {asof}")
        vix_ind = next((i for i in payload["indicators"] if i["id"] == "csi1000_vix"), None)
        if vix_ind and (vix_ind.get("meta") or {}).get("kind") == "atm_iv_proxy":
            if "代理" not in (vix_ind.get("note") or "") and "非官方" not in (vix_ind.get("note") or ""):
                lines.append("WARN vix proxy note missing 代理/非官方")
            else:
                lines.append("PASS vix proxy note")
    except Exception as e:
        ok = False
        lines.append(f"FAIL read extra_history: {e}")
    # PCR 口径
    pcr = next((i for i in payload["indicators"] if i["id"] == "pcr_3of4"), None)
    if pcr:
        meta = pcr.get("meta") or {}
        lines.append(
            f"pcr value={pcr.get('value')} thr={pcr.get('threshold')} "
            f"available={meta.get('available')} missing={meta.get('missing')} rule={meta.get('rule')}"
        )
        if "可得" in (pcr.get("threshold") or "") or "3/4" in (pcr.get("threshold") or ""):
            lines.append("PASS pcr 口径可读")
        else:
            lines.append("WARN pcr threshold 未写清可得/3/4")
        # 不要假装有缺失腿
        for m in meta.get("missing") or []:
            if m in (meta.get("pcr") or {}):
                ok = False
                lines.append(f"FAIL pcr missing leg {m} still in series")
    # history last dates
    try:
        h = json.loads(hist_path.read_text(encoding="utf-8"))
        for key in ("csi1000_kline", "im_basis", "star50", "large_small_ratio"):
            arr = h.get(key) or []
            last = arr[-1]["d"] if arr else None
            lines.append(f"history.{key} n={len(arr)} last={last}")
            if last and last > asof:
                ok = False
                lines.append(f"FAIL {key} last {last} > asOf {asof}")
        kl = h.get("csi1000_kline") or []
        if kl and kl[-1].get("d") == asof:
            lastk = kl[-1]
            prevk = kl[-2] if len(kl) >= 2 else {}
            from live_overlay import is_placeholder_ohlc
            if is_placeholder_ohlc(
                float(lastk["o"]), float(lastk["h"]), float(lastk["l"]), float(lastk["c"]),
                lastk.get("v"), prevk.get("v"), prevk.get("c"),
            ):
                ok = False
                lines.append(
                    f"FAIL kline {asof} 为占位K（昨收当开/昨量当量） "
                    f"o/h/l/c {lastk.get('o')}/{lastk.get('h')}/{lastk.get('l')}/{lastk.get('c')} v={lastk.get('v')}"
                )
            else:
                lines.append(
                    f"PASS kline {asof} 全价OHLC "
                    f"o/h/l/c {lastk.get('o')}/{lastk.get('h')}/{lastk.get('l')}/{lastk.get('c')} v={lastk.get('v')} "
                    f"vol_vs_prev={round(float(lastk['v'])/float(prevk['v']),2) if prevk.get('v') else None}"
                )
    except Exception as e:
        lines.append(f"WARN history: {e}")
    # 融资 / PCR / 加息：防再发。过期或错值必须失败，不得写成 T+1 预期内 PASS。
    import refresh_guards as guards
    cal = []
    try:
        h0 = json.loads(hist_path.read_text(encoding="utf-8"))
        cal = [x.get("d") for x in (h0.get("csi1000_kline") or []) if x.get("d")]
        cal += [x.get("d") for x in (h0.get("margin_balance") or []) if x.get("d")]
    except Exception:
        pass
    cal = list(dict.fromkeys([*cal, asof]))
    m = next((i for i in payload.get("indicators") or [] if i.get("id") == "margin_balance"), None)
    if m:
        md = (m.get("meta") or {}).get("date") or None
        mok, mlines = guards.validate_margin(md, asof, cal)
        lines.extend(mlines)
        if not mok:
            ok = False
    pcr_ind = next((i for i in payload.get("indicators") or [] if i.get("id") == "pcr_3of4"), None)
    if pcr_ind:
        pm = pcr_ind.get("meta") or {}
        pok, plines = guards.validate_pcr(pm.get("pcr"), pm.get("cffex_contracts"), asof, pm.get("sources"))
        lines.extend(plines)
        if not pok:
            ok = False
    try:
        eh2 = json.loads(extra_path.read_text(encoding="utf-8")) if extra_path and Path(extra_path).exists() else {}
    except Exception:
        eh2 = {}
    hike_ind = next((i for i in payload.get("indicators") or [] if i.get("id") == "hike_prob"), None)
    hiked, hlines = guards.validate_hike_history(eh2.get("hike_prob"), None if not hike_ind else hike_ind.get("value"))
    lines.extend(hlines)
    if not hiked:
        ok = False

    lines.append(f"triggered {payload.get('triggered_count')}/{payload.get('total')}")
    lines.append("RESULT " + ("pass" if ok else "pass_with_warnings_or_fail"))
    return ok, lines


def main():
    import live_overlay as lo
    lo.reset_session()
    print("刷新大A抄底红线数据…", now_iso())
    live = lo.fetch_live()
    print(f"asOf={live['as_of']} sina_im={live.get('im')} indices={ {k:v.get('last') for k,v in live['indices'].items()} }")
    inds = [
        fetch_csi1000_vix(),
        fetch_margin(),
        fetch_im_basis(),
        fetch_three_yin(),
        fetch_vol_pattern(),
        fetch_large_small_ratio(),
        fetch_hike_prob(),
        fetch_im_level(),
        fetch_star50(),
        fetch_jiuquan(),
        safe(fetch_pcr, default=indicator(
            "pcr_3of4",
            "PCR 3/4",
            None,
            "可得目标腿中≥3/4极端(阈值PCR≥1.0)；缺腿=unknown不虚增",
            "unknown",
            note="PCR 接口暂不可用或已更名，本轮跳过该指标，不中断刷新。",
            source="pcr_unavailable",
        ), label="pcr"),
        fetch_tech(),
    ]
    try:
        import auto_extra
        auto_extra.run(inds)
    except Exception as e:
        print("[warn] auto_extra:", e)
    triggered = sum(1 for i in inds if i["status"] == "triggered")
    payload = {
        "generated_at": now_iso(),
        "as_of": live["as_of"],
        "timezone": "Asia/Shanghai",
        "triggered_count": triggered,
        "total": 12,
        "indicators": inds,
        "correction": {
            "triggered": bool(lo.CORRECTION_LOG),
            "log": list(lo.CORRECTION_LOG),
        },
        "strategy": {
            "summary": "按触发项数分四档：0–5 信号较少、6–8 信号增多、9 信号较强、10–12 信号高度集中。项数多为信号集中，不代表一定见底。",
            "bands": [
                {"min": 0, "max": 5, "label": "信号较少", "advice": "0–5 项触发，信号较少"},
                {"min": 6, "max": 8, "label": "信号增多", "advice": "6–8 项触发，信号增多"},
                {"min": 9, "max": 9, "label": "信号较强", "advice": "9 项触发，信号较强"},
                {"min": 10, "max": 12, "label": "信号高度集中", "advice": "10–12 项触发，信号高度集中"},
            ],
        },
        "disclaimer": "仅供学习研究，不构成投资建议；市场有风险",
    }
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 整体判断：先把上一次快照存为 prev_latest.json，再基于当前数据生成 verdict
    prev = None
    if DATA_PATH.exists():
        try:
            prev = json.loads(DATA_PATH.read_text(encoding="utf-8"))
            prev.pop("verdict", None)
            (DATA_PATH.parent / "prev_latest.json").write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print("[warn] prev_latest:", e)
    try:
        import verdict
        payload["verdict"] = verdict.build_verdict(payload, prev)
    except Exception as e:
        traceback.print_exc()
        print("[warn] verdict:", e)
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    dash = Path(__file__).resolve().parents[2] / "data" / "bottom.json"
    if dash.parent.exists():
        dash.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已同步 {dash}")
    print(f"已写入 {DATA_PATH}  触发 {triggered}/12  asOf={payload.get('as_of')}")
    for i in inds:
        print(f"  [{i['status']:10}] {i['name']}: {i['value']}")
    fetch_history(inds)
    # 同步 history / extra_history 到 data-dashboard
    extra_src = ROOT / "data" / "extra_history.json"
    for name in ("history.json", "extra_history.json"):
        src = ROOT / "data" / name
        dst = Path(__file__).resolve().parents[2] / "data" / name
        if src.exists() and dst.parent.exists():
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"已同步 {dst}")
    try:
        import build_dashboard
        build_dashboard.build()
    except Exception as e:
        print("[warn] build_dashboard:", e)
    # score_history
    try:
        import subprocess
        subprocess.run(
            [sys.executable, str(ROOT / "build_score_history.py")],
            check=False,
        )
        score_src = ROOT / "data" / "score_history.json"
        score_dst = Path(__file__).resolve().parents[2] / "data" / "score_history.json"
        if score_src.exists() and score_dst.parent.exists():
            score_dst.write_text(score_src.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"已同步 {score_dst}")
    except Exception as e:
        print("[warn] score_history:", e)
    ok, vlines = _validate(payload, ROOT / "data" / "history.json", extra_src)
    print("==== 校验 ====")
    for ln in vlines:
        print(ln)
    (ROOT / "data" / "last_validate.txt").write_text("\n".join(vlines) + "\n", encoding="utf-8")
    # 同步 payload 目录（不推 GitHub）
    # Keep a local payload copy for inspection; never rewrite dashboard HTML.
    payload_dir = ROOT / "data" / "payload"
    payload_dir.mkdir(parents=True, exist_ok=True)
    mapping = {
        "bottom.json": dash if dash.exists() else DATA_PATH,
        "history.json": Path(__file__).resolve().parents[2] / "data" / "history.json",
        "extra_history.json": Path(__file__).resolve().parents[2] / "data" / "extra_history.json",
        "score_history.json": Path(__file__).resolve().parents[2] / "data" / "score_history.json",
    }
    for name, src in mapping.items():
        if src.exists():
            (payload_dir / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"已同步 payload {name}")


if __name__ == "__main__":
    main()
