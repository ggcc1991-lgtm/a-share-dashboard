import dotenv from 'dotenv'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import fs from 'node:fs'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const projectRoot = path.resolve(__dirname, '..')
const envPath = path.join(projectRoot, '.env')
const dataDir = path.join(projectRoot, 'data')
const sharedTushareEnv = path.resolve(__dirname, '../../tushare/.env')

// Shared token/url first (no override of local explicit values when already set).
if (fs.existsSync(sharedTushareEnv)) {
  dotenv.config({ path: sharedTushareEnv })
}
dotenv.config({ path: envPath, override: true })
fs.mkdirSync(dataDir, { recursive: true })

function normalizeEnvValue(value) {
  if (typeof value !== 'string') return ''

  let normalized = value.trim()

  // Tolerate common copy/paste quotes from IM/Word editors.
  normalized = normalized.replace(/^["'`‘’“”]+/, '').replace(/["'`‘’“”]+$/, '')

  return normalized.trim()
}

const dataProvider =
  normalizeEnvValue(process.env.DATA_PROVIDER) ||
  // box 默认走 eastmoney provider（内置新浪/腾讯回退）；tushare 仅显式指定时启用
  'eastmoney'

export const config = {
  port: Number(normalizeEnvValue(process.env.SERVER_PORT) || 4174),
  /** eastmoney（新浪/腾讯；EM push2 可选）| tushare（失败回退 eastmoney） */
  dataProvider,
  tushareToken: normalizeEnvValue(process.env.TUSHARE_TOKEN),
  tushareApiUrl:
    normalizeEnvValue(process.env.TUSHARE_HTTP_URL) ||
    normalizeEnvValue(process.env.TUSHARE_API_URL) ||
    'https://datahubco.com/api/tushare',
  /** 为 false 时禁用东财回退 */
  tushareFallback:
    normalizeEnvValue(process.env.TUSHARE_FALLBACK || 'eastmoney').toLowerCase() !== 'off',
  emUt: normalizeEnvValue(process.env.EM_UT) || 'fa5fd1943c7b386f172d6893dbfba10b',
  emMinIntervalMs: Number(normalizeEnvValue(process.env.EM_MIN_INTERVAL_MS) || 200),
  /** 1/true 时跳过东财 push2*，直接新浪/腾讯 */
  emSkipPush2: ['1', 'true', 'yes'].includes(
    normalizeEnvValue(process.env.EM_SKIP_PUSH2 || '').toLowerCase(),
  ),
  requestTimeoutMs: 20000,
  sqlitePath: path.join(dataDir, 'market-emotion.db'),
  algoVersion: 'market-emotion-eod-v3',
}

export { projectRoot }

/** @deprecated 使用 ensureProviderReady；仅 tushare 模式仍校验 token */
export function ensureToken() {
  if (config.dataProvider === 'tushare' && !config.tushareToken) {
    const error = new Error('缺少 TUSHARE_TOKEN，请先在 .env 中配置后再启动真实数据代理。')
    error.statusCode = 500
    error.code = 'TOKEN_MISSING'
    throw error
  }
}

export function ensureProviderReady() {
  if (config.dataProvider === 'tushare') {
    ensureToken()
  }
}
