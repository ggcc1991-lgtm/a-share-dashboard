"""
抄底额外指标。csi1000_vix / hike_prob / jiuquan_sentiment 保留原源；
可替换指数/ETF 序列：akshare/sina 为主（不依赖 tushare），可选 tushare 软回退；
日线经 live_overlay 新浪纠偏。自动源：Polymarket、中证1000 ATM IV(QVIX代理)、CPO/半导体。"""
import json, math, os, signal
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests, pandas as pd
import akshare as ak
import ak_compat

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
EXTRA_HIST = ROOT / "data" / "extra_history.json"
HIST_START = "2026-01-01"
N_EXTRA_FETCH = 280  # 覆盖自年初至今并留缓冲
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


def _ts_series(sym: str, kind: str):
    """可选 tushare 软回退；主路径在调用方走 akshare/sina。"""
    try:
        import ts_source
        code = sym[2:] if sym[:2] in ("sh", "sz") else sym
        market = "SH" if sym.startswith("sh") else "SZ"
        ts_code = f"{code}.{market}"
        if kind == "index":
            return ts_source.index_daily(ts_code, limit=N_EXTRA_FETCH)
        return ts_source.fund_daily(ts_code, limit=N_EXTRA_FETCH)
    except Exception as e:
        print("[warn] auto_extra ts(soft)", sym, type(e).__name__, e)
        return None


def _ak_series(sym: str, kind: str):
    """akshare 日线 + 指数新浪纠偏。"""
    import live_overlay as lo
    df = None
    try:
        if kind == "index":
            df = ak_compat.index_daily(ak, sym)
        else:
            df = ak.fund_etf_hist_sina(symbol=sym)
    except Exception as e:
        print("[warn] auto_extra ak", sym, type(e).__name__, e)
    if (df is None or len(df) == 0):
        df = _ts_series(sym, kind)
    if df is None or len(df) == 0:
        return None
    df = df.copy()
    if "date" not in df.columns and "trade_date" in df.columns:
        df["date"] = df["trade_date"]
    if kind == "index" and sym in lo.INDEX_SINA:
        df2, corr, note = lo.overlay_index_daily(df, sym)
        if corr:
            print(f"[纠偏] auto_extra {sym}: {note}")
        df = df2
    return df


def _now(): return datetime.now(TZ).isoformat(timespec="seconds")
def _load():
    try: return json.loads(EXTRA_HIST.read_text(encoding="utf-8"))
    except Exception: return {}
def _save(h): EXTRA_HIST.write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")
def _append(h, key, rec, n=280):
    a = [x for x in h.get(key, []) if x["d"] != rec["d"]] + [rec]
    h[key] = a[-n:]

# ---------- 加息概率 (Polymarket) ----------
HIKE_RULE = ("触发规则：取未来两次FOMC中『任何加息(25bp+50bp+)』的最高概率 P；"
             "P≥50% 且较30日前基线提升≥10个百分点 → 红线（'加息概率提升'）；"
             "否则观察。触发后若回落仍应持续监控。")

def _hike_prob_history_raw(token_id):
    """返回 CLOB 原始 (t, p) 点，不在这里按日加总。"""
    try:
        r = requests.get(
            f"{CLOB}/prices-history",
            params={"market": token_id, "interval": "max", "fidelity": 1440},
            timeout=20,
        )
        return [(p["t"], float(p["p"])) for p in r.json().get("history", []) if p.get("t") is not None]
    except Exception:
        return []


def fetch_hike_prob():
    """任何加息 = 25bp Yes + 50bp+ Yes（互斥，相加正确）。

    历史必须：同一自然日同一 token 只留最后一根，禁止把盘中多根累加（否则末日点会变成约 190）。
    30 日基线只用「主市场 25bp 有报价」的日子，不用只有 50bp、缺 25bp 的日历日（如 2026-10-25 的 2.6）。
    """
    import refresh_guards as guards

    r = requests.get(f"{GAMMA}/public-search", params={"q": "Fed decision", "limit_per_type": 30}, timeout=20)
    evs = [e for e in r.json().get("events", []) if not e.get("closed") and "Fed Decision in" in (e.get("title") or "")]
    evs.sort(key=lambda e: e.get("endDate") or "")
    meetings = []
    import live_overlay as lo
    as_of = lo.as_of()
    for e in evs[:2]:
        full = requests.get(f"{GAMMA}/events", params={"slug": e["slug"]}, timeout=20).json()[0]
        hike = 0.0
        components: dict[str, dict[str, float]] = {}
        main_key = None
        for mk in full["markets"]:
            q = mk.get("question") or ""
            if not guards.is_hike_increase_question(q):
                continue
            hike += float(json.loads(mk["outcomePrices"])[0])
            tok = json.loads(mk.get("clobTokenIds") or "[]")
            key = "main25" if guards.is_main_hike_increase_question(q) else ("plus50" if "50" in q.lower() else q)
            if guards.is_main_hike_increase_question(q):
                main_key = key
            if tok:
                components[key] = guards.collapse_clob_history_last_per_day(_hike_prob_history_raw(tok[0]))
        if not main_key:
            # 没有识别到 25bp 主市场则不写历史，避免再用缺腿日做基线
            hist = []
        else:
            hist = [x for x in guards.merge_hike_component_histories(components, main_key) if x["d"] >= HIST_START]
        meetings.append({
            "title": full["title"],
            "url": f"https://polymarket.com/event/{full['slug']}",
            "hike": round(hike * 100, 1),
            "hist": hist,
        })
    if not meetings:
        raise RuntimeError("no Fed markets")
    top = max(meetings, key=lambda m: m["hike"])
    # 用 as_of（交易日）而不是系统日历「今天」，与看板截面一致
    base, base_d = guards.pick_hike_baseline(top["hist"], as_of, 30)
    rise = None if base is None else round(top["hike"] - base, 1)
    trig = top["hike"] >= 50 and rise is not None and rise >= 10
    note = "；".join(f"{m['title']} 加息概率 {m['hike']}%" for m in meetings)
    if rise is not None:
        note += f"｜最高:{top['title']} {top['hike']}%，30日前基线 {base}%（{base_d}），变化 {rise:+}pp。"
    else:
        note += "｜无基线历史。"
    over = guards.hike_history_over_100(top["hist"])
    if over or top["hike"] > 100:
        print(f"[warn] hike hist/value >100 value={top['hike']} bad={over[:3]}")
    return {"id": "hike_prob", "name": "加息概率提升", "value": top["hike"], "unit": "%", "threshold": "≥50% 且30日+10pp",
            "status": "triggered" if trig else "watching", "note": note + " " + HIKE_RULE,
            "source": "Polymarket Gamma/CLOB API",
            "meta": {"meetings": [{k: m[k] for k in ("title", "url", "hike")} for m in meetings],
                     "baseline_30d": base, "baseline_date": base_d, "rise_pp": rise,
                     "link": top["url"]}, "updated_at": _now(), "_hist": top["hist"]}

# ---------- 中证1000 QVIX 代理：MO 期权 ATM 隐含波动率 ----------
def _ncdf(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))
def _b76(F, K, T, s, call):
    d1 = (math.log(F / K) + s * s * T / 2) / (s * math.sqrt(T)); d2 = d1 - s * math.sqrt(T)
    return F * _ncdf(d1) - K * _ncdf(d2) if call else K * _ncdf(-d2) - F * _ncdf(-d1)
def _iv(price, F, K, T, call):
    lo, hi = 1e-4, 3.0
    for _ in range(80):
        mid = (lo + hi) / 2
        (lo, hi) = (mid, hi) if _b76(F, K, T, mid, call) < price else (lo, mid)
    return mid
def _third_friday(y, m):
    d = date(y, m, 1); d += timedelta(days=(4 - d.weekday()) % 7); return d + timedelta(days=14)

def _try_qvix():
    def h(s, f): raise TimeoutError("qvix timeout")
    signal.signal(signal.SIGALRM, h); signal.alarm(15)
    try: df = ak.index_option_1000index_qvix()
    finally: signal.alarm(0)
    df = df.dropna(subset=["close"])
    hist = [{"d": str(r.date)[:10], "v": round(r.close, 2)} for r in df.itertuples() if str(r.date)[:10] >= HIST_START]
    if not hist:
        # 源若无年初以来数据，退回全部可得短序列
        hist = [{"d": str(r.date)[:10], "v": round(r.close, 2)} for r in df.itertuples()]
    return float(df.iloc[-1]["close"]), str(df.iloc[-1]["date"]), hist

def _atm_iv_proxy_once():
    """单次 ATM IV 代理；失败抛异常。"""
    import live_overlay as lo
    asof = lo.as_of()
    today = date.fromisoformat(asof)  # 绑 asOf，周末不跳到日历日
    codes = ak_compat.listed_contracts(ak_compat.cffex_option_list(ak, "zz1000"), "中证1000指数")
    cands = []
    for c in codes:
        y, m = 2000 + int(c[2:4]), int(c[4:6])
        exp = _third_friday(y, m)
        dte = (exp - today).days
        if dte >= 5:
            cands.append((dte, c, exp))
    if not cands:
        raise RuntimeError("no MO expiry candidates")
    # 优先 7–60 天到期
    preferred = [x for x in cands if 7 <= x[0] <= 60] or cands
    days, code, exp = sorted(preferred)[0]
    spot_fn = ak_compat.cffex_option_spot(ak, "zz1000")
    if spot_fn is None:
        raise RuntimeError("akshare zz1000 option spot API missing")
    df = spot_fn(symbol=code)
    num = lambda col: pd.to_numeric(df[col], errors="coerce")
    df = df.copy()
    df["cm"] = (num("看涨合约-买价") + num("看涨合约-卖价")) / 2
    df["pm"] = (num("看跌合约-买价") + num("看跌合约-卖价")) / 2
    df["K"] = num("行权价")
    df = df[(df.cm > 0) & (df.pm > 0) & df["K"].notna()]
    if len(df) < 2:
        raise RuntimeError(f"thin chain {code}")
    row = df.iloc[(df.cm - df.pm).abs().argmin()]
    F = float(row.K + row.cm - row.pm)
    T = max(days, 1) / 365.0
    near = df.iloc[((df.K - F).abs()).argsort()[:3]]
    ivs = []
    for _, r in near.iterrows():
        try:
            ivs.append(_iv(float(r.cm), F, float(r.K), T, True))
            ivs.append(_iv(float(r.pm), F, float(r.K), T, False))
        except Exception:
            continue
    ivs = [x for x in ivs if 0.03 < x < 2.5]
    if not ivs:
        raise RuntimeError(f"iv solve failed {code}")
    iv = sum(ivs) / len(ivs) * 100
    return round(iv, 2), code, days, round(F, 1), asof


def fetch_vix():
    try:
        v, d, hist = _try_qvix()
        return {"id": "csi1000_vix", "name": "中证1000 VIX", "value": round(v, 2), "unit": "", "threshold": 35,
                "status": "triggered" if v >= 35 else "watching", "note": f"官方QVIX(optbbs) {d}", "source": "akshare.index_option_1000index_qvix",
                "meta": {"kind": "qvix"}, "updated_at": _now(), "_hist": hist}
    except Exception as e:
        qerr = f"{type(e).__name__}"
    last_err = qerr
    iv = code = days = F = asof = None
    for attempt in range(1, 4):
        try:
            iv, code, days, F, asof = _atm_iv_proxy_once()
            break
        except Exception as e:
            last_err = f"{type(e).__name__}:{e}"
            print(f"[warn] atm_iv attempt {attempt}: {last_err}")
    if iv is None:
        raise RuntimeError(f"ATM IV proxy failed after retries ({last_err})")
    return {"id": "csi1000_vix", "name": "中证1000 VIX", "value": iv, "unit": "", "threshold": 35,
            "status": "triggered" if iv >= 35 else "watching",
            "note": (f"官方QVIX源(optbbs)不可达({qerr})；用 {code}（{days}天到期）平值期权隐含波动率作代理"
                     f"（Black-76，隐含远期 {F}，asOf {asof}）。此为代理非官方QVIX，勿与官方值混用。"),
            "source": "新浪 CFFEX MO期权 → ATM IV 代理",
            "meta": {"kind": "atm_iv_proxy", "contract": code, "forward": F, "as_of": asof, "proxy": True},
            "updated_at": _now(),
            "_hist_append": {"d": asof, "v": iv, "proxy": True}}

# ---------- 科技点位：CPO + 半导体代理 ----------
TECH = [("sz980017", "国证芯片", "index"), ("sz399811", "CSSW电子", "index"), ("sz159583", "通信设备ETF(CPO代理)", "etf"),
        ("sz159516", "半导体设备ETF", "etf"), ("sh512480", "半导体ETF", "etf"), ("sz159363", "创业板AI ETF", "etf")]
TECH_DD = 25.0

def fetch_tech():
    out, hist = {}, {}
    for sym, name, kind in TECH:
        try:
            df = _ak_series(sym, kind)
            if df is None or len(df) == 0:
                raise RuntimeError("empty series")
            df = df.tail(N_EXTRA_FETCH).reset_index(drop=True).copy()
            # 处理ETF份额拆分/合并造成的价格跳变（未复权）
            for col in ("open", "high", "low", "close"):
                df[col] = df[col].astype(float)
            r = df["close"] / df["close"].shift(1)
            for k in df.index[(r < 0.6) | (r > 1.6)]:
                f = df.loc[k, "close"] / df.loc[k - 1, "close"]
                df.loc[: k - 1, ["open", "high", "low", "close"]] *= f
            # 规则仍按近120交易日高点回撤；写出序列自 HIST_START
            win120 = df.tail(120)
            last, hi = float(win120["close"].iloc[-1]), float(win120["high"].max())
            out[name] = {"price": round(last, 3), "high120": round(hi, 3), "dd": round((1 - last / hi) * 100, 1)}
            df["d"] = df["date"].astype(str).str[:10]
            base_rows = df[df["d"] >= HIST_START]
            if base_rows.empty:
                base_rows = df
            base = float(base_rows["close"].iloc[0])
            hist[name] = [{"d": r.d, "v": round(r.close / base * 100, 2)} for r in base_rows.itertuples()]
        except Exception as e:
            print("[warn] tech", name, e)
    if not out:
        raise RuntimeError("no tech data")
    focus = [n for n in out if "芯片" in n or "CPO" in n or "半导体" in n]
    hit = [n for n in focus if out[n]["dd"] >= TECH_DD]
    trig = len(hit) >= max(2, math.ceil(len(focus) * 2 / 3))
    note = "；".join(f"{n} {v['price']} 距120日高 -{v['dd']}%" for n, v in out.items())
    return {"id": "tech_six", "name": "6大科技点位", "value": f"{len(hit)}/{len(focus)} 回撤≥{TECH_DD:.0f}%", "unit": "",
            "threshold": f"CPO/半导体≥2/3 回撤≥{TECH_DD:.0f}%", "status": "triggered" if trig else "watching",
            "note": note + f"。规则(启发式)：CPO+半导体核心代理中≥2/3 距120日高回撤≥{TECH_DD:.0f}% 视为到位；原始策略中的具体点位如有可手动覆盖。",
            "source": "akshare/sina 日线(指数/ETF；tushare软回退)", "meta": {"proxies": out}, "updated_at": _now(), "_hist": hist}

def run(inds):
    """替换 inds 中对应项，返回 extra history。"""
    import live_overlay as lo
    h = _load()
    asof = lo.as_of()
    for fn in (fetch_hike_prob, fetch_vix, fetch_tech):
        try:
            new = fn()
        except Exception as e:
            print("[warn] extra", fn.__name__, type(e).__name__, e); continue
        hh = new.pop("_hist", None)
        append_rec = new.pop("_hist_append", None)
        if new["id"] == "hike_prob":
            import refresh_guards as guards
            incoming = hh or []
            previous = h.get("hike_prob", [])
            merged = guards.merge_hike_history_preserve_missing_days(
                previous, incoming, as_of=asof, live_value=new.get("value")
            )
            prev_days = {x.get("d") for x in previous if x.get("d")}
            new_days = {x.get("d") for x in incoming if x.get("d")}
            kept = sorted(prev_days - new_days)
            if kept:
                print(f"[hike] preserved {len(kept)} day(s) missing from CLOB hist: {kept[-8:]}")
            h["hike_prob"] = merged or previous
        elif new["id"] == "csi1000_vix":
            if hh:
                # 官方史：保留；若当日代理也算出则仍以官方为准
                h["csi1000_vix"] = [x for x in hh if x["d"] >= HIST_START] or hh
            if append_rec:
                _append(h, "csi1000_vix", {"d": append_rec["d"], "v": append_rec["v"]})
            elif not hh:
                _append(h, "csi1000_vix", {"d": asof, "v": new["value"]})
            print(f"[vix] hist n={len(h.get('csi1000_vix') or [])} asOf={asof} value={new.get('value')} kind={(new.get('meta') or {}).get('kind')}")
        elif new["id"] == "tech_six":
            h["tech"] = hh
        for i, x in enumerate(inds):
            if x["id"] == new["id"]: inds[i] = new
    _save(h)
    return h


# ---------- 韭圈儿 恐惧贪婪指数（韭圈情绪指数） ----------
JQ_URL = "https://app.jiucaishuo.com/pages/tool/fear_greed"
JQ_SHARE = "https://app.jiucaishuo.com/pages/other/share?share_type=3&f_id=71&tool_id=8"
_JQ_HOOK = """(()=>{const P=JSON.parse;window.__caps=[];JSON.parse=function(t,r){const o=P.call(this,t,r);
try{if(typeof t==='string'&&t.indexOf('value_max')>=0)window.__caps.push(t)}catch(e){};return o}})()"""

def _jq_render():
    """接口请求带签名、响应加密，故用 headless chromium 渲染页面，并在页面自身解密后的 JSON.parse 处截获数据；失败则解析 DOM。"""
    import re
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = None
        last_err = None
        for kwargs in (
            {},
            {"channel": "chrome", "args": ["--no-sandbox", "--disable-dev-shm-usage"]},
            {"executable_path": "/usr/bin/google-chrome", "args": ["--no-sandbox", "--disable-dev-shm-usage"]},
        ):
            try:
                b = p.chromium.launch(**kwargs)
                break
            except Exception as e:
                last_err = e
        if b is None:
            raise last_err
        try:
            pg = b.new_page(); pg.add_init_script(_JQ_HOOK)
            for _ in range(3):
                try:
                    pg.goto(JQ_URL, wait_until="domcontentloaded", timeout=45000); break
                except Exception:
                    continue
            for _ in range(20):
                pg.wait_for_timeout(1000)
                caps = pg.evaluate("window.__caps||[]")
                if caps: break
            if caps:
                d = json.loads(caps[-1])["data"]
                tb = d["tb_data"]
                ser = next(s for s in tb["series"] if "恐惧" in s["name"])
                xs = [datetime.strptime(x, "%Y-%m-%d").strftime("%Y-%m-%d") for x in tb["x_data"]]
                hist = [{"d": x, "v": float(v)} for x, v in zip(xs, ser["data"]) if v is not None]
                return hist[-1]["v"], d.get("update_time"), hist, "页面解密数据(JSON.parse截获)"
            txt = pg.inner_text("body")
            m = re.search(r"恐惧贪婪指数\s*(\d{4}-\d{1,2}-\d{1,2})\(最新\)\s*恐惧贪婪指数\s*([\d.]+)", txt)
            if m:
                return float(m.group(2)), m.group(1), [], "DOM解析"
            raise RuntimeError("无法解析恐贪指数")
        finally:
            b.close()

def fetch_jiuquan():
    v, upd, hist, how = _jq_render()
    h = _load()
    state = h.get("jiuquan_state", {})
    lows = [x for x in hist if x["v"] <= 3]
    if v <= 3 or lows:
        last_low = (lows[-1] if lows else {"d": date.today().isoformat(), "v": v})
        if not state.get("ever_triggered") or last_low["d"] > state.get("last_low_date", ""):
            state.update({"ever_triggered": True, "last_low_date": last_low["d"], "last_low_value": last_low["v"]})
    ever = bool(state.get("ever_triggered"))
    status = "triggered" if (v <= 3 or ever) else "watching"
    note = f"韭圈儿·恐惧贪婪指数 {v}（{upd}）。红线≤3；"
    if ever and v > 3:
        note += f"曾于 {state['last_low_date']} 触及 {state['last_low_value']}，按规则仍计『曾触发』（即使回升>10）。"
    elif v <= 3:
        note += "当前处于极端恐惧，已触发。"
    note += f" 获取方式：{how}。"
    return {"id": "jiuquan_sentiment", "name": "韭圈情绪指数", "value": v, "unit": "", "threshold": 3, "status": status,
            "note": note, "source": f"韭圈儿 fear_greed 页面 (playwright) {JQ_SHARE}",
            "meta": {"ever": ever, "ever_triggered_logic": True, **state, "method": how}, "updated_at": _now(),
            "_hist": hist, "_state": state}

_old_run = run
def run(inds):
    h = _old_run(inds)
    try:
        new = fetch_jiuquan()
        hh, st = new.pop("_hist"), new.pop("_state")
        h = _load()
        if hh:
            since = [x for x in hh if x["d"] >= HIST_START]
            h["jiuquan"] = (since or hh)[-280:]
        else:
            import live_overlay as lo
            _append(h, "jiuquan", {"d": lo.as_of(), "v": new["value"]})
        h["jiuquan_state"] = st
        _save(h)
        for i, x in enumerate(inds):
            if x["id"] == new["id"]: inds[i] = new
    except Exception as e:
        print("[warn] jiuquan", type(e).__name__, e)
        prev = _published_jiuquan()
        if prev:
            print("[jiuquan] preserved previously published indicator")
            for i, x in enumerate(inds):
                if x.get("id") == "jiuquan_sentiment":
                    inds[i] = prev
                    break
    return h


def _published_jiuquan():
    """Keep the last good 韭圈 snapshot when the live source is unavailable."""
    candidates = [
        ROOT / "data" / "bottom.json",
        Path(__file__).resolve().parents[2] / "data" / "bottom.json",
    ]
    workspace = (os.environ.get("GITHUB_WORKSPACE") or "").strip()
    if workspace:
        candidates.append(Path(workspace) / "data" / "bottom.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in payload.get("indicators") or []:
            if item.get("id") != "jiuquan_sentiment":
                continue
            if item.get("value") in (None, ""):
                continue
            if item.get("status") not in ("triggered", "watching"):
                continue
            return dict(item)
    return None


# ---------- v2 规则：3根大阴 / 缩量+放量 / 大小盘比MAX(粘性) ----------
def _idx(sym):
    d = _ak_series(sym, "index")
    if d is None or len(d) == 0:
        d = ak_compat.index_daily(ak, sym).copy()
    else:
        d = d.copy()
    if "date" not in d.columns and "trade_date" in d.columns:
        d["date"] = d["trade_date"]
    d["date"] = d["date"].astype(str).str[:10]
    d["pct"] = d["close"].pct_change() * 100
    return d.reset_index(drop=True)

BIG_PCT = 2.0     # 大阴：收盘跌幅≥2%（按收盘-收盘，跳空低开也算）
WAVE_LB = 20      # 本轮下跌波段：近20日最高收盘(波段起点)以来

def three_yin_v2(d):
    t = d.tail(WAVE_LB).reset_index(drop=True)
    pk = int(t["close"].idxmax())
    w = t.iloc[pk + 1:]
    big = w[(w["pct"] <= -BIG_PCT) & (w["close"] < w["open"] * 1.005)]
    rec = [{"d": r.date, "pct": round(r.pct, 2)} for r in big.itertuples()]
    ok = False
    if len(rec) >= 3:
        first, rest = abs(rec[0]["pct"]), [abs(x["pct"]) for x in rec[1:3]]
        ok = first < max(rest)   # 第1根不是最大；第2或第3根最大
    dd = (1 - t["close"].iloc[-1] / t["close"].iloc[pk]) * 100
    note = (f"下跌波段：{t['date'].iloc[pk]} 高点 {t['close'].iloc[pk]:.0f} → 现 {t['close'].iloc[-1]:.0f}（-{dd:.1f}%）。"
            f"波段内跌≥{BIG_PCT}%的阴线：" + "、".join(f"{x['d'][5:]}({x['pct']}%)" for x in rec) +
            f"。前3根中第1根{'不是' if ok else '是'}最大 → {'满足' if ok else '不满足'}（不要求连续）。")
    return ok, f"{len(rec)}根大阴", note, {"wave_peak": t["date"].iloc[pk], "big_yin": rec}

def vol_v2(d, fut=None):
    t = d.tail(25).reset_index(drop=True)
    hit = None
    for i in range(len(t) - 1, len(t) - 6, -1):  # 近5日内出现即可
        pre = t.iloc[max(0, i - 10):i]
        pre20 = t.iloc[max(0, i - 20):i]
        v, pv = t.loc[i, "volume"], t.loc[i - 1, "volume"]
        shrink = pre["volume"].min() <= 0.8 * pre20["volume"].max()
        if t.loc[i, "pct"] <= -2.5 and v >= 1.1 * pv and v >= 1.25 * pre["volume"].min() and shrink:
            hit = (i, pre["volume"].idxmin()); break
    if not hit:
        return False, "未触发", "近5日无『缩量后急跌放量』", {}
    i, j = hit
    r = t.loc[i]
    note = (f"缩量：{t.loc[pre20.index[0] if False else j,'date']} 量 {t.loc[j,'volume']/1e8:.1f}亿 为前20日高点的 "
            f"{t.loc[j,'volume']/t.iloc[max(0,i-20):i]['volume'].max()*100:.0f}%；"
            f"放量急跌：{r.date} 跌{r.pct:.2f}%，量 {r.volume/1e8:.1f}亿（较前日×{r.volume/t.loc[i-1,'volume']:.2f}，较缩量低点×{r.volume/t.loc[j,'volume']:.2f}）。")
    if fut is not None and r.date in fut:
        fv = fut[r.date]; prev = list(fut.values()); k = list(fut.keys()).index(r.date)
        note += f" IM期货成交 {fv:.0f} 手（较前日×{fv/prev[k-1]:.2f}，近40日{'最高' if fv>=max(prev[max(0,k-40):k+1]) else '非最高'}）。"
    return True, f"{r.date[5:]} 放量急跌", note, {"day": r.date, "shrink_low": t.loc[j, "date"]}

def ratio_v2(h300, h1000, state):
    m = h300[["date", "close"]].merge(h1000[["date", "close"]], on="date", suffixes=("_l", "_s"))
    m["r"] = m["close_l"] / m["close_s"]
    m["mx"] = m["r"].rolling(250).max(); m["mn"] = m["r"].rolling(250).min()
    t = m.tail(90)
    hits = [(x.date, "大盘/小盘 250日最高", round(x.r, 4)) for x in t.itertuples() if x.r >= x.mx - 1e-12]
    hits += [(x.date, "大盘/小盘 250日最低(小盘最强)", round(x.r, 4)) for x in t.itertuples() if x.r <= x.mn + 1e-12]
    hits.sort()
    if hits:
        state.update({"ever": True, "date": hits[-1][0], "kind": hits[-1][1], "value": hits[-1][2]})
    cur = float(m["r"].iloc[-1])
    ok = bool(state.get("ever"))
    note = (f"比值=沪深300/中证1000，当前 {cur:.4f}，250日最高 {m['r'].tail(250).max():.4f}（{m.loc[m['r'].tail(250).idxmax(),'date']}）。"
            + (f"近90日触及：" + "、".join(f"{d}({k} {v})" for d, k, v in hits[-4:]) if hits else "近90日未触及250日极值。")
            + (f" 粘性：曾于 {state['date']} 触发，按规则持续有效。" if ok else ""))
    return ok, round(cur, 4), note, dict(state)

def run_v2(inds):
    h = _load()
    d = _idx("sh000852"); h300 = _idx("sh000300")
    fut = None
    try:
        f = ak.futures_main_sina(symbol="IM0"); fut = dict(zip(f["日期"].astype(str).str[:10], f["成交量"].astype(float)))
    except Exception:
        pass
    st = h.get("ratio_state", {})
    res = {
        "three_yin": three_yin_v2(d),
        "vol_shrink_expand": vol_v2(d, fut),
        "large_small_ratio": ratio_v2(h300, d, st),
    }
    h["ratio_state"] = st; _save(h)
    for i, x in enumerate(inds):
        if x["id"] in res:
            ok, val, note, meta = res[x["id"]]
            x.update({"status": "triggered" if ok else "watching", "value": val, "note": note,
                      "meta": {**x.get("meta", {}), **meta, "rule": "v2"}, "updated_at": _now()})
            if x["id"] == "large_small_ratio": x["threshold"] = "近90日触250日极值(粘性)"
            if x["id"] == "three_yin": x["threshold"] = f"波段内≥3根跌≥{BIG_PCT}%"

_old_run2 = run
def run(inds):
    h = _old_run2(inds)
    try: run_v2(inds)
    except Exception as e: print("[warn] v2", type(e).__name__, e)
    return h
