"""抄底刷新防再发校验：融资数据日过期、PCR 过期合约/冻结三腿、加息历史累加。

纯函数，供 refresh_data / auto_extra 与单元测试共用。不改评分阈值或触发规则。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

MAX_MARGIN_LAG_TRADING_DAYS = 2  # 落后超过 2 个交易日必须失败（T+1 通常为 1）

# 未传合约时 akshare 默认的已到期合约，以及线上长期假「1/4 极端」三腿常量
EXPIRED_CFFEX_DEFAULTS = frozenset({"io2204", "mo2208", "ho2303"})
FROZEN_CFFEX_PCR = {"沪深300": 0.674, "中证1000": 1.036, "上证50": 0.347}


def _iso(d) -> str:
    if d is None:
        return ""
    if hasattr(d, "strftime"):
        return d.strftime("%Y-%m-%d")
    s = str(d).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def trading_days_lag(data_date: str | None, as_of: str | None, calendar: list[str] | None = None) -> int | None:
    """数据日落后 as_of 的交易日数：区间 (data_date, as_of] 内的交易日个数。

    同一天为 0；上一交易日为 1。calendar 缺省时用工作日近似。
    无法解析日期时返回 None。
    """
    dd, aa = _iso(data_date), _iso(as_of)
    if not dd or not aa or len(dd) < 10 or len(aa) < 10:
        return None
    if dd > aa:
        return 0
    if dd == aa:
        return 0
    cal = sorted({_iso(x) for x in (calendar or []) if _iso(x)})
    if cal:
        cal_set = set(cal) | {aa}
        return len([d for d in cal_set if dd < d <= aa])
    # 无日历时用工作日近似，避免把长假当成「很多交易日」误杀，也避免把 14 天当 T+1
    n = 0
    cur = date.fromisoformat(dd)
    end = date.fromisoformat(aa)
    cur += timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            n += 1
        cur += timedelta(days=1)
    return n


def margin_date_is_fresh(data_date: str | None, as_of: str | None, calendar: list[str] | None = None) -> bool:
    lag = trading_days_lag(data_date, as_of, calendar)
    return lag is not None and lag <= MAX_MARGIN_LAG_TRADING_DAYS


def parse_cffex_symbol(sym: str) -> tuple[str, int, int] | None:
    m = re.fullmatch(r"([a-zA-Z]+)(\d{2})(\d{2})", str(sym).strip())
    if not m:
        return None
    yy, mm = int(m.group(2)), int(m.group(3))
    if mm < 1 or mm > 12:
        return None
    return m.group(1).lower(), 2000 + yy, mm


def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7  # Friday=4
    return date(year, month, 1 + offset + 14)


def is_expired_cffex_contract(sym: str, as_of: str) -> bool:
    """默认历史合约一律过期；中金所股指期权到期日为合约月第三个周五，as_of 晚于该日视为已到期。"""
    s = str(sym).strip().lower()
    if s in EXPIRED_CFFEX_DEFAULTS:
        return True
    parsed = parse_cffex_symbol(s)
    if not parsed:
        return True
    _, year, month = parsed
    aa = _iso(as_of)
    if len(aa) < 10:
        return True
    return date.fromisoformat(aa) > third_friday(year, month)


def select_active_cffex_contracts(listed: list[str] | None, as_of: str) -> list[str]:
    """从 list_sina 结果中去掉已到期/默认历史合约，保留近月及之后未到期合约。"""
    out: list[str] = []
    for raw in listed or []:
        s = str(raw).strip()
        if not s:
            continue
        if is_expired_cffex_contract(s, as_of):
            continue
        if s.lower() not in {x.lower() for x in out}:
            out.append(s)
    return out


def pcr_values_are_frozen_defaults(pcr: dict | None) -> bool:
    if not pcr:
        return False
    for k, expected in FROZEN_CFFEX_PCR.items():
        try:
            got = float(pcr.get(k))
        except (TypeError, ValueError):
            return False
        if round(got, 3) != expected:
            return False
    return True


def pcr_contracts_illegal(contracts_by_leg: dict | None, as_of: str) -> list[str]:
    bad: list[str] = []
    for _leg, arr in (contracts_by_leg or {}).items():
        for c in arr or []:
            if is_expired_cffex_contract(c, as_of):
                bad.append(str(c))
    return bad


def collapse_clob_history_last_per_day(points: list, tz_name: str = "Asia/Shanghai") -> dict[str, float]:
    """同一自然日同一 token 只留最后一根（按时间戳）。points: (t, p) 或 {t, p}。"""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    best: dict[str, tuple[int | float, float]] = {}
    for item in points or []:
        if isinstance(item, dict):
            t, p = item.get("t"), item.get("p")
        else:
            t, p = item[0], item[1]
        if t is None or p is None:
            continue
        try:
            ts = float(t)
            price = float(p)
            d = datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        prev = best.get(d)
        if prev is None or ts >= prev[0]:
            best[d] = (ts, price)
    return {d: v[1] for d, v in best.items()}


def is_hike_increase_question(question: str) -> bool:
    return "increase" in (question or "").lower()


def is_main_hike_increase_question(question: str) -> bool:
    """主市场：25bp 加息（不含 50+）。缺这一腿的日历日不能当 30 日基线。"""
    q = (question or "").lower()
    if "increase" not in q:
        return False
    if "50" in q:
        return False
    return "25" in q


def merge_hike_component_histories(components: dict[str, dict[str, float]], main_key: str) -> list[dict]:
    """只保留主市场（25bp）有报价的日期；当日加息概率 = 各分项之和（分数，稍后 *100）。

    缺 50bp 的日子只用 25bp，不把只有 50bp、没有 25bp 的日子（如 2026-10-25 的 2.6）写入序列。
    """
    if not main_key or main_key not in components:
        return []
    main = components[main_key] or {}
    rows = []
    for d in sorted(main):
        total = 0.0
        for series in components.values():
            if d in series:
                total += float(series[d])
        rows.append({"d": d, "v": round(total * 100, 1)})
    return rows


def merge_hike_history_preserve_missing_days(
    previous: list[dict] | None,
    incoming: list[dict] | None,
    as_of: str | None = None,
    live_value=None,
) -> list[dict]:
    """合并加息历史：新 CLOB 序列覆盖同日；旧序列中新序列没有的已完成日予以保留。

    Polymarket CLOB 日线（fidelity=1440）末日桶滚动时，可能丢掉上一自然日已完成点。
    若提供 as_of 与 live_value，则以截面活点覆盖/写入当日（同一自然日只留最后一根）。
    """
    by_d: dict[str, dict] = {}
    for src in (previous, incoming):
        for x in src or []:
            d = x.get("d")
            if not d:
                continue
            try:
                v = float(x.get("v"))
            except (TypeError, ValueError):
                continue
            by_d[str(d)] = {"d": str(d), "v": v}
    if as_of and live_value is not None and live_value != "":
        try:
            by_d[str(as_of)] = {"d": str(as_of), "v": float(live_value)}
        except (TypeError, ValueError):
            pass
    return [{"d": d, "v": round(float(by_d[d]["v"]), 1)} for d in sorted(by_d)]


def pick_hike_baseline(hist: list[dict], as_of: str, lookback_days: int = 30) -> tuple[float | None, str | None]:
    """30 个日历日前（含）最近一个已写入点。hist 应已排除缺主市场的日子。"""
    aa = _iso(as_of)
    if not hist or not aa:
        return None, None
    cutoff = (date.fromisoformat(aa) - timedelta(days=lookback_days)).isoformat()
    older = [x for x in hist if x.get("d") and x["d"] <= cutoff]
    if not older:
        return None, None
    last = older[-1]
    try:
        return float(last["v"]), last["d"]
    except (TypeError, ValueError, KeyError):
        return None, None


def hike_history_over_100(hist: list[dict] | None) -> list[dict]:
    bad = []
    for x in hist or []:
        try:
            v = float(x.get("v"))
        except (TypeError, ValueError):
            continue
        if v > 100:
            bad.append(x)
    return bad


def validate_margin(meta_date: str | None, as_of: str | None, calendar: list[str] | None = None) -> tuple[bool, list[str]]:
    lines: list[str] = []
    lag = trading_days_lag(meta_date, as_of, calendar)
    if not meta_date:
        return False, [f"FAIL margin missing data date (as_of={as_of})"]
    if lag is None:
        return False, [f"FAIL margin date unparsable: {meta_date} as_of={as_of}"]
    if lag > MAX_MARGIN_LAG_TRADING_DAYS:
        return False, [
            f"FAIL margin date {meta_date} lags as_of {as_of} by {lag} trading days "
            f"(max {MAX_MARGIN_LAG_TRADING_DAYS}; not T+1 expected)"
        ]
    lines.append(f"PASS margin date {meta_date} lag {lag} trading day(s) vs as_of {as_of}")
    return True, lines


def stamp_pcr_history(pcr_hist: list | None, pcr_now: dict | None, as_of: str) -> list:
    """Append/replace the PCR snapshot on the latest trading date.

    Never records a calendar date strictly after as_of (weekends/holidays).
    """
    asof = _iso(as_of)
    cleaned = []
    for row in pcr_hist or []:
        day = _iso(row.get("d"))
        if not day or (asof and day > asof):
            continue
        cleaned.append(row)
    if asof and pcr_now and not pcr_values_are_frozen_defaults(pcr_now):
        cleaned = [x for x in cleaned if _iso(x.get("d")) != asof] + [{"d": asof, **pcr_now}]
    cleaned.sort(key=lambda row: _iso(row.get("d")))
    return cleaned


def should_skip_non_trading_refresh(
    today: str,
    trading_days: list[str] | None,
    published_as_of: str | None,
) -> tuple[bool, str | None]:
    """Skip when today is after the latest trading day already published on main."""
    today_iso = _iso(today)
    days = [_iso(d) for d in (trading_days or []) if _iso(d)]
    if not today_iso or not days:
        return False, None
    if today_iso in days:
        return False, today_iso
    prior = [d for d in days if d <= today_iso]
    last_trading = prior[-1] if prior else None
    published = _iso(published_as_of) if published_as_of else ""
    if last_trading and published and published >= last_trading:
        return True, last_trading
    return False, last_trading


def validate_pcr(pcr: dict | None, contracts_by_leg: dict | None, as_of: str, sources: dict | None = None) -> tuple[bool, list[str]]:
    lines: list[str] = []
    ok = True
    if pcr_values_are_frozen_defaults(pcr):
        ok = False
        lines.append(
            f"FAIL pcr CFFEX legs match expired-default freeze {FROZEN_CFFEX_PCR} (io2204/mo2208/ho2303)"
        )
    bad = pcr_contracts_illegal(contracts_by_leg, as_of)
    if bad:
        ok = False
        lines.append(f"FAIL pcr expired/illegal contracts: {bad}")
    cffex_legs = [k for k, s in (sources or {}).items() if s == "cffex_sina" or str(s).startswith("cffex")]
    if cffex_legs and not contracts_by_leg:
        ok = False
        lines.append("FAIL pcr cffex legs present but meta.cffex_contracts missing (refuse implicit defaults)")
    if ok:
        n = sum(len(v or []) for v in (contracts_by_leg or {}).values())
        lines.append(f"PASS pcr contracts active n={n} frozen_defaults=no")
    return ok, lines


def validate_hike_history(hist: list[dict] | None, value=None) -> tuple[bool, list[str]]:
    lines: list[str] = []
    ok = True
    bad = hike_history_over_100(hist)
    if bad:
        ok = False
        sample = ", ".join(f"{x.get('d')}={x.get('v')}" for x in bad[:5])
        lines.append(f"FAIL hike hist v>100 ({len(bad)} pts): {sample}")
    try:
        if value is not None and float(value) > 100:
            ok = False
            lines.append(f"FAIL hike indicator value {value} > 100")
    except (TypeError, ValueError):
        pass
    if ok:
        last = hist[-1] if hist else None
        lines.append(f"PASS hike hist all v<=100 n={len(hist or [])} last={last}")
    return ok, lines
