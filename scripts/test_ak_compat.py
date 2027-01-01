#!/usr/bin/env python3
"""Unit tests for akshare rename compatibility helpers."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipelines" / "bottom"))

import ak_compat  # noqa: E402


class RenamingAk:
    def __getattr__(self, name: str):
        mapping = {
            "index_zh_daily_sina": lambda symbol: {"symbol": symbol, "api": "new_index"},
            "option_cffex_hs300_realtime_sina": lambda symbol: {"symbol": symbol, "api": "new_spot"},
            "option_cffex_hs300_list_sina": lambda: {"沪深300指数": ["io2701"]},
            "calendar_trade_date_hist_sina": lambda: {"trade_date": ["2026-12-31"]},
        }
        if name in mapping:
            return mapping[name]
        raise AttributeError(f"{name} renamed")


class LegacyAk:
    def stock_zh_index_daily(self, symbol):
        return {"symbol": symbol, "api": "old_index"}

    def option_cffex_hs300_spot_sina(self, symbol):
        return {"symbol": symbol, "api": "old_spot"}

    def option_cffex_hs300_list_sina(self):
        return ["io2701"]

    def tool_trade_date_hist_sina(self):
        return {"trade_date": ["2026-12-31"]}


class Frame:
    columns = ["品种", "合约"]

    def __getitem__(self, key):
        if key != "合约":
            raise KeyError(key)
        return self

    def astype(self, _typ):
        return self

    def tolist(self):
        return ["io2701", "io2703"]


def main() -> int:
    new = RenamingAk()
    old = LegacyAk()
    checks = []

    checks.append(ak_compat.index_daily(new, "sh000300")["api"] == "new_index")
    checks.append(ak_compat.index_daily(old, "sh000300")["api"] == "old_index")
    checks.append(ak_compat.cffex_option_spot(new, "hs300")(symbol="io2701")["api"] == "new_spot")
    checks.append(ak_compat.cffex_option_spot(old, "hs300")(symbol="io2701")["api"] == "old_spot")
    checks.append(ak_compat.cffex_option_spot(RenamingAk(), "zz1000") is None)
    checks.append(ak_compat.listed_contracts({"沪深300指数": ["io2701"]}, "沪深300指数") == ["io2701"])
    checks.append(ak_compat.listed_contracts(["io2701"], "沪深300指数") == ["io2701"])
    checks.append(ak_compat.listed_contracts(Frame(), "沪深300指数") == ["io2701", "io2703"])
    checks.append(ak_compat.trade_calendar(new)["trade_date"] == ["2026-12-31"])
    checks.append(ak_compat.trade_calendar(old)["trade_date"] == ["2026-12-31"])

    ok = all(checks)
    print({"ok": ok, "passed": sum(checks), "total": len(checks)})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
