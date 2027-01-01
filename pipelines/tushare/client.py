"""Tushare Pro client — token from .env, fast mirror as default base URL."""
from __future__ import annotations

import os
from pathlib import Path

import tushare as ts
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent
load_dotenv(_ROOT / ".env")

TOKEN = os.environ.get("TUSHARE_TOKEN", "").strip()
HTTP_URL = os.environ.get("TUSHARE_HTTP_URL", "https://datahubco.com/api/tushare")


def get_pro():
    if not TOKEN:
        raise RuntimeError("TUSHARE_TOKEN unset")
    pro = ts.pro_api(TOKEN)
    pro._DataApi__http_url = HTTP_URL
    return pro


if __name__ == "__main__":
    pro = get_pro()
    df = pro.daily(ts_code="000001.SZ", trade_date="20260930")
    print(df)
