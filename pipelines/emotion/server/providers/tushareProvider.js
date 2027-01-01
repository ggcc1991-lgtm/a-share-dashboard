import axios from 'axios'
import https from 'node:https'
import { MarketDataError, normalizeProviderErrorType } from './errors.js'

const MAX_NETWORK_ATTEMPTS = 3
const RETRY_BASE_DELAY_MS = 300
const TRANSIENT = new Set([
  'ECONNRESET', 'ECONNABORTED', 'ETIMEDOUT', 'ECONNREFUSED', 'EPIPE',
  'EAI_AGAIN', 'ENETUNREACH', 'EHOSTUNREACH', 'ERR_SOCKET_CONNECTION_TIMEOUT', 'UND_ERR_SOCKET',
])

function delay(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

function mapRows(fields = [], items = []) {
  return items.map((item) => {
    const row = {}
    fields.forEach((field, index) => {
      row[field] = item[index]
    })
    return row
  })
}

/**
 * 将原 tushare.js 逻辑封装为 provider（行为保持）。
 */
export function createTushareProvider(config = {}) {
  const token = config.tushareToken || ''
  const apiUrl = config.tushareApiUrl || 'https://datahubco.com/api/tushare'
  const timeoutMs = config.requestTimeoutMs || 20_000
  const agent = new https.Agent({ keepAlive: true, maxSockets: 8, maxFreeSockets: 4, scheduling: 'lifo', timeout: timeoutMs })

  /** @type {Map<string, any>} */
  const memory = new Map()

  async function withCache(key, ttlMs, loader) {
    const hit = memory.get(key)
    if (hit && hit.expireAt > Date.now()) return hit.value
    const value = await loader()
    memory.set(key, { value, expireAt: Date.now() + ttlMs })
    return value
  }

  async function post(apiName, body) {
    let lastError = null
    for (let attempt = 1; attempt <= MAX_NETWORK_ATTEMPTS; attempt += 1) {
      try {
        return await axios.post(apiUrl, body, { timeout: timeoutMs, httpsAgent: agent })
      } catch (error) {
        lastError = error
        const code = error.code || error.cause?.code
        const transient = (code && TRANSIENT.has(code)) || /socket hang up|ECONNRESET|ETIMEDOUT/i.test(String(error.message || ''))
        if (!transient || attempt === MAX_NETWORK_ATTEMPTS) throw error
        await delay(RETRY_BASE_DELAY_MS * 2 ** (attempt - 1) + Math.floor(Math.random() * 150))
      }
    }
    throw lastError
  }

  return {
    name: 'tushare',
    ensureReady() {
      if (!token) {
        const error = new Error('缺少 TUSHARE_TOKEN，请先在 .env 中配置后再启动真实数据代理。')
        error.statusCode = 500
        error.code = 'TOKEN_MISSING'
        throw error
      }
    },
    async request(apiName, params = {}, fields = '', { ttlMs = 30_000 } = {}) {
      this.ensureReady()
      const key = `${apiName}:${JSON.stringify({ params, fields })}`
      return withCache(key, ttlMs, async () => {
        const response = await post(apiName, {
          api_name: apiName,
          token,
          params,
          fields,
        })
        const payload = response.data || {}
        if (payload.code !== 0) {
          throw new MarketDataError(apiName, payload.msg || `${apiName} 请求失败`, {
            type: normalizeProviderErrorType(payload.msg),
            responseCode: payload.code,
          })
        }
        const data = payload.data || {}
        return mapRows(data.fields, data.items)
      })
    },
  }
}
