import axios from 'axios'
import https from 'node:https'

const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
const agent = new https.Agent({ keepAlive: true, maxSockets: 64, timeout: 20_000 })

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

async function getJson(url, { retries = 3 } = {}) {
  let lastError = null
  for (let attempt = 1; attempt <= retries; attempt += 1) {
    try {
      const response = await axios.get(url, {
        timeout: 20_000,
        httpsAgent: agent,
        headers: {
          'User-Agent': UA,
          Referer: 'https://vip.stock.finance.sina.com.cn/',
          Accept: '*/*',
        },
        transformResponse: [(data) => data],
        validateStatus: (s) => s >= 200 && s < 500,
      })
      if (response.status >= 400) throw new Error(`HTTP ${response.status}`)
      const text = String(response.data || '').trim()
      if (!text) throw new Error('empty body')
      return JSON.parse(text)
    } catch (error) {
      lastError = error
      if (attempt < retries) await sleep(200 * 2 ** (attempt - 1) + Math.floor(Math.random() * 100))
    }
  }
  throw lastError
}

export async function fetchSinaHsACount() {
  const raw = await getJson(
    'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount?node=hs_a',
  )
  return Number(raw)
}

export async function fetchSinaHsAPage(page, num = 100) {
  const url =
    'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData' +
    `?page=${page}&num=${num}&sort=symbol&asc=1&node=hs_a&symbol=&_s_r_a=page`
  const rows = await getJson(url)
  return Array.isArray(rows) ? rows : []
}

export async function fetchSinaHsAAll({ pageSize = 100, concurrency = 8 } = {}) {
  const total = await fetchSinaHsACount()
  const pages = Math.max(1, Math.ceil(total / pageSize))
  const results = new Array(pages)
  let next = 1

  async function worker() {
    while (true) {
      const page = next
      next += 1
      if (page > pages) return
      results[page - 1] = await fetchSinaHsAPage(page, pageSize)
    }
  }

  await Promise.all(Array.from({ length: Math.min(concurrency, pages) }, () => worker()))
  return results.flat().filter(Boolean)
}

export async function fetchSinaKline(symbol, datalen = 12) {
  const url =
    'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData' +
    `?symbol=${encodeURIComponent(symbol)}&scale=240&ma=no&datalen=${datalen}`
  const rows = await getJson(url, { retries: 4 })
  return Array.isArray(rows) ? rows : []
}

export async function mapPool(items, concurrency, mapper) {
  const results = new Array(items.length)
  let cursor = 0
  let failures = 0

  async function worker() {
    while (true) {
      const index = cursor
      cursor += 1
      if (index >= items.length) return
      try {
        results[index] = await mapper(items[index], index)
      } catch {
        failures += 1
        results[index] = null
      }
    }
  }

  await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, () => worker()))
  return { results, failures }
}

export function sinaSymbolToTsCode(symbol) {
  const s = String(symbol || '')
  if (s.startsWith('sh')) return `${s.slice(2)}.SH`
  if (s.startsWith('sz')) return `${s.slice(2)}.SZ`
  return null
}

export function tsCodeToSinaSymbol(tsCode) {
  const [code, market] = String(tsCode).split('.')
  if (!code) return null
  if (market === 'SH') return `sh${code}`
  if (market === 'SZ') return `sz${code}`
  if (code.startsWith('6') || code.startsWith('5') || code.startsWith('9')) return `sh${code}`
  return `sz${code}`
}
