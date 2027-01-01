import { MarketDataError } from '../errors.js'
import { codeToTsCode, tsCodeToEmSecid, ymdFromEmDate } from '../contract.js'
import {
  CLIST_HOSTS,
  KLINE_HOSTS,
  buildClistUrl,
  buildKlineUrl,
  createRateLimiter,
  emGetJson,
  isEmPush2Dead,
  markEmPush2Dead,
} from './client.js'
import { readDailyCache, writeDailyCache, readListingMeta, writeListingMeta } from './dailyCache.js'
import {
  fetchSinaHsAAll,
  fetchSinaKline,
  mapPool,
  sinaSymbolToTsCode,
  tsCodeToSinaSymbol,
} from './sinaClient.js'
import { fetchTencentIndexKline } from './tencentClient.js'

const A_SHARE_FS = 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23'

function parseEmKlines(payload, tsCode) {
  const klines = payload?.data?.klines
  if (!Array.isArray(klines) || !klines.length) return []
  return klines.map((line) => {
    const parts = String(line).split(',')
    const tradeDate = ymdFromEmDate(parts[0])
    const open = Number(parts[1])
    const close = Number(parts[2])
    const high = Number(parts[3])
    const low = Number(parts[4])
    const vol = Number(parts[5])
    const amount = Number(parts[6])
    const pctChg = Number(parts[8])
    const preClose =
      Number.isFinite(pctChg) && pctChg !== -100 ? close / (1 + pctChg / 100) : open
    return {
      ts_code: tsCode,
      trade_date: tradeDate,
      open,
      high,
      low,
      close,
      pre_close: preClose,
      vol,
      amount,
      pct_chg: pctChg,
    }
  })
}

function isMainBoardSymbol(symbol, code) {
  if (!symbol?.startsWith('sh') && !symbol?.startsWith('sz')) return false
  const c = String(code || '')
  if (c.startsWith('4') || c.startsWith('8') || c.startsWith('92')) return false
  return true
}

function mapSinaSpotToDaily(item, tradeDate) {
  const tsCode = sinaSymbolToTsCode(item.symbol)
  const close = Number(item.trade)
  const preClose = Number(item.settlement)
  const pct =
    Number.isFinite(Number(item.changepercent))
      ? Number(item.changepercent)
      : preClose
        ? ((close - preClose) / preClose) * 100
        : 0
  return {
    ts_code: tsCode,
    trade_date: tradeDate,
    open: Number(item.open),
    high: Number(item.high),
    low: Number(item.low),
    close,
    pre_close: preClose,
    vol: Number(item.volume) / 100, // 股 → 手（与常见日线口径接近；算法不依赖精确手数）
    amount: Number(item.amount),
    pct_chg: pct,
    name: item.name,
  }
}

function limitPctFor(tsCode, name = '') {
  const code = String(tsCode).split('.')[0]
  if (name.includes('ST')) return 0.05
  if (code.startsWith('300') || code.startsWith('301') || code.startsWith('688')) return 0.2
  return 0.1
}

function roundPrice(value) {
  return Math.round(Number(value) * 100) / 100
}

/** 上市前 5 个交易日无涨跌幅限制：listing.json 记录各新股前 5 个交易日；现货名称 N/C 前缀兜底 */
function isNoLimitNewStock(row, listing) {
  const first5 = listing?.[row.ts_code]
  if (Array.isArray(first5) && first5.includes(row.trade_date)) return true
  return /^[NC]/.test(String(row.name || ''))
}

function synthesizeLimitRows(dailyRows) {
  const listing = readListingMeta()
  return dailyRows
    .filter((row) => Number(row.pre_close) > 0)
    .map((row) => {
      const pre = Number(row.pre_close)
      if (isNoLimitNewStock(row, listing)) {
        // 无限制：给出不可达的涨跌停价，使其不计涨停/跌停/炸板/连板（对齐 Tushare 无涨跌停约束）
        return { ts_code: row.ts_code, trade_date: row.trade_date, up_limit: roundPrice(pre * 1000), down_limit: 0.0001, no_limit: true }
      }
      const pct = limitPctFor(row.ts_code, row.name || '')
      return {
        ts_code: row.ts_code,
        trade_date: row.trade_date,
        up_limit: roundPrice(pre * (1 + pct)),
        down_limit: roundPrice(pre * (1 - pct)),
      }
    })
}


/** 沪深交易所常见休市日（含周末落在假期内的日期）；用于日 K 尚未覆盖的前瞻日历补齐 */
const CN_A_SHARE_REST_DAYS = new Set([
  // 2026
  '20260101','20260102','20260103',
  '20260215','20260216','20260217','20260218','20260219','20260220','20260221','20260222','20260223',
  '20260404','20260405','20260406',
  '20260501','20260502','20260503','20260504','20260505',
  '20260619','20260620','20260621',
  '20260925','20260926','20260927',
  '20261001','20261002','20261003','20261004','20261005','20261006','20261007',
])

function ymdAddDays(ymd, delta) {
  const dt = new Date(Date.UTC(+ymd.slice(0, 4), +ymd.slice(4, 6) - 1, +ymd.slice(6, 8)))
  dt.setUTCDate(dt.getUTCDate() + delta)
  const y = dt.getUTCFullYear()
  const m = `${dt.getUTCMonth() + 1}`.padStart(2, '0')
  const d = `${dt.getUTCDate()}`.padStart(2, '0')
  return `${y}${m}${d}`
}

/** 在指数日 K 序列之后，按周一至周五补齐到 end（跳过 CN_A_SHARE_REST_DAYS）；不删除、不改写已有日期 */
function extendTradeCalForward(rows, start, end) {
  const byDate = new Map(rows.map((r) => [r.cal_date, r]))
  const sorted = [...byDate.keys()].sort()
  let cursor = sorted.length ? ymdAddDays(sorted[sorted.length - 1], 1) : start
  while (cursor <= end) {
    if (!byDate.has(cursor)) {
      const dt = new Date(Date.UTC(+cursor.slice(0, 4), +cursor.slice(4, 6) - 1, +cursor.slice(6, 8)))
      const dow = dt.getUTCDay() // 0 Sun .. 6 Sat
      const isWeekday = dow >= 1 && dow <= 5
      if (isWeekday && !CN_A_SHARE_REST_DAYS.has(cursor) && cursor >= start) {
        byDate.set(cursor, { cal_date: cursor, is_open: 1 })
      }
    }
    cursor = ymdAddDays(cursor, 1)
  }
  return [...byDate.values()].sort((a, b) => a.cal_date.localeCompare(b.cal_date))
}

export function createEastmoneyProvider(config = {}) {
  const ut = config.emUt || process.env.EM_UT || 'fa5fd1943c7b386f172d6893dbfba10b'
  const minIntervalMs = Number(config.emMinIntervalMs || process.env.EM_MIN_INTERVAL_MS || 200)
  const schedule = createRateLimiter(minIntervalMs)
  const klineConcurrency = Number(process.env.SINA_KLINE_CONCURRENCY || 48)
  /** @type {Map<string, any>} */
  const memory = new Map()
  let backendNote = 'auto'
  let warmPromise = null

  async function withCache(key, ttlMs, loader) {
    const hit = memory.get(key)
    if (hit && hit.expireAt > Date.now()) return hit.value
    const value = await loader()
    memory.set(key, { value, expireAt: Date.now() + ttlMs })
    return value
  }

  async function tryEmKline(tsCode, { beg, end, lmt = 120 } = {}) {
    if (isEmPush2Dead()) return null
    const secid = tsCodeToEmSecid(tsCode)
    if (!secid) return null
    let sawTransportError = false
    for (const host of KLINE_HOSTS) {
      try {
        const url = buildKlineUrl(host, { secid, ut, beg, end, lmt })
        const payload = await schedule(() => emGetJson(url, { retries: 1, timeoutMs: 4_000 }))
        if (payload?.rc && payload.rc !== 0) continue
        const rows = parseEmKlines(payload, tsCode)
        if (rows.length) {
          backendNote = 'eastmoney-push2his'
          return rows
        }
      } catch (error) {
        sawTransportError = true
        // fall through hosts
      }
    }
    if (sawTransportError) markEmPush2Dead('kline hosts unreachable')
    return null
  }

  async function fetchIndexBars(tsCode, { beg, end, lmt = 120 } = {}) {
    const emRows = await tryEmKline(tsCode, { beg, end, lmt })
    if (emRows?.length) return emRows
    // 腾讯单次 lmt 过大易空返回；日历跨度用上限封顶
    const qqLmt = Math.min(Math.max(lmt || 120, 120), 800)
    const qqRows = await fetchTencentIndexKline(tsCode, { lmt: qqLmt })
    backendNote = 'tencent-kline'
    let rows = qqRows
    if (beg) rows = rows.filter((r) => r.trade_date >= beg)
    if (end) rows = rows.filter((r) => r.trade_date <= end)
    return rows
  }

  async function tryEmClistAll() {
    if (isEmPush2Dead()) return null
    const pageSize = 100
    let page = 1
    let total = Infinity
    const rows = []
    while ((page - 1) * pageSize < total) {
      let pageRows = null
      let pageTransportFail = false
      for (const host of CLIST_HOSTS) {
        try {
          const url = buildClistUrl(host, { pn: page, pz: pageSize, fs: A_SHARE_FS })
          const payload = await schedule(() => emGetJson(url, { retries: 1, timeoutMs: 4_000 }))
          if (payload?.rc && payload.rc !== 0) continue
          total = Number(payload?.data?.total || 0)
          const diff = payload?.data?.diff
          pageRows = Array.isArray(diff)
            ? diff
            : diff && typeof diff === 'object'
              ? Object.values(diff)
              : []
          break
        } catch {
          pageTransportFail = true
          // next host
        }
      }
      if (!pageRows) {
        if (pageTransportFail || page === 1) markEmPush2Dead('clist hosts unreachable')
        return null
      }
      rows.push(...pageRows)
      if (!pageRows.length) break
      page += 1
      if (page > 80) break
    }
    backendNote = 'eastmoney-clist'
    return rows
  }

  function mapEmClistToDaily(item, tradeDate) {
    const tsCode = codeToTsCode(item.f12, item.f13)
    return {
      ts_code: tsCode,
      trade_date: tradeDate,
      open: Number(item.f17),
      high: Number(item.f15),
      low: Number(item.f16),
      close: Number(item.f2),
      pre_close: Number(item.f18),
      vol: Number(item.f5),
      amount: Number(item.f6),
      pct_chg: Number(item.f3),
      name: item.f14,
    }
  }

  async function fetchLatestSpotDaily() {
    const latestDate = await getLatestTradeDate()
    const emRaw = await tryEmClistAll()
    if (emRaw?.length) {
      const rows = emRaw
        .map((item) => mapEmClistToDaily(item, latestDate))
        .filter((row) => row.ts_code && Number.isFinite(row.close) && row.close > 0)
      writeDailyCache(latestDate, rows)
      return { tradeDate: latestDate, rows }
    }

    console.warn('[provider] eastmoney clist 不可用，回退新浪 Market_Center hs_a')
    const raw = await fetchSinaHsAAll({ concurrency: 8 })
    backendNote = 'sina-hs_a'
    const rows = raw
      .filter((item) => isMainBoardSymbol(item.symbol, item.code))
      .map((item) => mapSinaSpotToDaily(item, latestDate))
      .filter((row) => row.ts_code && Number.isFinite(row.close) && row.close > 0)
    writeDailyCache(latestDate, rows)
    return { tradeDate: latestDate, rows }
  }

  async function getLatestTradeDate() {
    const bars = await fetchIndexBars('399300.SZ', { lmt: 8 })
    return bars.at(-1)?.trade_date || null
  }

  async function warmHistoricalFromKlines(neededDates, seedRows) {
    const missing = neededDates.filter((d) => !readDailyCache(d)?.length)
    if (!missing.length) return

    const symbols = [
      ...new Set(
        seedRows
          .map((row) => tsCodeToSinaSymbol(row.ts_code))
          .filter(Boolean),
      ),
    ]
    console.warn(
      `[provider] 预热历史日线(缺 ${missing.join(',')})，标的 ${symbols.length}，并发 ${klineConcurrency}；K线窗口内交易日将一并落盘`,
    )

    /** @type {Map<string, any[]>} */
    const byDate = new Map()
    const listingUpdates = {}
    const { failures } = await mapPool(symbols, klineConcurrency, async (symbol) => {
      const datalen = Number(process.env.SINA_KLINE_DATALEN || 16)
      const bars = await fetchSinaKline(symbol, datalen)
      const tsCode = sinaSymbolToTsCode(symbol)
      // 前复权收盘（腾讯 qfq）用于推导除权后前收：pre_adj = rawClose * qfqPrev / qfqClose
      let qfq = new Map()
      try {
        const qRows = await fetchTencentIndexKline(tsCode, { lmt: Math.max(datalen + 5, 30) })
        qfq = new Map(qRows.map((r) => [r.trade_date, Number(r.close)]))
      } catch {
        // 无复权数据时退回原始前收
      }
      if (bars.length && bars.length < datalen) {
        listingUpdates[tsCode] = bars.slice(0, 5).map((b) => ymdFromEmDate(b.day))
      }
      for (let i = 0; i < bars.length; i += 1) {
        const bar = bars[i]
        const tradeDate = ymdFromEmDate(bar.day)
        if (!byDate.has(tradeDate)) byDate.set(tradeDate, [])
        const close = Number(bar.close)
        const open = Number(bar.open)
        const high = Number(bar.high)
        const low = Number(bar.low)
        const vol = Number(bar.volume)
        const prev = bars[i - 1]
        let preClose = prev ? Number(prev.close) : open
        if (prev) {
          const qc = qfq.get(tradeDate)
          const qp = qfq.get(ymdFromEmDate(prev.day))
          if (qc > 0 && qp > 0) {
            const adj = roundPrice((close * qp) / qc)
            // 仅在差异超过 1 分钱时采用（除权除息日），避免复权舍入噪声
            if (Math.abs(adj - preClose) > 0.011) preClose = adj
          }
        }
        const pct_chg = preClose ? ((close - preClose) / preClose) * 100 : 0
        byDate.get(tradeDate).push({
          ts_code: tsCode,
          trade_date: tradeDate,
          open,
          high,
          low,
          close,
          pre_close: preClose,
          vol: vol / 100,
          amount: 0,
          pct_chg,
        })
      }
      return true
    })

    writeListingMeta({ ...readListingMeta(), ...listingUpdates })
    const latest = await getLatestTradeDate()
    for (const [tradeDate, rows] of byDate.entries()) {
      // 已有「最新日现货」缓存时不覆盖（现货含 amount/name，更完整）
      if (tradeDate === latest && readDailyCache(tradeDate)?.length) continue
      // 上市未满窗的股票会让早期日期行数极少，跳过避免污染缓存
      if (rows.length < 1000) continue
      writeDailyCache(tradeDate, rows)
    }
    console.warn(`[provider] 历史日线预热完成，dates=${[...byDate.keys()].sort().join(',')} failures=${failures}`)
  }

  async function ensureDailyForDates(dates) {
    const latest = await fetchLatestSpotDaily()
    const needed = [...new Set(dates.filter(Boolean))]
    const stillMissing = needed.filter((d) => d !== latest.tradeDate && !readDailyCache(d)?.length)
    if (stillMissing.length) {
      if (!warmPromise) {
        warmPromise = warmHistoricalFromKlines(needed, latest.rows).finally(() => {
          warmPromise = null
        })
      }
      await warmPromise
    }
    return latest
  }

  async function getDailyRowsForDate(tradeDate) {
    const cached = readDailyCache(tradeDate)
    if (cached?.length) return cached

    const latest = await ensureDailyForDates([tradeDate])
    if (tradeDate === latest.tradeDate) return latest.rows

    const again = readDailyCache(tradeDate)
    if (again?.length) return again

    throw new MarketDataError(
      'daily',
      `无法获得 ${tradeDate} 全市场日线（缓存未命中且预热失败）`,
      { type: 'api_error', statusCode: 409 },
    )
  }

  async function request(apiName, params = {}, _fields = '', { ttlMs = 30_000 } = {}) {
    const cacheKey = `${apiName}:${JSON.stringify(params)}`
    return withCache(cacheKey, ttlMs, async () => {
      if (apiName === 'trade_cal') {
        const start = params.start_date || '19900101'
        const end = params.end_date || '20991231'
        // 粗估交易日数：日历天数 * 0.75，最低 120，最高 800
        const startMs = Date.UTC(+start.slice(0, 4), +start.slice(4, 6) - 1, +start.slice(6, 8))
        const endMs = Date.UTC(+end.slice(0, 4), +end.slice(4, 6) - 1, +end.slice(6, 8))
        const daySpan = Math.max(1, Math.round((endMs - startMs) / 86400000) + 1)
        const lmt = Math.min(800, Math.max(120, Math.ceil(daySpan * 0.8)))
        const bars = await fetchIndexBars('399300.SZ', { beg: start, end, lmt })
        const fromBars = bars
          .filter((b) => b.trade_date >= start && b.trade_date <= end)
          .map((b) => ({ cal_date: b.trade_date, is_open: 1 }))
        // 指数日 K 在开盘前不含「今日」：用工作日向前补齐到 end（跳过周末与已知休市），不改写已有 K 线日期
        return extendTradeCalForward(fromBars, start, end)
      }

      if (apiName === 'stock_basic') {
        const latest = await fetchLatestSpotDaily()
        return latest.rows.map((row) => ({
          ts_code: row.ts_code,
          name: row.name || row.ts_code,
        }))
      }

      if (apiName === 'index_daily') {
        const tsCode = params.ts_code
        const bars = await fetchIndexBars(tsCode, {
          beg: params.start_date,
          end: params.end_date,
          lmt: 500,
        })
        return bars.map((b) => ({
          ts_code: tsCode,
          trade_date: b.trade_date,
          close: b.close,
          pre_close: b.pre_close,
          vol: b.vol,
          amount: b.amount,
        }))
      }

      if (apiName === 'daily') {
        const tradeDate = params.trade_date
        if (!tradeDate) {
          throw new MarketDataError('daily', '缺少 trade_date', { statusCode: 400 })
        }
        const cached = readDailyCache(tradeDate)
        if (cached?.length) return cached

        const latestDate = await getLatestTradeDate()
        if (tradeDate === latestDate) {
          const latest = await fetchLatestSpotDaily()
          return latest.rows
        }

        await ensureDailyForDates([tradeDate, latestDate])
        return getDailyRowsForDate(tradeDate)
      }

      if (apiName === 'stk_limit') {
        const tradeDate = params.trade_date
        let dailyRows = readDailyCache(tradeDate)
        if (!dailyRows?.length) {
          dailyRows = await getDailyRowsForDate(tradeDate)
        }
        return synthesizeLimitRows(dailyRows)
      }

      throw new MarketDataError(apiName, `eastmoney provider 未实现接口 ${apiName}`)
    })
  }

  return {
    name: 'eastmoney',
    getBackendNote: () => backendNote,
    request,
    ensureReady() {},
  }
}
