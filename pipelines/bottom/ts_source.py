"""Tushare 优先数据源；失败返回 None，由调用方走 akshare/sina 备份。不在 import 时发起请求。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import pandas as pd

_TUSHARE = Path(__file__).resolve().parents[1] / "tushare"
if str(_TUSHARE) not in sys.path:
    sys.path.insert(0, str(_TUSHARE))


def _call(api: str, **kwargs) -> Optional[Any]:
    try:
        import fallback as fb  # type: ignore

        return fb.call(api, **kwargs)
    except Exception as e:
        print(f"[bottom/ts] helper error: {type(e).__name__}: {e}", flush=True)
        return None


def ok(df) -> bool:
    try:
        return df is not None and hasattr(df, "empty") and (not df.empty)
    except Exception:
        return False


def index_daily(ts_code: str, start_date: str | None = None, end_date: str | None = None, limit: int | None = None):
    kw: dict = {"ts_code": ts_code}
    if start_date:
        kw["start_date"] = start_date
    if end_date:
        kw["end_date"] = end_date
    df = _call("index_daily", **kw)
    if not ok(df):
        return None
    out = df.copy()
    out["trade_date"] = out["trade_date"].astype(str)
    out = out.sort_values("trade_date")
    if limit:
        out = out.tail(limit)
    # akshare-compat columns
    out["date"] = pd.to_datetime(out["trade_date"])
    for c in ("open", "high", "low", "close", "vol", "amount"):
        if c not in out.columns:
            out[c] = 0.0
    out["volume"] = out["vol"]
    return out.reset_index(drop=True)


def fund_daily(ts_code: str, start_date: str | None = None, end_date: str | None = None, limit: int | None = None):
    kw: dict = {"ts_code": ts_code}
    if start_date:
        kw["start_date"] = start_date
    if end_date:
        kw["end_date"] = end_date
    df = _call("fund_daily", **kw)
    if not ok(df):
        return None
    out = df.copy()
    out["trade_date"] = out["trade_date"].astype(str)
    out = out.sort_values("trade_date")
    if limit:
        out = out.tail(limit)
    out["date"] = pd.to_datetime(out["trade_date"])
    return out.reset_index(drop=True)


def margin_rzye_wan_yi(trade_date: str | None = None):
    """返回 (date_str, 万亿) 或 None。优先单日 margin；否则取最近有数据日。"""
    from datetime import datetime, timedelta

    dates = []
    if trade_date:
        dates = [trade_date]
    else:
        # 最近 10 个自然日试探（不依赖 trade_cal，避免额外请求）
        today = datetime.now()
        dates = [(today - timedelta(days=i)).strftime("%Y%m%d") for i in range(0, 12)]

    for d in dates:
        df = _call("margin", trade_date=d)
        if not ok(df):
            continue
        # columns typically: trade_date, exchange_id, rzye, rqye, ...
        if "rzye" not in df.columns:
            continue
        total = float(pd.to_numeric(df["rzye"], errors="coerce").fillna(0).sum())
        if total <= 0:
            continue
        return d, total / 1e12
    return None


def fut_daily_last(ts_code: str = "IM.CFX", start_date: str | None = None, end_date: str | None = None):
    """IM 等主力/连续合约日线；成功返回 DataFrame，含 trade_date/close。"""
    kw: dict = {"ts_code": ts_code}
    if start_date:
        kw["start_date"] = start_date
    if end_date:
        kw["end_date"] = end_date
    df = _call("fut_daily", **kw)
    if not ok(df):
        # 常见备选代码
        for alt in ("IMFL.CFX", "IMF.CFX"):
            if alt == ts_code:
                continue
            kw["ts_code"] = alt
            df = _call("fut_daily", **kw)
            if ok(df):
                break
    if not ok(df):
        return None
    out = df.copy()
    out["trade_date"] = out["trade_date"].astype(str)
    out = out.sort_values("trade_date")
    return out.reset_index(drop=True)


def opt_try_pcr():
    """权限够时试 opt_*；不够则 None（调用方走 sina）。"""
    # 轻量探测：不强制拉全量；若 sticky fail 会立即 None
    df = _call("opt_basic", exchange="CFFEX", fields="ts_code,name,call_put")
    if not ok(df):
        return None
    return df
