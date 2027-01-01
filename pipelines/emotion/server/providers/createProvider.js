import { createEastmoneyProvider } from './eastmoney/index.js'
import { createTushareProvider } from './tushareProvider.js'
import { MarketDataError } from './errors.js'

function shouldFallbackToEastmoney(error) {
  const msg = String(error?.message || error || '')
  if (/api_or_ip_policy|already active from|IP/i.test(msg)) return true
  if (/timeout|ETIMEDOUT|ECONNRESET|ECONNREFUSED|socket hang up|ENOTFOUND|network/i.test(msg)) return true
  if (/频率|频次|超限|限频|too many|rate limit|429/i.test(msg)) return true
  if (/权限|积分|开通|无权|not enough/i.test(msg)) return true
  if (error instanceof MarketDataError) {
    if (['permission_denied', 'rate_limited', 'api_error', 'auth_error'].includes(error.type)) return true
  }
  // unknown transport errors — still fall back so dashboard keeps working
  return true
}

/**
 * Tushare 优先（仅 DATA_PROVIDER=tushare）；失败粘性切到 eastmoney provider（新浪/腾讯；EM push2 可跳过）。
 */
function createTushareFirstProvider(primary, backup) {
  let stickyBackup = false
  let logged = false

  return {
    name: 'tushare+eastmoney-fallback',
    getBackendNote: () =>
      stickyBackup
        ? `fallback:${backup.getBackendNote?.() || backup.name}`
        : primary.getBackendNote?.() || primary.name,
    ensureReady() {
      try {
        primary.ensureReady?.()
      } catch (error) {
        // token missing etc. — still allow eastmoney path
        stickyBackup = true
        if (!logged) {
          console.warn(
            '[market-data] tushare ensureReady failed → eastmoney:',
            String(error?.message || error).slice(0, 180),
          )
          logged = true
        }
      }
    },
    async request(apiName, params = {}, fields = '', options = {}) {
      if (!stickyBackup) {
        try {
          return await primary.request(apiName, params, fields, options)
        } catch (error) {
          if (!shouldFallbackToEastmoney(error)) throw error
          stickyBackup = true
          if (!logged) {
            console.warn(
              `[market-data] tushare ${apiName} failed → sticky eastmoney:`,
              String(error?.message || error).slice(0, 180),
            )
            logged = true
          }
        }
      }
      return backup.request(apiName, params, fields, options)
    },
  }
}

/**
 * @param {{ dataProvider: string, tushareToken?: string, tushareFallback?: boolean, emUt?: string }} config
 */
export function createProvider(config) {
  const name = String(config.dataProvider || 'eastmoney').toLowerCase()

  if (name === 'tushare') {
    const primary = createTushareProvider(config)
    if (config.tushareFallback === false) return primary
    const backup = createEastmoneyProvider(config)
    return createTushareFirstProvider(primary, backup)
  }

  if (name === 'eastmoney' || name === 'em' || name === 'akshare') {
    if (name === 'akshare') {
      console.warn('[provider] DATA_PROVIDER=akshare 暂未实现 sidecar，回退为 eastmoney HTTP')
    }
    return createEastmoneyProvider(config)
  }

  throw new Error(`未知 DATA_PROVIDER=${config.dataProvider}，支持：eastmoney | tushare | em | akshare`)
}
