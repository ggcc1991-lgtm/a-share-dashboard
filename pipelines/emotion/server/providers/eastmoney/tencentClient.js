import axios from 'axios'
import https from 'node:https'
import { ymdFromEmDate } from '../contract.js'

const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
const agent = new https.Agent({ keepAlive: true, maxSockets: 16, timeout: 20_000 })

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

function tsCodeToQqSymbol(tsCode) {
  const [code, market] = String(tsCode).split('.')
  if (!code) return null
  // 指数：399300.SZ → sz399300；000852.SH → sh000852；000300.SH → sh000300
  if (market === 'SH') return `sh${code}`
  if (market === 'SZ') return `sz${code}`
  return code.startsWith('6') || code.startsWith('5') || code.startsWith('9') ? `sh${code}` : `sz${code}`
}

async function getJson(url, { retries = 3 } = {}) {
  let lastError = null
  for (let attempt = 1; attempt <= retries; attempt += 1) {
    try {
      const response = await axios.get(url, {
        timeout: 20_000,
        httpsAgent: agent,
        headers: { 'User-Agent': UA, Referer: 'https://finance.qq.com/' },
        transformResponse: [(data) => data],
        validateStatus: (s) => s >= 200 && s < 500,
      })
      if (response.status >= 400) throw new Error(`HTTP ${response.status}`)
      let text = String(response.data || '')
      const start = text.indexOf('{')
      const end = text.lastIndexOf('}')
      if (start >= 0 && end > start) text = text.slice(start, end + 1)
      return JSON.parse(text)
    } catch (error) {
      lastError = error
      if (attempt < retries) await sleep(250 * 2 ** (attempt - 1))
    }
  }
  throw lastError
}

/**
 * 腾讯日 K（优先 newfqkline，含成交额；失败回退 fqkline）
 * @returns rows with trade_date/open/high/low/close/pre_close/vol/amount/pct_chg
 */
export async function fetchTencentIndexKline(tsCode, { lmt = 120 } = {}) {
  const symbol = tsCodeToQqSymbol(tsCode)
  if (!symbol) return []

  const urls = [
    `https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param=${symbol},day,,,${lmt},qfq`,
    `https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=${symbol},day,,,${lmt},qfq`,
  ]

  let payload = null
  let lastError = null
  for (const url of urls) {
    try {
      payload = await getJson(url)
      if (payload) break
    } catch (error) {
      lastError = error
    }
  }
  if (!payload) throw lastError || new Error('tencent kline failed')

  const node = payload?.data?.[symbol]
  const day = node?.day || node?.qfqday || node?.hfqday
  if (!Array.isArray(day) || !day.length) return []

  const rows = day.map((parts) => {
    const tradeDate = ymdFromEmDate(parts[0])
    const open = Number(parts[1])
    const close = Number(parts[2])
    const high = Number(parts[3])
    const low = Number(parts[4])
    const vol = Number(parts[5])
    // newfqkline: [6]=obj [7]=pct [8]=amount(万元) → 对齐 Tushare 千元
    const pctChg = Number(parts[7])
    const amountWan = Number(parts[8])
    const amount = Number.isFinite(amountWan) ? amountWan * 10 : 0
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

  return rows
}

export { tsCodeToQqSymbol }
