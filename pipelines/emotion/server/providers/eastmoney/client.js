import axios from 'axios'
import https from 'node:https'

const DEFAULT_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

const KLINE_HOSTS = [
  'push2his.eastmoney.com',
  'push2delay.eastmoney.com',
  '91.push2his.eastmoney.com',
]

const CLIST_HOSTS = [
  'push2.eastmoney.com',
  'push2delay.eastmoney.com',
  '82.push2.eastmoney.com',
]

const agent = new https.Agent({
  keepAlive: true,
  maxSockets: 6,
  timeout: 20_000,
})

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * 简易限流：全局最小间隔 + 失败指数退避。
 */

/** Process-sticky: after EM push2* fails once, skip for rest of process (box SSL/502). */
let emStickyDead =
  String(process.env.EM_SKIP_PUSH2 || '').trim().toLowerCase() === '1' ||
  String(process.env.EM_SKIP_PUSH2 || '').trim().toLowerCase() === 'true' ||
  String(process.env.EM_SKIP_PUSH2 || '').trim().toLowerCase() === 'yes'

let emDeadReason = emStickyDead ? 'EM_SKIP_PUSH2' : ''

export function isEmPush2Dead() {
  return emStickyDead
}

export function markEmPush2Dead(reason = 'unreachable') {
  if (emStickyDead) return
  emStickyDead = true
  emDeadReason = String(reason || 'unreachable').slice(0, 160)
  console.warn(`[provider] eastmoney push2 sticky-skip: ${emDeadReason}`)
}

export function emPush2DeadReason() {
  return emDeadReason
}

export function createRateLimiter(minIntervalMs = 200) {
  let chain = Promise.resolve()
  let lastAt = 0

  return function schedule(fn) {
    const run = chain.then(async () => {
      const wait = Math.max(0, minIntervalMs - (Date.now() - lastAt))
      if (wait) await sleep(wait)
      lastAt = Date.now()
      return fn()
    })
    chain = run.catch(() => {})
    return run
  }
}

function resolveAxiosProxy() {
  const raw = process.env.EM_HTTP_PROXY || process.env.HTTPS_PROXY || process.env.HTTP_PROXY || ''
  if (!raw) return false
  try {
    const u = new URL(raw)
    return {
      host: u.hostname,
      port: Number(u.port || (u.protocol === 'https:' ? 443 : 80)),
      protocol: u.protocol.replace(':', ''),
    }
  } catch {
    return false
  }
}

export async function emGetJson(url, { timeoutMs = 20_000, retries = 3 } = {}) {
  let lastError = null
  const proxy = resolveAxiosProxy()

  for (let attempt = 1; attempt <= retries; attempt += 1) {
    try {
      const response = await axios.get(url, {
        timeout: timeoutMs,
        httpsAgent: proxy ? undefined : agent,
        proxy,
        headers: {
          'User-Agent': DEFAULT_UA,
          Referer: 'https://quote.eastmoney.com/',
          Accept: '*/*',
        },
        // 东财偶发返回 JSONP；此处默认纯 JSON
        transformResponse: [(data) => data],
        validateStatus: (s) => s >= 200 && s < 500,
      })

      if (response.status >= 400) {
        throw new Error(`HTTP ${response.status}`)
      }

      let text = String(response.data || '')
      const jsonStart = text.indexOf('{')
      const jsonEnd = text.lastIndexOf('}')
      if (jsonStart >= 0 && jsonEnd > jsonStart) {
        text = text.slice(jsonStart, jsonEnd + 1)
      }
      return JSON.parse(text)
    } catch (error) {
      lastError = error
      if (attempt === retries) break
      await sleep(300 * 2 ** (attempt - 1) + Math.floor(Math.random() * 120))
    }
  }

  throw lastError
}

export function buildKlineUrl(host, { secid, ut, beg, end, lmt = 120 }) {
  const params = new URLSearchParams({
    secid,
    ut: ut || 'fa5fd1943c7b386f172d6893dbfba10b',
    fields1: 'f1,f2,f3,f4,f5,f6',
    fields2: 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
    klt: '101',
    fqt: '1',
    end: end || '20500101',
    lmt: String(lmt),
  })
  if (beg) params.set('beg', beg)
  return `https://${host}/api/qt/stock/kline/get?${params}`
}

export function buildClistUrl(host, { pn, pz, fields, fs }) {
  const params = new URLSearchParams({
    pn: String(pn),
    pz: String(pz),
    po: '1',
    np: '1',
    fltt: '2',
    invt: '2',
    fid: 'f3',
    fs:
      fs ||
      'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048',
    fields:
      fields ||
      'f12,f13,f14,f2,f3,f5,f6,f15,f16,f17,f18',
  })
  return `https://${host}/api/qt/clist/get?${params}`
}

export { KLINE_HOSTS, CLIST_HOSTS }
