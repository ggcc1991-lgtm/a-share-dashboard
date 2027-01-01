"""新浪实时纠偏：交易日盘中/收盘后用 sina hq 覆盖日线滞后；周末/盘前 live 绑 asOf。

禁止用昨收现货配今日期货算贴水。由 refresh_data / auto_extra 共用。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

TZ = ZoneInfo("Asia/Shanghai")
HEADERS_SINA = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (compatible; AShareBottomDash/1.0)",
}

# symbol(sh…) → sina list code
INDEX_SINA = {
    "sh000852": "s_sh000852",  # 中证1000
    "sh000688": "s_sh000688",  # 科创50
    "sh000300": "s_sh000300",  # 沪深300
    "sh000905": "s_sh000905",  # 中证500
}
# 全价行情代码（开高低量）；s_ 简况只有最新价，不能用来补 K 线
INDEX_SINA_FULL = {
    "sh000852": "sh000852",
    "sh000688": "sh000688",
    "sh000300": "sh000300",
    "sh000905": "sh000905",
}
# 新浪/腾讯指数成交量单位为手，历史日线按股存，需 ×100（与既有官方 K 线一致）
INDEX_VOL_LOT = 100

# mutable session cache + correction log for one refresh run
_CACHE: dict[str, Any] = {}
CORRECTION_LOG: list[str] = []


def reset_session() -> None:
    _CACHE.clear()
    CORRECTION_LOG.clear()


def now_sh() -> datetime:
    return datetime.now(TZ)


def sina_hq(symbols: list[str]) -> dict[str, list[str]]:
    url = "https://hq.sinajs.cn/list=" + ",".join(symbols)
    r = requests.get(url, timeout=15, headers=HEADERS_SINA)
    r.encoding = "gbk"
    out: dict[str, list[str]] = {}
    for line in r.text.split(";"):
        m = re.search(r'hq_str_([^=]+)="([^"]*)"', line)
        if m and m.group(2):
            out[m.group(1)] = m.group(2).split(",")
    return out


def _parse_im(parts: list[str] | None) -> dict[str, Any] | None:
    if not parts or len(parts) < 38:
        return None
    try:
        last = float(parts[3])
        high = float(parts[1]) if parts[1] else last
        low = float(parts[2]) if parts[2] else last
        open_ = float(parts[0]) if parts[0] else last
        d = parts[36].strip()
        t = parts[37].strip()
        if not re.match(r"\d{4}-\d{2}-\d{2}$", d):
            return None
        return {"last": last, "open": open_, "high": high, "low": low, "date": d, "time": t}
    except (TypeError, ValueError):
        return None


def _parse_s_index(parts: list[str] | None) -> dict[str, Any] | None:
    if not parts or len(parts) < 4:
        return None
    try:
        px = float(parts[1])
        chg_pct = float(parts[3]) if parts[3] not in ("",) else 0.0
        return {"last": px, "chg_pct": chg_pct, "name": parts[0]}
    except (TypeError, ValueError):
        return None


def _parse_sina_full_index(parts: list[str] | None) -> dict[str, Any] | None:
    """新浪指数全价：name,open,prev,last,high,low,_,_,volume,amount,...,date,time。"""
    if not parts or len(parts) < 32:
        return None
    try:
        open_ = float(parts[1])
        prev = float(parts[2])
        last = float(parts[3])
        high = float(parts[4])
        low = float(parts[5])
        vol = float(parts[8] or 0) * INDEX_VOL_LOT
        amount = float(parts[9] or 0)
        d = (parts[30] or "").strip()
        tm = (parts[31] or "").strip()
        if not re.match(r"\d{4}-\d{2}-\d{2}$", d):
            return None
        if last <= 0 or high <= 0 or low <= 0 or open_ <= 0:
            return None
        return {
            "open": open_, "prev": prev, "last": last, "high": high, "low": low,
            "volume": vol, "amount": amount, "date": d, "time": tm, "source": "sina",
        }
    except (TypeError, ValueError, IndexError):
        return None


def _parse_tencent_index(raw_line: str) -> dict[str, Any] | None:
    """腾讯 qt.gtimg.cn 指数全价。字段：3最新 4昨收 5开 6量(手) 33高 34低；时间 30 为 YYYYMMDDHHMMSS。"""
    m = re.search(r'="([^"]*)"', raw_line.replace("\n", " "))
    if not m:
        # already just the payload
        payload = raw_line
    else:
        payload = m.group(1)
    p = payload.split("~")
    if len(p) < 35:
        return None
    try:
        last = float(p[3])
        prev = float(p[4])
        open_ = float(p[5])
        vol = float(p[6] or 0) * INDEX_VOL_LOT
        high = float(p[33])
        low = float(p[34])
        dt = (p[30] or "").strip()
        d = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) >= 8 and dt[:8].isdigit() else ""
        tm = f"{dt[8:10]}:{dt[10:12]}:{dt[12:14]}" if len(dt) >= 14 else ""
        if not re.match(r"\d{4}-\d{2}-\d{2}$", d):
            return None
        if last <= 0 or high <= 0 or low <= 0 or open_ <= 0:
            return None
        return {
            "open": open_, "prev": prev, "last": last, "high": high, "low": low,
            "volume": vol, "amount": None, "date": d, "time": tm, "source": "tencent",
        }
    except (TypeError, ValueError, IndexError):
        return None


def _ohlc_agree(a: dict, b: dict, price_tol: float = 0.02, vol_tol: float = 100) -> bool:
    if a.get("date") != b.get("date"):
        return False
    for k in ("open", "high", "low", "last"):
        if abs(float(a[k]) - float(b[k])) > price_tol:
            return False
    if abs(float(a["volume"]) - float(b["volume"])) > vol_tol:
        return False
    return True


def is_placeholder_ohlc(
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: float | None = None,
    prev_volume: float | None = None,
    prev_close: float | None = None,
) -> bool:
    """识别「昨收当开、现价当收、昨量当量」的占位 K，避免把开在最低/收在最高的真阳线误判。"""
    yang = abs(open_ - low) < 1e-6 and abs(close - high) < 1e-6
    yin = abs(open_ - high) < 1e-6 and abs(close - low) < 1e-6
    vol_copy = prev_volume is not None and volume is not None and abs(float(volume) - float(prev_volume)) < 1
    open_is_prev = prev_close is not None and abs(float(open_) - float(prev_close)) < 0.5
    two_price = len({round(float(open_), 2), round(float(high), 2), round(float(low), 2), round(float(close), 2)}) <= 2
    # 量沿用昨日，且开盘贴昨收或 OHLC 只有两个价位（占位特征）
    return bool(vol_copy and (open_is_prev or two_price or yang or yin))


def fetch_index_ohlc(symbol: str) -> dict[str, Any] | None:
    """新浪全价为主、腾讯交叉校验，返回当日开高低收量。简况 s_ 不够，必须用全价代码。"""
    cache_key = f"ohlc:{symbol}"
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    full = INDEX_SINA_FULL.get(symbol)
    if not full:
        return None
    sina = tencent = None
    try:
        hq = sina_hq([full])
        sina = _parse_sina_full_index(hq.get(full))
    except Exception as e:
        print(f"[warn] sina full ohlc {symbol}: {type(e).__name__}: {e}")
    try:
        r = requests.get(
            f"https://qt.gtimg.cn/q={full}",
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0 (compatible; AShareBottomDash/1.0)"},
        )
        r.encoding = "gbk"
        tencent = _parse_tencent_index(r.text)
    except Exception as e:
        print(f"[warn] tencent ohlc {symbol}: {type(e).__name__}: {e}")
    chosen = None
    src = ""
    if sina and tencent and _ohlc_agree(sina, tencent):
        chosen = dict(sina)
        chosen["source"] = "sina+tencent"
        src = "sina/tencent全价"
    elif sina:
        chosen = dict(sina)
        src = "sina全价"
        if tencent:
            print(f"[warn] ohlc {symbol}: sina/tencent disagree sina={sina} tencent={tencent}")
    elif tencent:
        chosen = dict(tencent)
        src = "tencent全价"
    if chosen:
        chosen["source_label"] = src
        _CACHE[cache_key] = chosen
        print(
            f"[ohlc] {symbol} {src} {chosen['date']} o={chosen['open']} h={chosen['high']} "
            f"l={chosen['low']} c={chosen['last']} v={chosen['volume']} @{chosen.get('time')}"
        )
    return chosen


def fetch_live() -> dict[str, Any]:
    """拉新浪指数 + IM 连续；带 as_of（交易日绑定）。"""
    if "live" in _CACHE:
        return _CACHE["live"]
    syms = list(INDEX_SINA.values()) + ["nf_IM0"]
    hq = sina_hq(syms)
    indices: dict[str, dict[str, Any]] = {}
    for sh, code in INDEX_SINA.items():
        p = _parse_s_index(hq.get(code))
        if p:
            indices[sh] = p
    im = _parse_im(hq.get("nf_IM0"))
    as_of = resolve_as_of(im_date=(im or {}).get("date"))
    # bind index quotes to as_of (sina s_ index has no date field)
    for sh in indices:
        indices[sh]["as_of"] = as_of
    live = {
        "as_of": as_of,
        "indices": indices,
        "im": im,
        "fetched_at": now_sh().isoformat(timespec="seconds"),
        "hq_raw_keys": list(hq.keys()),
    }
    _CACHE["live"] = live
    return live


def resolve_as_of(im_date: str | None = None) -> str:
    """周末/盘前：live 绑上一交易日；盘中/收盘后：绑当日（以 IM 行情日为准）。"""
    now = now_sh()
    if im_date and re.match(r"\d{4}-\d{2}-\d{2}$", im_date):
        # IM 行情日是最可靠的「上一/本交易日」锚
        return im_date
    d = now.date()
    # 周末 → 回退到周五
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    # 工作日 00:00–09:14：仍视为上一交易日（日线尚未开盘）
    if now.weekday() < 5 and (now.hour, now.minute) < (9, 15):
        d = d - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return d.isoformat()


def as_of() -> str:
    return fetch_live()["as_of"]


def live_index_px(symbol: str) -> float | None:
    live = fetch_live()
    info = live["indices"].get(symbol)
    return None if not info else float(info["last"])


def live_im() -> dict[str, Any] | None:
    return fetch_live().get("im")


def _ensure_date_col(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    if "date" not in d.columns and "trade_date" in d.columns:
        d["date"] = d["trade_date"]
    d["date"] = pd.to_datetime(d["date"])
    return d


def overlay_index_daily(
    df: pd.DataFrame | None,
    symbol: str,
    *,
    as_of_date: str | None = None,
) -> tuple[pd.DataFrame | None, bool, str]:
    """若日线 last date < asOf（或同日需刷新），用新浪最新价覆盖/追加。

    返回 (df, corrected, note)。
    """
    if df is None or len(df) == 0:
        return df, False, ""
    live = fetch_live()
    asof = as_of_date or live["as_of"]
    px_info = live["indices"].get(symbol)
    if not px_info:
        return df, False, ""
    px = float(px_info["last"])
    d = _ensure_date_col(df)
    last = d["date"].iloc[-1].strftime("%Y-%m-%d")
    note = ""
    corrected = False
    ohlc = fetch_index_ohlc(symbol)
    full = None
    if ohlc and ohlc.get("date") == asof:
        full = ohlc

    def _apply_full(idx_or_new: str, prev_row):
        row = {
            "date": pd.Timestamp(asof),
            "open": round(float(full["open"]), 4),
            "high": round(float(full["high"]), 4),
            "low": round(float(full["low"]), 4),
            "close": round(float(full["last"]), 4),
            "volume": float(full["volume"]),
        }
        for c in d.columns:
            if c not in row:
                row[c] = prev_row[c] if c in prev_row.index else None
        return row

    if last < asof:
        prev = d.iloc[-1]
        if full:
            row = _apply_full("new", prev)
            src = full.get("source_label") or "全价"
            note = (
                f"纠偏:日线停在{last}，{src}追加{asof} "
                f"o/h/l/c {row['open']:.2f}/{row['high']:.2f}/{row['low']:.2f}/{row['close']:.2f} v={row['volume']:.0f}"
            )
        else:
            # 全价不可用才退回占位，并明确记入日志，避免被当成官方 K 线
            chg = float(px_info.get("chg_pct") or 0.0)
            prev_close = px / (1 + chg / 100.0) if chg != -100 else float(prev["close"])
            row = {
                "date": pd.Timestamp(asof),
                "open": round(prev_close, 4),
                "high": round(max(prev_close, px), 4),
                "low": round(min(prev_close, px), 4),
                "close": round(px, 4),
                "volume": float(prev["volume"]) if "volume" in d.columns else 0.0,
            }
            for c in d.columns:
                if c not in row:
                    row[c] = prev[c] if c in prev.index else None
            note = (
                f"纠偏:日线停在{last}，sina仅最新价{px:.2f}，全价OHLC不可用，"
                f"{asof}暂用占位开高低/昨量（不得当作官方K线）"
            )
            print(f"[warn] {symbol} {note}")
        d = pd.concat([d, pd.DataFrame([row])], ignore_index=True)
        corrected = True
        CORRECTION_LOG.append(f"{symbol} {note}")
    elif last == asof:
        cur = d.iloc[-1]
        prev_v = float(d.iloc[-2]["volume"]) if len(d) >= 2 and "volume" in d.columns else None
        cur_o, cur_h, cur_l, cur_c = float(cur["open"]), float(cur["high"]), float(cur["low"]), float(cur["close"])
        cur_v = float(cur["volume"]) if "volume" in d.columns else None
        prev_c = float(d.iloc[-2]["close"]) if len(d) >= 2 else None
        need = is_placeholder_ohlc(cur_o, cur_h, cur_l, cur_c, cur_v, prev_v, prev_c)
        if full and (need or abs(cur_c - float(full["last"])) > max(0.01, abs(full["last"]) * 1e-6)
                     or (cur_v is not None and abs(cur_v - float(full["volume"])) > 1)):
            row = _apply_full("upd", cur)
            idx = d.index[-1]
            for k, val in row.items():
                if k in d.columns:
                    d.loc[idx, k] = val
            src = full.get("source_label") or "全价"
            note = (
                f"纠偏:同日{asof}用{src}覆盖占位/旧K "
                f"o/h/l/c {row['open']:.2f}/{row['high']:.2f}/{row['low']:.2f}/{row['close']:.2f} v={row['volume']:.0f}"
            )
            corrected = True
            CORRECTION_LOG.append(f"{symbol} {note}")
        elif not full:
            old = float(d.iloc[-1]["close"])
            if abs(old - px) > max(0.01, abs(px) * 1e-6):
                idx = d.index[-1]
                d.loc[idx, "close"] = round(px, 4)
                if "high" in d.columns:
                    d.loc[idx, "high"] = round(max(float(d.loc[idx, "high"]), px), 4)
                if "low" in d.columns:
                    d.loc[idx, "low"] = round(min(float(d.loc[idx, "low"]), px), 4)
                corrected = True
                note = f"纠偏:同日刷新{asof} close {old:.2f}→{px:.2f}（无全价OHLC，未改正开/量）"
                CORRECTION_LOG.append(f"{symbol} {note}")
    return d, corrected, note


def align_spot_fut_for_basis(
    spot: float | None,
    spot_date: str | None,
    fut: float | None,
    fut_date: str | None,
) -> tuple[float | None, float | None, str, bool]:
    """贴水专用：现货日必须 ≥ 期货日且不得用昨收配今日。返回 (spot, fut, note, corrected)。"""
    live = fetch_live()
    asof = live["as_of"]
    corrected = False
    notes: list[str] = []

    # 期货优先 sina IM（与 asOf 同日）
    im = live.get("im")
    if im:
        if fut is None or not fut_date or fut_date < asof or fut_date != asof:
            if fut is not None and fut_date and fut_date != asof:
                notes.append(f"期货日{fut_date}≠asOf{asof}，改用sina IM")
            fut = float(im["last"])
            fut_date = im["date"]
            corrected = True
        elif fut_date == asof:
            # 同日也可刷新
            if abs(float(fut) - float(im["last"])) > 0.05:
                notes.append(f"期货刷新{fut}→{im['last']}")
                fut = float(im["last"])
                corrected = True

    # 现货：必须与 asOf/期货日对齐
    live_spot = live["indices"].get("sh000852")
    need_spot = (
        spot is None
        or not spot_date
        or spot_date < asof
        or (fut_date and spot_date < fut_date)
        or (fut_date and spot_date != fut_date)
    )
    if need_spot and live_spot:
        old = spot
        old_d = spot_date
        spot = float(live_spot["last"])
        spot_date = asof
        corrected = True
        notes.append(
            f"现货日线{old_d or '?'}({old})与期货/asOf错配，改用sina {asof}={spot:.2f}"
        )

    # 最终硬门禁：仍错配则拒绝计算
    if spot is None or fut is None:
        return None, None, "；".join(notes) or "缺现货或期货", corrected
    if spot_date and fut_date and spot_date != fut_date:
        CORRECTION_LOG.append(
            f"im_basis BLOCKED: spot_date={spot_date} fut_date={fut_date} asOf={asof}"
        )
        return None, None, f"跨日错配未消除(spot {spot_date} vs fut {fut_date})", True
    if spot_date and spot_date < asof:
        CORRECTION_LOG.append(
            f"im_basis BLOCKED: spot_date {spot_date} < asOf {asof}"
        )
        return None, None, f"现货日{spot_date}<asOf{asof}，禁止配期货", True

    note = "；".join(notes)
    if corrected:
        CORRECTION_LOG.append(f"im_basis {note}")
    return float(spot), float(fut), note, corrected
