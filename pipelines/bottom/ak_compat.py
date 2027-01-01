"""Resolve akshare APIs across the 1.20 rename.

akshare.__getattr__ raises AttributeError for removed names, so lookups must
catch that instead of relying on getattr(..., None) at call sites that forget
the default. Both old and new names are accepted.
"""
from __future__ import annotations

from typing import Any, Callable


def ak_fn(ak: Any, *names: str) -> Callable | None:
    for name in names:
        try:
            fn = getattr(ak, name)
        except AttributeError:
            continue
        if callable(fn):
            return fn
    return None


def index_daily(ak: Any, symbol: str):
    fn = ak_fn(ak, "stock_zh_index_daily", "index_zh_daily_sina")
    if fn is None:
        raise AttributeError("akshare index daily API missing (stock_zh_index_daily / index_zh_daily_sina)")
    return fn(symbol=symbol)


def cffex_option_list(ak: Any, kind: str):
    names = {
        "hs300": ("option_cffex_hs300_list_sina",),
        "zz1000": ("option_cffex_zz1000_list_sina",),
        "sz50": ("option_cffex_sz50_list_sina",),
    }[kind]
    fn = ak_fn(ak, *names)
    if fn is None:
        raise AttributeError(f"akshare CFFEX option list API missing for {kind}")
    return fn()


def cffex_option_spot(ak: Any, kind: str) -> Callable | None:
    names = {
        "hs300": ("option_cffex_hs300_spot_sina", "option_cffex_hs300_realtime_sina"),
        "zz1000": ("option_cffex_zz1000_spot_sina", "option_cffex_zz1000_realtime_sina"),
        "sz50": ("option_cffex_sz50_spot_sina", "option_cffex_sz50_realtime_sina"),
    }[kind]
    return ak_fn(ak, *names)


def cffex_option_list_fn(ak: Any, kind: str) -> Callable | None:
    names = {
        "hs300": ("option_cffex_hs300_list_sina",),
        "zz1000": ("option_cffex_zz1000_list_sina",),
        "sz50": ("option_cffex_sz50_list_sina",),
    }[kind]
    return ak_fn(ak, *names)


def listed_contracts(raw: Any, list_key: str) -> list[str]:
    """Normalize list_sina results from dict/list (old) or DataFrame (1.21+)."""
    listed = None
    if isinstance(raw, dict):
        listed = raw.get(list_key) or next((v for v in raw.values() if isinstance(v, (list, tuple))), None)
    elif isinstance(raw, (list, tuple)):
        listed = raw
    elif hasattr(raw, "columns"):
        cols = [str(c) for c in raw.columns]
        if "合约" in cols:
            listed = raw["合约"].astype(str).tolist()
        elif list_key in cols:
            listed = raw[list_key].astype(str).tolist()
        elif len(cols):
            listed = raw.iloc[:, -1].astype(str).tolist()
    return [str(x).strip() for x in (listed or []) if str(x).strip()]


def trade_calendar(ak: Any):
    fn = ak_fn(ak, "tool_trade_date_hist_sina", "calendar_trade_date_hist_sina")
    if fn is None:
        raise AttributeError("akshare trade calendar API missing")
    return fn()
