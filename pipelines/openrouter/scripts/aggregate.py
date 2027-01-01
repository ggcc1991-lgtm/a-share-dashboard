#!/usr/bin/env python3
"""OpenRouter weekly token/revenue replica (夏总 / jimmyresearch-aligned)."""
import json, csv, re
from collections import defaultdict, Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

rows = []
with open(ROOT / "daily_rankings_raw/all_rankings.jsonl") as f:
    for line in f:
        rows.append(json.loads(line))

cat = json.load(open(ROOT / "models_catalog.json"))["data"]


def parse_price(p):
    try:
        return float(p)
    except Exception:
        return 0.0


def strip_version_date(slug: str) -> str:
    base = slug.split(":")[0]
    base = re.sub(r"-\d{8}$", "", base)
    base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", base)
    return base


models_by_id = {}
models_by_canon = {}
models_by_prefix = {}

for m in cat:
    mid = m.get("id") or ""
    models_by_id[mid] = m
    models_by_id[mid.split(":")[0]] = m
    if m.get("canonical_slug"):
        models_by_canon[m["canonical_slug"]] = m
        models_by_prefix.setdefault(strip_version_date(m["canonical_slug"]), m)
    models_by_prefix.setdefault(strip_version_date(mid), m)

CLOSED_AUTHORS = {
    "openai", "anthropic", "x-ai", "cohere", "perplexity", "amazon", "ai21",
    "writer", "inflection", "moonshotai", "moonshot", "kimi",
}
OPEN_AUTHORS = {
    "deepseek", "meta-llama", "meta", "qwen", "mistralai", "mistral", "nvidia",
    "allenai", "huggingface", "01-ai", "liquid", "xiaomi", "z-ai", "zhipu",
    "stepfun", "tencent", "minimax", "inclusionai", "arcee-ai", "upstage",
    "tngtech", "kwaipilot", "nex-agi", "infly", "poolside", "nousresearch",
}

PROVIDER_ORDER = [
    "DeepSeek", "OpenAI", "Anthropic", "Google", "Meta",
    "智谱", "腾讯", "阶跃星辰", "Kimi", "小米", "Other",
]


def provider_of(slug: str) -> str:
    if slug == "other":
        return "Other"
    author = slug.split("/")[0].lower()
    mapping = {
        "deepseek": "DeepSeek", "openai": "OpenAI", "anthropic": "Anthropic",
        "google": "Google", "meta": "Meta", "meta-llama": "Meta",
        "z-ai": "智谱", "zhipu": "智谱", "tencent": "腾讯",
        "stepfun": "阶跃星辰", "moonshotai": "Kimi", "moonshot": "Kimi",
        "kimi": "Kimi", "xiaomi": "小米",
    }
    return mapping.get(author, "Other")


def resolve_model(slug: str):
    if slug == "other":
        return None
    # Prefer exact id including :free variant when present in catalog
    if slug in models_by_id:
        return models_by_id[slug]
    if slug in models_by_canon:
        return models_by_canon[slug]
    base = slug.split(":")[0]
    if base in models_by_id:
        return models_by_id[base]
    pref = strip_version_date(slug)
    if pref in models_by_prefix:
        return models_by_prefix[pref]
    # try pref with :free
    if slug.endswith(":free"):
        pref_free = strip_version_date(base) + ":free"
        if pref_free in models_by_id:
            return models_by_id[pref_free]
    parts = pref.split("/")
    if len(parts) == 2:
        author, name = parts
        segs = name.split("-")
        for i in range(len(segs), 1, -1):
            cand = f"{author}/{'-'.join(segs[:i])}"
            if cand in models_by_prefix:
                return models_by_prefix[cand]
            if cand in models_by_id:
                return models_by_id[cand]
    for mid, m in list(models_by_prefix.items()):
        if mid.startswith(pref) or pref.startswith(mid):
            return m
    return None


def is_free_slug(slug: str) -> bool:
    return ":free" in slug.lower()


def blended_price_per_token(slug: str, m):
    """jimmyresearch-aligned: 0.9*0.5*input + 0.1*output, $/token.
    Free / non-positive catalog prices → $0.
    """
    if is_free_slug(slug):
        return 0.0
    if not m:
        return None
    pricing = m.get("pricing") or {}
    prompt = parse_price(pricing.get("prompt"))
    completion = parse_price(pricing.get("completion"))
    if prompt < 0 or completion < 0:
        return 0.0
    if prompt == 0 and completion == 0:
        return 0.0
    # 50% input-price discount (cache / effective price proxy used by jimmyresearch)
    return 0.9 * 0.5 * prompt + 0.1 * completion


def openness(slug: str, m) -> str:
    if slug == "other":
        return "其他长尾"
    author = slug.split("/")[0].lower()
    name = slug.split("/")[1].lower() if "/" in slug else ""
    if author == "google":
        return "开源" if name.startswith("gemma") else "闭源"
    if author == "openai" and "gpt-oss" in name:
        return "开源"
    if author == "microsoft" and name.startswith("phi"):
        return "开源"
    if author in CLOSED_AUTHORS:
        return "闭源"
    if author in OPEN_AUTHORS:
        return "开源"
    if m and m.get("hugging_face_id"):
        return "开源"
    if is_free_slug(slug):
        return "开源"
    if m:
        pricing = m.get("pricing") or {}
        if parse_price(pricing.get("prompt")) == 0 and parse_price(pricing.get("completion")) == 0:
            return "开源"
    return "其他长尾"


def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_sunday(d: date) -> date:
    return week_monday(d) + timedelta(days=6)


match_fail = Counter()
day_rows = defaultdict(list)
for r in rows:
    day_rows[r["date"]].append(r)
    slug = r["model_permaslug"]
    if slug != "other" and resolve_model(slug) is None and not is_free_slug(slug):
        match_fail[slug] += 1

# VWAP only over positively priced catalog-matched tokens (for residual `other` / unmatched)
priced_rev = defaultdict(float)
priced_tok = defaultdict(float)
for d, rs in day_rows.items():
    for r in rs:
        slug = r["model_permaslug"]
        toks = float(r["total_tokens"])
        if slug == "other" or is_free_slug(slug):
            continue
        m = resolve_model(slug)
        bp = blended_price_per_token(slug, m)
        if bp is None or bp <= 0:
            continue
        priced_rev[d] += toks * bp
        priced_tok[d] += toks

vwap = {d: (priced_rev[d] / priced_tok[d] if priced_tok[d] else 0.0) for d in day_rows}

daily_provider_tokens = defaultdict(lambda: defaultdict(float))
daily_provider_rev = defaultdict(lambda: defaultdict(float))
daily_open_tokens = defaultdict(lambda: defaultdict(float))
daily_open_rev = defaultdict(lambda: defaultdict(float))
daily_total_tokens = defaultdict(float)
daily_total_rev = defaultdict(float)

catalog_priced_tokens = 0.0
zero_price_tokens = 0.0
vwap_tokens = 0.0

ZERO_AUTHORS = {"stealth", "typesafe", "openrouter"}  # no reliable public list price

for d, rs in sorted(day_rows.items()):
    for r in rs:
        slug = r["model_permaslug"]
        toks = float(r["total_tokens"])
        author = slug.split("/")[0].lower() if slug != "other" else "other"
        prov = provider_of(slug)
        m = resolve_model(slug)
        op = openness(slug, m)
        daily_provider_tokens[d][prov] += toks
        daily_open_tokens[d][op] += toks
        daily_total_tokens[d] += toks

        if slug == "other":
            # long-tail residual: apply day VWAP but haircut 50% (cheaper mix); document
            rev = toks * vwap[d] * 0.5
            vwap_tokens += toks
        elif is_free_slug(slug) or author in ZERO_AUTHORS:
            rev = 0.0
            zero_price_tokens += toks
        else:
            bp = blended_price_per_token(slug, m)
            if bp is None:
                # unmatched paid-looking: VWAP haircut
                rev = toks * vwap[d] * 0.5
                vwap_tokens += toks
            elif bp == 0:
                rev = 0.0
                zero_price_tokens += toks
            else:
                rev = toks * bp
                catalog_priced_tokens += toks

        daily_provider_rev[d][prov] += rev
        daily_open_rev[d][op] += rev
        daily_total_rev[d] += rev

weekly_tokens = defaultdict(lambda: defaultdict(float))
weekly_rev = defaultdict(lambda: defaultdict(float))
weekly_open_tok = defaultdict(lambda: defaultdict(float))
weekly_open_rev = defaultdict(lambda: defaultdict(float))
weekly_days = defaultdict(set)
weekly_total_tok = defaultdict(float)
weekly_total_rev = defaultdict(float)

for d_str in daily_provider_tokens:
    d = date.fromisoformat(d_str)
    ws = week_monday(d)  # key weeks by Monday start (slide x labels)
    weekly_days[ws].add(d)
    for p, t in daily_provider_tokens[d_str].items():
        weekly_tokens[ws][p] += t
        weekly_total_tok[ws] += t
    for p, v in daily_provider_rev[d_str].items():
        weekly_rev[ws][p] += v
        weekly_total_rev[ws] += v
    for o, t in daily_open_tokens[d_str].items():
        weekly_open_tok[ws][o] += t
    for o, v in daily_open_rev[d_str].items():
        weekly_open_rev[ws][o] += v

week_starts = sorted(weekly_tokens.keys())


def wow(curr, prev):
    if prev is None or prev == 0:
        return None
    return (curr - prev) / prev * 100.0


with open(ROOT / "weekly_tokens_by_provider.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(
        ["week_start", "week_end", "n_days", "complete"]
        + PROVIDER_ORDER
        + ["total_tokens", "total_T"]
    )
    for ws in week_starts:
        nd = len(weekly_days[ws])
        we = ws + timedelta(days=6)
        row = [ws.isoformat(), we.isoformat(), nd, int(nd == 7)]
        for p in PROVIDER_ORDER:
            row.append(f"{weekly_tokens[ws].get(p, 0):.0f}")
        tot = weekly_total_tok[ws]
        row += [f"{tot:.0f}", f"{tot / 1e12:.6f}"]
        w.writerow(row)

with open(ROOT / "weekly_revenue_by_provider.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(
        ["week_start", "week_end", "n_days", "complete"]
        + PROVIDER_ORDER
        + ["total_revenue_usd", "total_M"]
    )
    for ws in week_starts:
        nd = len(weekly_days[ws])
        we = ws + timedelta(days=6)
        row = [ws.isoformat(), we.isoformat(), nd, int(nd == 7)]
        for p in PROVIDER_ORDER:
            row.append(f"{weekly_rev[ws].get(p, 0):.2f}")
        tot = weekly_total_rev[ws]
        row += [f"{tot:.2f}", f"{tot / 1e6:.6f}"]
        w.writerow(row)

with open(ROOT / "weekly_wow.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(
        [
            "week_start", "week_end", "n_days", "complete",
            "tokens", "tokens_T", "tokens_wow_pct",
            "revenue_usd", "revenue_M", "revenue_wow_pct",
        ]
    )
    prev_t = prev_r = None
    for ws in week_starts:
        nd = len(weekly_days[ws])
        we = ws + timedelta(days=6)
        t = weekly_total_tok[ws]
        r = weekly_total_rev[ws]
        tw = wow(t, prev_t)
        rw = wow(r, prev_r)
        w.writerow(
            [
                ws.isoformat(), we.isoformat(), nd, int(nd == 7),
                f"{t:.0f}", f"{t / 1e12:.6f}",
                f"{tw:.4f}" if tw is not None else "",
                f"{r:.2f}", f"{r / 1e6:.6f}",
                f"{rw:.4f}" if rw is not None else "",
            ]
        )
        prev_t, prev_r = t, r

with open(ROOT / "open_closed_weekly.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(
        [
            "week_start", "week_end", "n_days", "complete",
            "tokens_open", "tokens_closed", "tokens_other",
            "share_open", "share_closed", "share_other",
            "rev_open", "rev_closed", "rev_other",
            "rev_share_open", "rev_share_closed", "rev_share_other",
        ]
    )
    for ws in week_starts:
        nd = len(weekly_days[ws])
        we = ws + timedelta(days=6)
        to = weekly_open_tok[ws].get("开源", 0)
        tc = weekly_open_tok[ws].get("闭源", 0)
        tx = weekly_open_tok[ws].get("其他长尾", 0)
        tt = to + tc + tx
        ro = weekly_open_rev[ws].get("开源", 0)
        rc = weekly_open_rev[ws].get("闭源", 0)
        rx = weekly_open_rev[ws].get("其他长尾", 0)
        rt = ro + rc + rx

        def sh(a, b):
            return f"{(a / b * 100 if b else 0):.4f}"

        w.writerow(
            [
                ws.isoformat(), we.isoformat(), nd, int(nd == 7),
                f"{to:.0f}", f"{tc:.0f}", f"{tx:.0f}",
                sh(to, tt), sh(tc, tt), sh(tx, tt),
                f"{ro:.2f}", f"{rc:.2f}", f"{rx:.2f}",
                sh(ro, rt), sh(rc, rt), sh(rx, rt),
            ]
        )

complete_weeks = [ws for ws in week_starts if len(weekly_days[ws]) == 7]
print("n weeks", len(week_starts), "complete", len(complete_weeks))
print("unique unmatched", len(match_fail), match_fail.most_common(8))
all_tok = catalog_priced_tokens + zero_price_tokens + vwap_tokens
print(
    f"priced={catalog_priced_tokens/1e12:.1f}T zero={zero_price_tokens/1e12:.1f}T vwap={vwap_tokens/1e12:.1f}T total={all_tok/1e12:.1f}T"
)
print("latest complete week_start", complete_weeks[-1], "end", complete_weeks[-1] + timedelta(days=6))
for ws in complete_weeks[-8:]:
    t = weekly_total_tok[ws]
    r = weekly_total_rev[ws]
    print(
        f"{ws} tokens_T={t/1e12:.2f} rev_M={r/1e6:.2f} open%={weekly_open_tok[ws].get('开源',0)/t*100:.1f} closed%={weekly_open_tok[ws].get('闭源',0)/t*100:.1f}"
    )
    top = sorted(weekly_rev[ws].items(), key=lambda x: -x[1])[:5]
    print("  rev", [(p, f"${v/1e6:.2f}M") for p, v in top])

prev = None
print("WOW:")
for ws in complete_weeks[-12:]:
    t = weekly_total_tok[ws]
    r = weekly_total_rev[ws]
    if prev:
        print(f"  {ws} tok={(t-prev[0])/prev[0]*100:+.2f}% rev={(r-prev[1])/prev[1]*100:+.2f}%")
    prev = (t, r)

# incomplete trailing if any
trailing = [ws for ws in week_starts if len(weekly_days[ws]) < 7]
print("incomplete weeks", [(ws.isoformat(), len(weekly_days[ws])) for ws in trailing])

embed = {
    "asof_utc": "2026-11-04T00:31:03Z",
    "asof_shanghai": "2026-11-04 08:31 Asia/Shanghai",
    "data_start": min(day_rows),
    "data_end": max(day_rows),
    "providers": PROVIDER_ORDER,
    "revenue_formula": "tokens * (0.9*0.5*input + 0.1*output) $/token; :free/stealth/typesafe=0; other/unmatched=0.5*day_VWAP",
    "weeks": [],
}
for ws in week_starts:
    nd = len(weekly_days[ws])
    we = ws + timedelta(days=6)
    t = weekly_total_tok[ws]
    r = weekly_total_rev[ws]
    embed["weeks"].append(
        {
            "week_start": ws.isoformat(),
            "week_end": we.isoformat(),
            "n_days": nd,
            "complete": nd == 7,
            "tokens_by_provider": {p: weekly_tokens[ws].get(p, 0) for p in PROVIDER_ORDER},
            "revenue_by_provider": {p: weekly_rev[ws].get(p, 0) for p in PROVIDER_ORDER},
            "total_tokens": t,
            "total_revenue": r,
            "open_tokens": {
                "开源": weekly_open_tok[ws].get("开源", 0),
                "闭源": weekly_open_tok[ws].get("闭源", 0),
                "其他长尾": weekly_open_tok[ws].get("其他长尾", 0),
            },
            "open_revenue": {
                "开源": weekly_open_rev[ws].get("开源", 0),
                "闭源": weekly_open_rev[ws].get("闭源", 0),
                "其他长尾": weekly_open_rev[ws].get("其他长尾", 0),
            },
        }
    )
prev = None
for w in embed["weeks"]:
    if prev and prev["total_tokens"]:
        w["tokens_wow_pct"] = (w["total_tokens"] - prev["total_tokens"]) / prev["total_tokens"] * 100
        w["revenue_wow_pct"] = (
            (w["total_revenue"] - prev["total_revenue"]) / prev["total_revenue"] * 100
            if prev["total_revenue"]
            else None
        )
    else:
        w["tokens_wow_pct"] = None
        w["revenue_wow_pct"] = None
    prev = w

with open(ROOT / "weekly_embed.json", "w") as f:
    json.dump(embed, f)

# methodology notes
notes = f"""# OpenRouter 周度复刻：口径与假设

## 数据源
- Endpoint: `GET https://openrouter.ai/api/v1/datasets/rankings-daily?start_date=&end_date=`
- Auth: Bearer token from box file `openrouter_api_key.txt`（不入库、不进 Page）
- Window: 2025-10-01 → 2026-11-03（UTC 完整日；拉取时 Asia/Shanghai 为 2026-11-04）
- Chunks: ≤30 天；原始 JSON 存于 `daily_rankings_raw/`
- Models catalog: `GET /api/v1/models` → `models_catalog.json`（定价与匹配）

## 周聚合
- 周界：周一–周日 UTC（与幻灯片横轴周一标签对齐：`week_start`）
- 完整周：恰好 7 个 UTC 日才计入 headline 完整周；trailing 不足 7 日标 incomplete
- 最新完整周：`{complete_weeks[-1].isoformat()}` → `{(complete_weeks[-1]+timedelta(days=6)).isoformat()}`

## Provider 映射（author 前缀）
DeepSeek / OpenAI / Anthropic / Google / Meta / 智谱(z-ai,zhipu) / 腾讯(tencent) /
阶跃星辰(stepfun) / Kimi(moonshotai) / 小米(xiaomi) / 其余+API `other` → Other

## Token
- 直接加总 `total_tokens`（字符串整数）
- 每日约 top-50 模型 + `other` 残差行

## Fitted revenue（夏总「量×价」；对齐 jimmyresearch 公开口径）
```
revenue ≈ tokens × (0.9 × 0.5 × input_price + 0.1 × output_price)
```
- catalog `pricing.prompt/completion` 为 **$/token**
- 90% input / 10% output（rankings-daily 无 prompt/completion 拆分）
- **50% input-price discount**：jimmyresearch 对 input 的有效价/缓存折扣代理
- `:free` 后缀、stealth/typesafe、非正定价 → **$0**
- 无匹配或 API `other`：当日正价模型 VWAP × **0.5**（长尾更便宜假设）

## 开源 / 闭源 / 其他长尾
- 闭源：OpenAI（除 gpt-oss）、Anthropic、Google Gemini、xAI、Cohere、Moonshot/Kimi 等
- 开源：DeepSeek、Meta、Qwen、Mistral、NVIDIA、智谱/腾讯/阶跃/小米/Minimax、Gemma、`:free`、有 HF id 等
- 其他长尾：API `other` 行 + 未归类

## 与幻灯片差异（重要）
1. **Token 量级对齐**：最新完整周约 **{weekly_total_tok[complete_weeks[-1]]/1e12:.1f}T**，与幻灯片峰值量级（~180T）及 jimmyresearch（~193.6T）一致；9 月底后增速放缓/走平的叙事可复现。
2. **Fitted 流水量级**：本复刻最新完整周约 **${weekly_total_rev[complete_weeks[-1]]/1e6:.1f}M**，接近 jimmyresearch 公开页（~$91M / 193.6T），**高于**晨会截图 Y 轴（~$30–35M）。截图可能使用更保守定价、不同折扣、或子集口径；趋势（Anthropic 高 ARPU、量平而价侧亦走平）仍同向。
3. **历史定价**：一律用 **当前** catalog 价回填历史量 → 早期周收入不可作精确回溯，只作相对结构参考。
4. **开闭源**：启发式作者/HF/免费标签，未必与幻灯片内部表一致；token 开源占比偏高（DeepSeek 等），revenue 闭源占比更高（Anthropic/OpenAI 单价）。
5. **无 CUAM/汇添富品牌**：本 Page 为方法论复刻，不附原幻灯片品牌元素。

## 关键数字（完整周）
"""
prev = None
for ws in complete_weeks[-10:]:
    t = weekly_total_tok[ws]
    r = weekly_total_rev[ws]
    line = f"- {ws} → {ws+timedelta(days=6)} | tokens={t/1e12:.2f}T | rev=${r/1e6:.2f}M"
    if prev:
        line += f" | tok WoW={(t-prev[0])/prev[0]*100:+.2f}% | rev WoW={(r-prev[1])/prev[1]*100:+.2f}%"
    notes += line + "\n"
    prev = (t, r)

notes += f"""
## 文件
- `daily_rankings_raw/` / `all_rankings.jsonl`
- `models_catalog.json`
- `weekly_tokens_by_provider.csv`
- `weekly_revenue_by_provider.csv`
- `weekly_wow.csv`
- `open_closed_weekly.csv`
- `weekly_embed.json`
- `methodology_notes.md`

## Vault
用户保险库中有 OpenRouter 登录（ggcc1991@gmail.com）；本任务拉取使用 box 内 key 文件。
"""
(ROOT / "methodology_notes.md").write_text(notes)
print("wrote methodology_notes.md")
print("DONE")
