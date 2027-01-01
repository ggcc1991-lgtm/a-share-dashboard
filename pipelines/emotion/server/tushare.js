/**
 * 兼容门面：原先 marketEmotion.js 从本文件 import requestTushare。
 * 现转发到可插拔 DataProvider（tushare 优先，失败回退 eastmoney）。
 */
import { config, ensureProviderReady } from './config.js'
import { createProvider } from './providers/createProvider.js'
import {
  MarketDataError,
  TushareApiError,
  isFallbackFriendlyError,
  isPermissionError,
} from './providers/errors.js'

const provider = createProvider(config)

console.log(
  `[market-data] provider=${provider.name} preferred=${config.dataProvider} api=${config.tushareApiUrl}`,
)

export function getProviderName() {
  return provider.name
}

export async function requestTushare(apiName, params = {}, fields = '', options = {}) {
  ensureProviderReady()
  provider.ensureReady?.()
  return provider.request(apiName, params, fields, options)
}

/** 显式别名，新代码可改用此名 */
export const requestMarket = requestTushare

export {
  MarketDataError,
  TushareApiError,
  isFallbackFriendlyError,
  isPermissionError,
}
