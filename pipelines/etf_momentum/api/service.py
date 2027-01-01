from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from io import BytesIO
import json
import math
import time
import urllib.request
from typing import Any

import akshare as ak
import pandas as pd

from api.db import get_connection, init_db
from api.etf_pool import ETF_POOL
from api.metrics import calc_slope_momentum_from_closes
from api.realtime_service import get_realtime_dashboard_context, is_market_session_time

# --- Tushare 优先（失败粘性回退 akshare 东财/新浪）---
import sys as _sys
_TUSHARE_ROOT = Path(__file__).resolve().parents[2] / "tushare"
if str(_TUSHARE_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_TUSHARE_ROOT))

def _ts_call(api_name: str, **kwargs):
    try:
        import fallback as _ts_fb  # type: ignore
        return _ts_fb.call(api_name, **kwargs)
    except Exception as exc:
        print(f"[momentum] tushare helper unavailable: {exc}", flush=True)
        return None

def _ts_df_ok(df) -> bool:
    try:
        return df is not None and hasattr(df, "empty") and (not df.empty)
    except Exception:
        return False

TRADE_CALENDAR_SYNC_DAYS = 1080
AVAILABLE_TRADE_DATE_LIMIT = 480
SEARCH_ENTRY_GROUP_NAME = "临时搜索"
SLOPE_LOOKBACK_DAYS = 20
_TRADE_CALENDAR_REFRESHED_DATES: set[str] = set()
_AKSHARE_REQUEST_GAP_SECONDS = 0.25
_SYNC_BATCH_SIZE = 8
_SYNC_BATCH_GAP_SECONDS = 1.0
# 东财 hist 在 box 上常断连：失败后粘性跳过，优先新浪
_EM_STICKY_DEAD = str(__import__("os").environ.get("ETF_SKIP_EM", "")).strip().lower() in ("1", "true", "yes")
_EM_STICKY_LOGGED = False

def _mark_em_dead(reason: str = "") -> None:
    global _EM_STICKY_DEAD, _EM_STICKY_LOGGED
    _EM_STICKY_DEAD = True
    if not _EM_STICKY_LOGGED:
        print(f"[momentum] eastmoney hist sticky-skip: {reason or 'unreachable'}", flush=True)
        _EM_STICKY_LOGGED = True


def _today_str() -> str:
    return datetime.now().strftime("%Y%m%d")

def _date_to_api(date_str: str) -> str:
    return date_str.replace("-", "")

def _date_to_ui(date_str: str) -> str:
    return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

def _shift_date(date_str: str, days: int) -> str:
    return (datetime.strptime(date_str, "%Y%m%d") + timedelta(days=days)).strftime("%Y%m%d")

def _normalize_etf_code(code: str) -> str:
    clean_code = code.strip()
    if not clean_code.isdigit() or len(clean_code) != 6:
        raise ValueError("请输入6位ETF代码")
    return clean_code

def _parse_percent_value(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "--":
        return None
    text = text.replace("%", "").replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None

def _build_full_code_from_ts_code(ts_code: str) -> tuple[str, str]:
    if ts_code.endswith(".SH"):
        return ts_code.replace(".SH", ".XSHG"), "XSHG"
    if ts_code.endswith(".SZ"):
        return ts_code.replace(".SZ", ".XSHE"), "XSHE"
    raise ValueError(f"无法识别交易所代码: {ts_code}")

def _upsert_etf_items(items: list[dict[str, Any]]) -> None:
    with get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO etf_pool (code, name, ts_code, full_code, group_name, market, is_visible, entry_type)
            VALUES (:code, :name, :ts_code, :full_code, :group_name, :market, :is_visible, :entry_type)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                ts_code = excluded.ts_code,
                full_code = excluded.full_code,
                group_name = excluded.group_name,
                market = excluded.market,
                is_visible = excluded.is_visible,
                entry_type = excluded.entry_type
            """,
            items,
        )

def _upsert_etf_pool() -> None:
    visible_items = [{**item, "is_visible": 1, "entry_type": "default"} for item in ETF_POOL]
    _upsert_etf_items(visible_items)

def _get_visible_etf_items() -> list[dict[str, Any]]:
    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT code, name, ts_code, full_code, group_name, market, is_visible, entry_type
            FROM etf_pool
            WHERE is_visible = 1
            ORDER BY code ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]

def _get_etf_item(code: str) -> dict[str, Any] | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT code, name, ts_code, full_code, group_name, market, is_visible, entry_type
            FROM etf_pool
            WHERE code = ?
            """,
            (code,),
        ).fetchone()
    return dict(row) if row else None

def _market_prefix(code: str) -> str:
    return "sh" if code.startswith(("5", "6", "9")) else "sz"


def _ts_code_from_code(code: str) -> str:
    return f"{code}.SH" if code.startswith(("5", "6", "9")) else f"{code}.SZ"


def _lookup_etf_name(code: str) -> str | None:
    """Best-effort name lookup; East Money spot may be rate-limited."""
    try:
        spot = ak.fund_etf_spot_em()
        if spot is not None and not spot.empty and "代码" in spot.columns and "名称" in spot.columns:
            matched = spot[spot["代码"].astype(str).str.zfill(6) == code]
            if not matched.empty:
                return str(matched.iloc[0]["名称"])
    except Exception:
        pass
    return None


def _fetch_remote_etf_item(code: str) -> dict[str, Any]:
    normalized_code = _normalize_etf_code(code)
    end_date = _today_str()
    start_date = _shift_date(end_date, -30)
    frame = _fetch_etf_daily_frame(normalized_code, start_date=start_date, end_date=end_date)
    if frame.empty:
        raise RuntimeError(f"未找到 ETF 代码 {normalized_code} 对应的行情数据")

    ts_code = _ts_code_from_code(normalized_code)
    full_code, market = _build_full_code_from_ts_code(ts_code)
    name = _lookup_etf_name(normalized_code) or f"ETF{normalized_code}"
    return {
        "code": normalized_code,
        "name": name,
        "ts_code": ts_code,
        "full_code": full_code,
        "group_name": SEARCH_ENTRY_GROUP_NAME,
        "market": market,
        "is_visible": 0,
        "entry_type": "searched",
    }


def _resolve_etf_item(code: str) -> dict[str, Any]:
    normalized_code = _normalize_etf_code(code)
    existing_item = _get_etf_item(normalized_code)
    if existing_item:
        return existing_item

    remote_item = _fetch_remote_etf_item(normalized_code)
    _upsert_etf_items([remote_item])
    return remote_item


def _sync_trade_calendar(start_date: str, end_date: str) -> list[str]:
    open_dates: list[str] = []

    # 1) Tushare trade_cal 优先
    ts_cal = _ts_call(
        "trade_cal",
        exchange="SSE",
        start_date=start_date,
        end_date=end_date,
        is_open="1",
    )
    if _ts_df_ok(ts_cal):
        col = "cal_date" if "cal_date" in ts_cal.columns else "trade_date"
        open_dates = sorted({str(x) for x in ts_cal[col].astype(str).tolist() if str(x).isdigit() and len(str(x)) == 8})
        print(f"[momentum] trade_cal via tushare: {len(open_dates)} days", flush=True)

    # 2) 回退新浪日历
    # akshare>=1.20.45 将 tool_trade_date_hist_sina 更名为 calendar_trade_date_hist_sina
    if not open_dates:
        try:
            _cal_fn = getattr(ak, "tool_trade_date_hist_sina")
        except AttributeError:
            _cal_fn = None
        if _cal_fn is None:
            try:
                _cal_fn = getattr(ak, "calendar_trade_date_hist_sina")
            except AttributeError:
                _cal_fn = None
        if _cal_fn is None:
            raise RuntimeError("akshare 缺少交易日历接口")
        calendar = _cal_fn()
        if calendar is None or calendar.empty:
            raise RuntimeError("未获取到交易日历")
        dates = pd.to_datetime(calendar["trade_date"], errors="coerce").dropna()
        start_ts = pd.to_datetime(start_date)
        end_ts = pd.to_datetime(end_date)
        dates = dates[(dates >= start_ts) & (dates <= end_ts)]
        open_dates = sorted(dates.dt.strftime("%Y%m%d").tolist())
        print(f"[momentum] trade_cal via sina fallback: {len(open_dates)} days", flush=True)

    if not open_dates:
        raise RuntimeError("未获取到交易日历")

    rows = [{"cal_date": d, "is_open": 1} for d in open_dates]
    with get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO trade_calendar (trade_date, is_open)
            VALUES (:cal_date, :is_open)
            ON CONFLICT(trade_date) DO UPDATE SET is_open = excluded.is_open
            """,
            rows,
        )
    return open_dates


def _normalize_em_hist(frame: pd.DataFrame) -> pd.DataFrame:
    renamed = frame.rename(
        columns={
            "日期": "trade_date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "vol",
            "成交额": "amount",
            "涨跌幅": "pct_chg",
            "涨跌额": "change",
        }
    ).copy()
    renamed["trade_date"] = pd.to_datetime(renamed["trade_date"], errors="coerce").dt.strftime("%Y%m%d")
    renamed["pre_close"] = renamed["close"].astype(float) - renamed["change"].astype(float)
    return renamed


def _normalize_sina_hist(frame: pd.DataFrame, start_date: str, end_date: str) -> pd.DataFrame:
    renamed = frame.rename(
        columns={
            "date": "trade_date",
            "volume": "vol",
        }
    ).copy()
    renamed["trade_date"] = pd.to_datetime(renamed["trade_date"], errors="coerce").dt.strftime("%Y%m%d")
    renamed = renamed[(renamed["trade_date"] >= start_date) & (renamed["trade_date"] <= end_date)].copy()
    if renamed.empty:
        return renamed
    renamed = renamed.sort_values("trade_date").reset_index(drop=True)
    renamed["close"] = renamed["close"].astype(float)
    renamed["pre_close"] = renamed["close"].shift(1)
    renamed["change"] = renamed["close"] - renamed["pre_close"]
    renamed["pct_chg"] = renamed["change"] / renamed["pre_close"] * 100.0
    renamed.loc[renamed["pre_close"].isna(), ["pre_close", "change", "pct_chg"]] = 0.0
    return renamed



def _fetch_sina_kline_direct(code: str, start_date: str, end_date: str) -> pd.DataFrame:
    """新浪 CN_MarketData.getKLineData（比 ak.fund_etf_hist_sina 更新更及时）。"""
    symbol = f"{_market_prefix(code)}{code}"
    # datalen ≈ 窗口日历日 * 0.8，封顶 800
    try:
        span = max(5, (datetime.strptime(end_date, "%Y%m%d") - datetime.strptime(start_date, "%Y%m%d")).days + 1)
    except Exception:
        span = 120
    datalen = min(800, max(30, int(span * 0.9) + 5))
    url = (
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={datalen}"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.sina.com.cn/",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        raw = resp.read().decode("utf-8", "replace").strip()
    if not raw or raw[0] not in "[{":
        return pd.DataFrame()
    rows = json.loads(raw)
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows)
    # day,open,high,low,close,volume
    renamed = frame.rename(columns={"day": "trade_date", "volume": "vol"}).copy()
    renamed["trade_date"] = pd.to_datetime(renamed["trade_date"], errors="coerce").dt.strftime("%Y%m%d")
    for col in ("open", "high", "low", "close", "vol"):
        if col in renamed.columns:
            renamed[col] = pd.to_numeric(renamed[col], errors="coerce")
    renamed = renamed[(renamed["trade_date"] >= start_date) & (renamed["trade_date"] <= end_date)].copy()
    if renamed.empty:
        return renamed
    renamed = renamed.sort_values("trade_date").reset_index(drop=True)
    renamed["pre_close"] = renamed["close"].shift(1)
    renamed["change"] = renamed["close"] - renamed["pre_close"]
    renamed["pct_chg"] = renamed["change"] / renamed["pre_close"] * 100.0
    renamed["amount"] = 0.0
    renamed.loc[renamed["pre_close"].isna(), ["pre_close", "change", "pct_chg"]] = 0.0
    return renamed


def _fetch_etf_daily_frame(code: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Tushare fund_daily 软优先；失败回退 新浪 → 东财(可粘性跳过)。"""
    last_error: Exception | None = None

    ts_code = _ts_code_from_code(code)
    ts_df = _ts_call(
        "fund_daily",
        ts_code=ts_code,
        start_date=start_date,
        end_date=end_date,
    )
    if _ts_df_ok(ts_df):
        work = ts_df.copy()
        if "trade_date" in work.columns:
            work["trade_date"] = work["trade_date"].astype(str)
            for field in ("open", "high", "low", "close", "pre_close", "vol", "amount", "pct_chg"):
                if field not in work.columns:
                    work[field] = 0.0
            if "change" not in work.columns:
                work["change"] = pd.to_numeric(work["close"], errors="coerce") - pd.to_numeric(
                    work["pre_close"], errors="coerce"
                )
            return work.sort_values("trade_date").reset_index(drop=True)

    # 新浪直连 K 线优先（含当日；akshare hist_sina 常慢半拍）
    try:
        time.sleep(_AKSHARE_REQUEST_GAP_SECONDS)
        direct = _fetch_sina_kline_direct(code, start_date, end_date)
        if direct is not None and not direct.empty:
            last = str(direct["trade_date"].iloc[-1])
            if last >= end_date or last >= start_date:
                return direct
    except Exception as exc:
        last_error = exc

    # akshare 新浪历史（覆盖更长）
    try:
        time.sleep(_AKSHARE_REQUEST_GAP_SECONDS)
        sina = ak.fund_etf_hist_sina(symbol=f"{_market_prefix(code)}{code}")
        if sina is not None and not sina.empty:
            out = _normalize_sina_hist(sina, start_date=start_date, end_date=end_date)
            if out is not None and not out.empty:
                return out
    except Exception as exc:
        last_error = exc

    # East Money qfq（可选；失败粘性跳过）
    if not _EM_STICKY_DEAD:
        try:
            time.sleep(_AKSHARE_REQUEST_GAP_SECONDS)
            raw = ak.fund_etf_hist_em(
                symbol=code,
                period="daily",
                start_date=start_date,
                end_date=end_date,
                adjust="qfq",
            )
            if raw is not None and not raw.empty:
                return _normalize_em_hist(raw)
        except Exception as exc:
            last_error = exc
            _mark_em_dead(str(exc)[:160])

    if last_error is not None:
        raise RuntimeError(f"拉取 ETF {code} 日线失败: {last_error}") from last_error
    return pd.DataFrame()


def _build_fund_records(frame: pd.DataFrame, item: dict[str, Any]) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []

    work = frame.sort_values("trade_date", ascending=True).reset_index(drop=True).copy()
    for field in ("open", "high", "low", "close", "pre_close", "change", "pct_chg", "vol", "amount"):
        if field not in work.columns:
            work[field] = 0.0
        work[field] = pd.to_numeric(work[field], errors="coerce").fillna(0.0)

    return [
        {
            "trade_date": str(row["trade_date"]),
            "code": item["code"],
            "ts_code": item["ts_code"],
            "full_code": item["full_code"],
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "pre_close": float(row["pre_close"]),
            "change": float(row["change"]),
            "pct_chg": float(row["pct_chg"]),
            "adj_factor": 1.0,
            "vol": float(row["vol"]),
            "amount": float(row["amount"]),
        }
        for row in work.to_dict("records")
        if row.get("trade_date") and float(row["close"]) > 0
    ]


def _upsert_fund_records(connection, records: list[dict[str, Any]]) -> None:
    connection.executemany(
        """
        INSERT INTO etf_daily_bar (
            trade_date, code, ts_code, full_code, open, high, low, close, pre_close, change, pct_chg, adj_factor, vol, amount
        )
        VALUES (
            :trade_date, :code, :ts_code, :full_code, :open, :high, :low, :close, :pre_close, :change, :pct_chg, :adj_factor, :vol, :amount
        )
        ON CONFLICT(trade_date, code) DO UPDATE SET
            ts_code = excluded.ts_code,
            full_code = excluded.full_code,
            open = excluded.open,
            high = excluded.high,
            low = excluded.low,
            close = excluded.close,
            pre_close = excluded.pre_close,
            change = excluded.change,
            pct_chg = excluded.pct_chg,
            adj_factor = excluded.adj_factor,
            vol = excluded.vol,
            amount = excluded.amount
        """,
        records,
    )


def _etf_has_trade_date(code: str, trade_date_api: str) -> bool:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT 1
            FROM etf_daily_bar
            WHERE code = ? AND trade_date = ?
            LIMIT 1
            """,
            (code, trade_date_api),
        ).fetchone()
    return row is not None


def _sync_one_etf_daily(item: dict[str, Any], start_date: str, end_date: str) -> int:
    frame = _fetch_etf_daily_frame(item["code"], start_date=start_date, end_date=end_date)
    records = _build_fund_records(frame, item)
    if not records:
        raise RuntimeError(f"ETF {item['code']} 缺少日线数据")

    with get_connection() as connection:
        _upsert_fund_records(connection, records)
        latest_trade_date = max(record["trade_date"] for record in records)
        connection.execute(
            """
            INSERT INTO etf_adjustment_state (code, qfq_base_factor, latest_trade_date, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                qfq_base_factor = excluded.qfq_base_factor,
                latest_trade_date = excluded.latest_trade_date,
                updated_at = excluded.updated_at
            """,
            (
                item["code"],
                1.0,
                latest_trade_date,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
    return len(records)


def _sync_fund_daily(start_date: str, end_date: str, items: list[dict[str, Any]] | None = None) -> tuple[int, list[str]]:
    """Batch sync with per-ETF commit and gaps to reduce public-source rate limits."""
    total_rows = 0
    failed_codes: list[str] = []
    sync_items = items if items is not None else _get_visible_etf_items()

    pending = [item for item in sync_items if not _etf_has_trade_date(item["code"], end_date)]
    skipped = len(sync_items) - len(pending)

    for batch_start in range(0, len(pending), _SYNC_BATCH_SIZE):
        batch = pending[batch_start : batch_start + _SYNC_BATCH_SIZE]
        for item in batch:
            try:
                total_rows += _sync_one_etf_daily(item, start_date=start_date, end_date=end_date)
            except Exception:
                failed_codes.append(item["code"])
        if batch_start + _SYNC_BATCH_SIZE < len(pending):
            time.sleep(_SYNC_BATCH_GAP_SECONDS)

    if skipped:
        # Keep behavior transparent in job logs via caller message; no raise.
        pass

    return total_rows, failed_codes


def _insert_job_log(job_name: str, status: str, duration_ms: int, message: str) -> None:
    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO etl_job_log (job_name, run_time, status, duration_ms, message)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_name, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), status, duration_ms, message),
        )

def _get_open_trade_dates_before(selected_trade_api: str, limit: int) -> list[str]:
    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date
            FROM trade_calendar
            WHERE is_open = 1 AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            (selected_trade_api, limit),
        ).fetchall()
    return [row["trade_date"] for row in reversed(rows)]

def _is_trade_date_cached(selected_trade_date: str, codes: list[str] | None = None) -> bool:
    selected_trade_api = _date_to_api(selected_trade_date)
    open_dates = _get_open_trade_dates_before(selected_trade_api, 49)
    if len(open_dates) < 49:
        return False

    target_codes = codes if codes is not None else [item["code"] for item in _get_visible_etf_items()]
    if not target_codes:
        return False

    placeholders = ",".join("?" for _ in target_codes)
    params: list[Any] = [open_dates[0], selected_trade_api, *target_codes]
    with get_connection() as connection:
        row = connection.execute(
            f"""
            SELECT COUNT(*) AS row_count
            FROM etf_daily_bar
            WHERE trade_date BETWEEN ? AND ?
              AND code IN ({placeholders})
            """,
            params,
        ).fetchone()

    expected_rows = len(open_dates) * len(target_codes)
    return int(row["row_count"]) >= expected_rows

def ensure_trade_date_data(trade_date: str) -> dict[str, Any]:
    init_db()
    _upsert_etf_pool()

    selected_trade_api = _date_to_api(trade_date)
    visible_codes = [item["code"] for item in _get_visible_etf_items()]
    if _is_trade_date_cached(trade_date, codes=visible_codes):
        return {
            "trade_date": trade_date,
            "cache_hit": True,
            "written_rows": 0,
            "duration_ms": 0,
        }

    started = time.perf_counter()
    calendar_start = _shift_date(selected_trade_api, -420)
    open_dates = _sync_trade_calendar(start_date=calendar_start, end_date=selected_trade_api)
    open_dates = [date for date in open_dates if date <= selected_trade_api]
    if len(open_dates) < 49:
        raise RuntimeError("所选交易日前可用交易日不足 49 个，无法计算 20 日斜率动量")

    data_start = open_dates[-80] if len(open_dates) >= 80 else open_dates[0]
    total_rows, failed_codes = _sync_fund_daily(start_date=data_start, end_date=selected_trade_api)
    duration_ms = int((time.perf_counter() - started) * 1000)
    message = f"补齐 {trade_date} 所需数据，写入 {total_rows} 条日线数据"
    if failed_codes:
        message += f"，失败代码 {','.join(failed_codes)}"
    _insert_job_log("ensure_trade_date_data", "success", duration_ms, message)
    return {
        "trade_date": trade_date,
        "cache_hit": False,
        "written_rows": total_rows,
        "failed_codes": failed_codes,
        "duration_ms": duration_ms,
    }

def get_trade_date_status(trade_date: str) -> dict[str, Any]:
    init_db()
    visible_codes = [item["code"] for item in _get_visible_etf_items()]
    return {
        "trade_date": trade_date,
        "ready": _is_trade_date_cached(trade_date, codes=visible_codes),
    }

def get_etf_status(code: str, trade_date: str | None = None) -> dict[str, Any]:
    init_db()
    normalized_code = _normalize_etf_code(code)
    available_trade_dates = _get_display_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    selected_trade_date = _resolve_selected_trade_date(trade_date, available_trade_dates)
    item = _get_etf_item(normalized_code)
    return {
        "code": normalized_code,
        "trade_date": selected_trade_date,
        "exists": item is not None,
        "ready": _is_trade_date_cached(selected_trade_date, codes=[normalized_code]) if item is not None else False,
    }

def ensure_etf_data(code: str, trade_date: str | None = None) -> dict[str, Any]:
    init_db()
    _upsert_etf_pool()

    normalized_code = _normalize_etf_code(code)
    available_trade_dates = _get_display_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    selected_trade_date = _resolve_selected_trade_date(trade_date, available_trade_dates)
    item = _resolve_etf_item(normalized_code)
    if _is_trade_date_cached(selected_trade_date, codes=[normalized_code]):
        return {
            "code": normalized_code,
            "trade_date": selected_trade_date,
            "cache_hit": True,
            "written_rows": 0,
            "duration_ms": 0,
        }

    started = time.perf_counter()
    selected_trade_api = _date_to_api(selected_trade_date)
    calendar_start = _shift_date(selected_trade_api, -420)
    open_dates = _sync_trade_calendar(start_date=calendar_start, end_date=selected_trade_api)
    open_dates = [date for date in open_dates if date <= selected_trade_api]
    if len(open_dates) < 49:
        raise RuntimeError("所选交易日前可用交易日不足 49 个，无法计算 20 日斜率动量")

    data_start = open_dates[-80] if len(open_dates) >= 80 else open_dates[0]
    total_rows, failed_codes = _sync_fund_daily(start_date=data_start, end_date=selected_trade_api, items=[item])
    duration_ms = int((time.perf_counter() - started) * 1000)
    message = f"补齐 ETF {normalized_code} 在 {selected_trade_date} 所需数据，写入 {total_rows} 条日线数据"
    if failed_codes:
        message += f"，失败代码 {','.join(failed_codes)}"
    _insert_job_log("ensure_etf_data", "success", duration_ms, message)
    return {
        "code": normalized_code,
        "trade_date": selected_trade_date,
        "cache_hit": False,
        "written_rows": total_rows,
        "failed_codes": failed_codes,
        "duration_ms": duration_ms,
    }

def sync_dashboard_data() -> dict[str, Any]:
    init_db()
    _upsert_etf_pool()

    started = time.perf_counter()
    end_date = _today_str()
    start_date = (datetime.now() - timedelta(days=TRADE_CALENDAR_SYNC_DAYS)).strftime("%Y%m%d")

    try:
        open_dates = _sync_trade_calendar(start_date=start_date, end_date=end_date)
        if len(open_dates) < 49:
            raise RuntimeError("交易日数量不足，无法生成 20 日斜率动量矩阵")

        latest_trade_date = open_dates[-1]
        latest_ui = _date_to_ui(latest_trade_date)
        if _is_trade_date_cached(latest_ui):
            duration_ms = int((time.perf_counter() - started) * 1000)
            message = f"最新交易日 {latest_ui} 数据已就绪，跳过日线拉取"
            _insert_job_log("sync_dashboard_data", "success", duration_ms, message)
            return {
                "latest_trade_date": latest_ui,
                "matrix_start_date": _date_to_ui(open_dates[-30]),
                "written_rows": 0,
                "failed_codes": [],
                "duration_ms": duration_ms,
                "cache_hit": True,
            }

        matrix_start = open_dates[-30]
        data_start = open_dates[-80] if len(open_dates) >= 80 else open_dates[0]
        total_rows, failed_codes = _sync_fund_daily(start_date=data_start, end_date=open_dates[-1])
        duration_ms = int((time.perf_counter() - started) * 1000)
        message = f"同步完成，写入 {total_rows} 条日线数据（分批 {_SYNC_BATCH_SIZE}/批）"
        if failed_codes:
            message += f"，失败代码 {','.join(failed_codes)}"
        _insert_job_log("sync_dashboard_data", "success", duration_ms, message)
        return {
            "latest_trade_date": _date_to_ui(open_dates[-1]),
            "matrix_start_date": _date_to_ui(matrix_start),
            "written_rows": total_rows,
            "failed_codes": failed_codes,
            "duration_ms": duration_ms,
        }
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        _insert_job_log("sync_dashboard_data", "error", duration_ms, str(exc))
        raise

def _get_available_trade_dates(limit: int = 240) -> list[str]:
    _ensure_trade_calendar_date(_today_str())
    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date
            FROM trade_calendar
            WHERE is_open = 1
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_date_to_ui(row["trade_date"]) for row in rows]

def _get_latest_official_trade_date() -> str | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT MAX(trade_date) AS latest_trade_date
            FROM etf_daily_bar
            """
        ).fetchone()
    if row is None or row["latest_trade_date"] is None:
        return None
    return _date_to_ui(row["latest_trade_date"])

def _ensure_trade_calendar_date(trade_date_api: str) -> None:
    if trade_date_api in _TRADE_CALENDAR_REFRESHED_DATES:
        return

    with get_connection() as connection:
        existing = connection.execute(
            "SELECT trade_date FROM trade_calendar WHERE trade_date = ?",
            (trade_date_api,),
        ).fetchone()
    if existing is not None:
        _TRADE_CALENDAR_REFRESHED_DATES.add(trade_date_api)
        return

    try:
        _sync_trade_calendar(start_date=trade_date_api, end_date=trade_date_api)
    except Exception:
        return
    _TRADE_CALENDAR_REFRESHED_DATES.add(trade_date_api)

def _should_show_sync_today_button(available_trade_dates: list[str] | None = None) -> bool:
    raw_available_trade_dates = available_trade_dates or _get_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    if is_market_session_time():
        return False
    if not raw_available_trade_dates:
        return False

    today_trade_date = _date_to_ui(_today_str())
    if today_trade_date not in raw_available_trade_dates:
        return False

    latest_official_trade_date = _get_latest_official_trade_date()
    if latest_official_trade_date is None:
        return True

    return latest_official_trade_date < today_trade_date

def _should_hide_today_trade_date(available_trade_dates: list[str]) -> bool:
    if is_market_session_time():
        return False
    if not available_trade_dates:
        return False

    today_trade_date = _date_to_ui(_today_str())
    if today_trade_date not in available_trade_dates:
        return False

    latest_official_trade_date = _get_latest_official_trade_date()
    if latest_official_trade_date is None:
        return True

    return latest_official_trade_date < today_trade_date

def _get_display_available_trade_dates(limit: int = AVAILABLE_TRADE_DATE_LIMIT) -> list[str]:
    available_trade_dates = _get_available_trade_dates(limit)
    if _should_hide_today_trade_date(available_trade_dates):
        return available_trade_dates[1:]
    return available_trade_dates

def _resolve_selected_trade_date(
    trade_date: str | None,
    available_trade_dates: list[str] | None = None,
) -> str:
    candidate_trade_dates = available_trade_dates or _get_display_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    if not candidate_trade_dates:
        raise RuntimeError("本地数据库暂无 ETF 数据，请先执行同步")
    return trade_date if trade_date in candidate_trade_dates else candidate_trade_dates[0]

def get_latest_job() -> dict[str, Any]:
    init_db()
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT job_name, run_time, status, duration_ms, message
            FROM etl_job_log
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

    if row is None:
        return {"job_name": "sync_dashboard_data", "status": "idle", "run_time": None, "duration_ms": 0, "message": "尚未执行同步"}

    return dict(row)


def _compute_pool_ranks(rows: list[dict[str, Any]]) -> None:
    """对全池（过滤前）每个交易日按 20 日斜率动量降序计算名次与 P1–P10 档位。

    名次 rank=1 表示当日动量最强；档位 tier 由 rank 在横截面中等分为 10 档，
    最强动量归入 P10、最弱归入 P1，与策略口径一致。排名必须在分组/关键词过滤之前完成，
    保证名次反映全市场位置（过滤只在展示层生效）。单只检索或样本不足(n<2)时置 null。
    """
    if not rows:
        return

    all_dates: set[str] = set()
    for row in rows:
        all_dates.update(row.get("dailyMatrix", {}).keys())

    for trade_date in sorted(all_dates):
        entries = [
            (row, row["dailyMatrix"].get(trade_date))
            for row in rows
            if isinstance(row.get("dailyMatrix", {}).get(trade_date), (int, float))
            and math.isfinite(row["dailyMatrix"][trade_date])
        ]
        n = len(entries)
        for row in rows:
            row.setdefault("dailyRank", {})[trade_date] = None
            row.setdefault("dailyTier", {})[trade_date] = None
        if n < 2:
            continue
        entries.sort(key=lambda item: (-item[1], item[0]["fullCode"]))
        for idx, (row, _value) in enumerate(entries):
            rank = idx + 1
            tier_index = 10 - min(9, (rank - 1) * 10 // n)
            row["dailyRank"][trade_date] = rank
            row["dailyTier"][trade_date] = f"P{tier_index}"


def build_dashboard_payload(
    trade_date: str | None = None,
    group_name: str | None = None,
    keyword: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    init_db()
    raw_available_trade_dates = _get_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    available_trade_dates = _get_display_available_trade_dates(AVAILABLE_TRADE_DATE_LIMIT)
    if not raw_available_trade_dates or not available_trade_dates:
        raise RuntimeError("本地数据库暂无 ETF 数据，请先执行同步")

    explicit_trade_date = trade_date is not None
    selected_trade_date = trade_date if trade_date in available_trade_dates else available_trade_dates[0]
    selected_trade_api = _date_to_api(selected_trade_date)
    intraday_trade_date = _date_to_ui(_today_str())

    selected_code = _normalize_etf_code(code) if code else None

    with get_connection() as connection:
        display_window_rows = connection.execute(
            """
            SELECT trade_date
            FROM trade_calendar
            WHERE is_open = 1 AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 30
            """,
            (selected_trade_api,),
        ).fetchall()
        trade_dates = [_date_to_ui(row["trade_date"]) for row in reversed(display_window_rows)]
        if len(trade_dates) < 30:
            raise RuntimeError("交易日窗口不足 30 个，无法生成看板")

        slope_window_rows = connection.execute(
            """
            SELECT trade_date
            FROM trade_calendar
            WHERE is_open = 1 AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 49
            """,
            (selected_trade_api,),
        ).fetchall()
        slope_trade_dates = [_date_to_ui(row["trade_date"]) for row in reversed(slope_window_rows)]
        if len(slope_trade_dates) < 49:
            raise RuntimeError("交易日窗口不足 49 个，无法计算 20 日斜率动量")

        if selected_code:
            bars = connection.execute(
                """
                SELECT
                    p.name,
                    p.code,
                    p.full_code,
                    p.group_name,
                    p.market,
                    b.trade_date,
                    b.close
                FROM etf_pool p
                LEFT JOIN etf_daily_bar b
                    ON p.code = b.code
                    AND b.trade_date BETWEEN ? AND ?
                WHERE p.code = ?
                ORDER BY p.code ASC, b.trade_date ASC
                """,
                (_date_to_api(slope_trade_dates[0]), selected_trade_api, selected_code),
            ).fetchall()
        else:
            bars = connection.execute(
                """
                SELECT
                    p.name,
                    p.code,
                    p.full_code,
                    p.group_name,
                    p.market,
                    b.trade_date,
                    b.close
                FROM etf_pool p
                LEFT JOIN etf_daily_bar b
                    ON p.code = b.code
                    AND b.trade_date BETWEEN ? AND ?
                WHERE p.is_visible = 1
                ORDER BY p.code ASC, b.trade_date ASC
                """,
                (_date_to_api(slope_trade_dates[0]), selected_trade_api),
            ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for row in bars:
        code = row["code"]
        if code not in grouped:
            grouped[code] = {
                "name": row["name"],
                "code": row["code"],
                "fullCode": row["full_code"],
                "group": row["group_name"],
                "market": row["market"],
                "latestClose": None,
                "dailyMatrix": {date: None for date in trade_dates},
                "closeMap": {},
                "status": "success",
                "latestPriceSource": "official",
                "latestPriceTime": None,
            }

        if row["trade_date"]:
            ui_trade_date = _date_to_ui(row["trade_date"])
            grouped[code]["closeMap"][ui_trade_date] = float(row["close"])
            if ui_trade_date == selected_trade_date:
                grouped[code]["latestClose"] = float(row["close"])

    realtime_snapshot_map, realtime_status = get_realtime_dashboard_context(
        list(grouped.keys()),
        selected_trade_date,
        explicit_trade_date,
    )
    display_trade_dates = trade_dates
    payload_trade_date = selected_trade_date
    if realtime_status["active"] and trade_dates:
        if trade_dates[-1] == intraday_trade_date:
            display_trade_dates = trade_dates
        else:
            display_trade_dates = [*trade_dates[1:], intraday_trade_date]
        payload_trade_date = intraday_trade_date

    rows: list[dict[str, Any]] = []
    for item in grouped.values():
        ordered_closes = [item["closeMap"].get(trade_date_item) for trade_date_item in slope_trade_dates]
        for end_index in range(19, len(slope_trade_dates)):
            metric_trade_date = slope_trade_dates[end_index]
            if metric_trade_date not in item["dailyMatrix"]:
                continue

            window_closes = ordered_closes[end_index - 19 : end_index + 1]
            if any(close is None for close in window_closes):
                item["dailyMatrix"][metric_trade_date] = None
                continue

            item["dailyMatrix"][metric_trade_date] = calc_slope_momentum_from_closes(window_closes)  # type: ignore[arg-type]

        if realtime_status["active"] and trade_dates:
            if trade_dates[-1] != intraday_trade_date:
                item["dailyMatrix"].pop(trade_dates[0], None)
            item["dailyMatrix"][intraday_trade_date] = None
            realtime_snapshot = realtime_snapshot_map.get(item["code"])
            if realtime_snapshot is not None:
                history_closes = [close for trade_date_item, close in zip(slope_trade_dates, ordered_closes) if trade_date_item < intraday_trade_date]
                realtime_window_closes = history_closes[-19:] + [realtime_snapshot.last_price]
                if len(realtime_window_closes) == 20 and all(close is not None for close in realtime_window_closes):
                    item["dailyMatrix"][intraday_trade_date] = calc_slope_momentum_from_closes(realtime_window_closes)  # type: ignore[arg-type]
                item["latestClose"] = realtime_snapshot.last_price
                item["latestPriceSource"] = "realtime"
                item["latestPriceTime"] = realtime_snapshot.quote_time

        item.pop("closeMap", None)
        if item["latestClose"] is None:
            item["status"] = "missing"
            item["latestClose"] = 0.0
        rows.append(item)

    _compute_pool_ranks(rows)
    pool_size = len(rows)

    if selected_code and not rows:
        raise RuntimeError(f"未找到 ETF 代码 {selected_code} 对应的数据，请先执行补数")

    if group_name and group_name != "全部":
        rows = [row for row in rows if row["group"] == group_name]

    if keyword:
        clean_keyword = keyword.strip()
        if clean_keyword:
            rows = [
                row
                for row in rows
                if clean_keyword in row["name"] or clean_keyword in row["code"] or clean_keyword in row["fullCode"]
            ]

    updated_at = get_latest_job()["run_time"]
    latest_official_trade_date = _get_latest_official_trade_date()
    return {
        "tradeDate": payload_trade_date,
        "tradeDates": display_trade_dates,
        "availableTradeDates": available_trade_dates,
        "latestOfficialTradeDate": latest_official_trade_date,
        "showSyncTodayButton": _should_show_sync_today_button(raw_available_trade_dates),
        "updatedAt": updated_at,
        "metricName": "20日斜率动量",
        "selectedCode": selected_code,
        "realtime": realtime_status,
        "poolSize": pool_size,
        "rows": rows,
    }

def build_export_file(
    trade_date: str | None = None,
    group_name: str | None = None,
    keyword: str | None = None,
    code: str | None = None,
) -> tuple[str, BytesIO]:
    payload = build_dashboard_payload(trade_date=trade_date, group_name=group_name, keyword=keyword, code=code)
    rows = []
    for row in payload["rows"]:
        export_row: dict[str, Any] = {
            "名称": row["name"],
            "代码": row["code"],
            "聚宽代码": row["fullCode"],
        }
        for trade_date_item in payload["tradeDates"]:
            export_row[trade_date_item] = row["dailyMatrix"][trade_date_item]
        export_row["名次"] = row.get("dailyRank", {}).get(payload["tradeDate"])
        export_row["档位"] = row.get("dailyTier", {}).get(payload["tradeDate"])
        rows.append(export_row)

    frame = pd.DataFrame(rows)
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        frame.to_excel(writer, index=False, sheet_name="ETF主看板")
    buffer.seek(0)
    file_name = f"ETF主流看板_{payload['tradeDate']}.xlsx"
    return file_name, buffer


def export_momentum_json(trade_date: str | None = None) -> Path:
    """将看板快照写成主站可读的 momentum.json，并同步到 data-dashboard。"""
    import json
    from datetime import datetime as _dt

    payload = build_dashboard_payload(trade_date=trade_date)
    td = payload["tradeDate"]
    recent = payload["tradeDates"][-10:]
    ranking = []
    heat = []
    for row in payload["rows"]:
        mom = row["dailyMatrix"].get(td)
        ranking.append(
            {
                "code": row["code"],
                "name": row["name"],
                "group": row["group"],
                "close": row["latestClose"],
                "momentum": None if mom is None else round(float(mom), 6),
                "rank": row.get("dailyRank", {}).get(td),
                "tier": row.get("dailyTier", {}).get(td),
            }
        )
        series = []
        for d in recent:
            m = row["dailyMatrix"].get(d)
            series.append(
                {
                    "date": d,
                    "momentum": None if m is None else round(float(m), 6),
                    "rank": row.get("dailyRank", {}).get(d),
                }
            )
        heat.append({"code": row["code"], "series": series})
    ranking.sort(key=lambda x: (x["rank"] is None, x["rank"] or 9999))
    out = {
        "schemaVersion": 1,
        "metric": payload["metricName"],
        "metricKey": "slope_momentum_20",
        "tradeDate": td,
        "updatedAt": payload.get("updatedAt") or _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
        "poolSize": payload["poolSize"],
        "refresh": {
            "cadence": "每个交易日盘后 1 次",
            "targetTime": "约 16:30–23:00（收盘数据齐后）",
            "note": "无新交易日可不重推；盘中实时不进此 JSON；数据源 tushare软→sina→em可选",
        },
        "ranking": ranking,
        "heat": heat,
        "recentDates": recent,
    }
    exports_dir = Path(__file__).resolve().parent.parent / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    dest1 = exports_dir / "momentum.json"
    dest1.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    dest2 = Path(__file__).resolve().parents[3] / "momentum" / "data" / "momentum.json"
    if dest2.parent.exists():
        dest2.write_text(dest1.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"[momentum] exported {dest1} (+ data-dashboard sync)", flush=True)
    return dest1
