/**
 * 数据端口契约：与 marketEmotion.js 中 requestTushare(apiName, ...) 的约定对齐。
 * Provider 必须返回「字段名 = Tushare 风格」的 plain object 数组。
 */

export const MARKET_APIS = Object.freeze({
  trade_cal: {
    requiredParams: ['start_date', 'end_date'],
    rowFields: ['cal_date', 'is_open'],
  },
  stock_basic: {
    requiredParams: [],
    rowFields: ['ts_code', 'name'],
  },
  daily: {
    requiredParams: ['trade_date'],
    rowFields: [
      'ts_code',
      'trade_date',
      'open',
      'high',
      'low',
      'close',
      'pre_close',
      'vol',
      'amount',
      'pct_chg',
    ],
  },
  index_daily: {
    requiredParams: ['ts_code'],
    rowFields: ['ts_code', 'trade_date', 'close', 'pre_close', 'vol', 'amount'],
  },
  stk_limit: {
    requiredParams: ['trade_date'],
    rowFields: ['ts_code', 'trade_date', 'up_limit', 'down_limit'],
    optional: true,
  },
})

/** ts_code → 东财 secid */
export function tsCodeToEmSecid(tsCode) {
  const [code, market] = String(tsCode).split('.')
  if (!code) return null
  // 指数：399xxx 深市；000xxx 指数多为沪市（000300/000852）
  if (market === 'SH' || code.startsWith('5') || code.startsWith('6') || code.startsWith('9')) {
    return `1.${code}`
  }
  if (market === 'SZ' || code.startsWith('0') || code.startsWith('3')) {
    return `0.${code}`
  }
  return `1.${code}`
}

export function codeToTsCode(code, marketHint) {
  const c = String(code).padStart(6, '0')
  if (marketHint === 'SH' || marketHint === 1 || c.startsWith('6') || c.startsWith('5') || c.startsWith('9')) {
    return `${c}.SH`
  }
  return `${c}.SZ`
}

export function ymdFromEmDate(dateStr) {
  // '2026-10-23' → '20261023'
  return String(dateStr).replace(/-/g, '').slice(0, 8)
}
