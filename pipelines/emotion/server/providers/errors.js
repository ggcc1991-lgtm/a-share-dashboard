export class MarketDataError extends Error {
  constructor(apiName, message, { type = 'api_error', responseCode = null, statusCode = 502 } = {}) {
    super(message)
    this.name = 'MarketDataError'
    this.apiName = apiName
    this.type = type
    this.responseCode = responseCode
    this.statusCode = statusCode
  }
}

/** @deprecated alias — marketEmotion.js 仍按旧名判断 */
export class TushareApiError extends MarketDataError {
  constructor(...args) {
    super(...args)
    this.name = 'TushareApiError'
  }
}

export function isPermissionError(error) {
  return error instanceof MarketDataError && error.type === 'permission_denied'
}

export function isFallbackFriendlyError(error) {
  return error instanceof MarketDataError && ['permission_denied', 'rate_limited'].includes(error.type)
}

export function normalizeProviderErrorType(message = '') {
  if (/api_or_ip_policy|already active from/i.test(message)) return 'rate_limited'
  if (/权限|积分|开通|无权|单独权限|not enough/i.test(message)) return 'permission_denied'
  if (/频率|频次|超限|限频|too many|rate limit|429/i.test(message)) return 'rate_limited'
  if (/token|认证|auth|invalid/i.test(message)) return 'auth_error'
  return 'api_error'
}
