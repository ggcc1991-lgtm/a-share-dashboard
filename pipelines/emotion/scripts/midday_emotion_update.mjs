import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(__dirname, '..')
const TODAY = process.env.TRADE_DATE || new Date().toLocaleString('en-CA', { timeZone: 'Asia/Shanghai' }).slice(0, 10).replace(/-/g, '')
const OUT_EXPORT = path.join(ROOT, 'data/history_export.json')
const DASH_ROOT = process.env.GITHUB_WORKSPACE || path.resolve(__dirname, '../../..')
const OUT_DASH = path.join(DASH_ROOT, 'sentiment/data/history.json')

// Midday: backend trims "incomplete today" until 15:00. Fake local clock past close
// so listCompletedTradeDates keeps TODAY, then compute a true spot snapshot.
const RealDate = Date
const fakeNow = new RealDate(process.env.FAKE_NOW || `${TODAY.slice(0,4)}-${TODAY.slice(4,6)}-${TODAY.slice(6,8)}T15:31:00+08:00`)
class FakeDate extends RealDate {
  constructor(...args) {
    if (args.length === 0) super(fakeNow.getTime())
    else super(...args)
  }
  static now() {
    return fakeNow.getTime()
  }
}
FakeDate.parse = RealDate.parse
FakeDate.UTC = RealDate.UTC
globalThis.Date = FakeDate

// Force eastmoney: server/config.js loads .env with override:true and would wipe shell DATA_PROVIDER.
const dotenv = (await import('dotenv')).default
const _origCfg = dotenv.config
dotenv.config = function (o) { const r = _origCfg.call(dotenv, o); process.env.DATA_PROVIDER = 'eastmoney'; return r }
const { getMarketEmotionSnapshot } = await import('../server/marketEmotion.js')
const { saveSnapshot, getStoredSnapshot, listStoredTradeDates, deleteStoredSnapshot } =
  await import('../server/snapshotStore.js')
const { config } = await import('../server/config.js')

function dayFromSnapshot(tradeDate, snapshot) {
  const ms = snapshot.marketSummary || {}
  const factors = (snapshot.factorScores || []).map((f) => ({
    id: f.id,
    name: f.name,
    score: f.score,
    weight: f.weight,
    contribution: f.contribution,
    rawValue: f.rawValue,
  }))
  const gates = (ms.gateStatus || []).map((g) => ({
    key: g.key,
    label: g.label,
    current: g.current,
    threshold: g.threshold,
    passed: g.passed,
  }))
  return {
    date: tradeDate,
    emotionScore: ms.emotionScore,
    regime: ms.regime,
    regimeLabel: ms.regimeLabel,
    suggestedPosition: ms.suggestedPosition,
    positionTier: ms.positionTier,
    allowOpen: ms.allowOpen,
    hs300Close: ms.hs300Close,
    hs300ChangePct: ms.hs300ChangePct,
    volumeRatio: ms.volumeRatio,
    banReasons: ms.banReasons || [],
    gates,
    factors,
  }
}

function fixAmountUnitsInDay(day) {
  const fixRaw2 = (raw) => {
    if (!raw) return raw
    return String(raw).replace(/(当日成交额|20日均额|60日均额)\s+([0-9.]+)\s*亿/g, (_, label, num) => {
      let v = Number(num)
      if (Number.isFinite(v) && v > 20000) v = v / 1000
      const s = Math.round(v * 100) / 100
      return `${label} ${s} 亿`
    })
  }
  return {
    ...day,
    factors: (day.factors || []).map((f) => ({ ...f, rawValue: fixRaw2(f.rawValue) })),
  }
}

const existing = getStoredSnapshot(TODAY)
if (existing) {
  console.log('[midday] removing prior snapshot', existing.snapshot?.marketSummary?.effectiveDate)
  deleteStoredSnapshot(TODAY)
}

console.log('[midday] clock fake', new Date().toString())
console.log('[midday] fetching snapshot for', TODAY)
const snapshot = await getMarketEmotionSnapshot(TODAY)
const ms = snapshot?.marketSummary || {}
console.log('[midday] effectiveDate', ms.effectiveDate, 'score', ms.emotionScore, 'regime', ms.regime, 'allowOpen', ms.allowOpen, 'pos', ms.suggestedPosition, 'hs300', ms.hs300Close, ms.hs300ChangePct, 'volRatio', ms.volumeRatio)
console.log('[midday] meta', JSON.stringify(snapshot?.dataMeta))
console.log('[midday] volume raw', snapshot?.factorScores?.find((f) => f.id === 'volume')?.rawValue)
console.log('[midday] gates', JSON.stringify(ms.gateStatus))

if (String(ms.effectiveDate).replace(/-/g, '') !== TODAY && snapshot?.dataMeta?.tradeDateRaw !== TODAY) {
  const effective = String(ms.effectiveDate || snapshot?.dataMeta?.tradeDateRaw || '').replace(/-/g, '')
  let publishedHasEffective = false
  try {
    if (fs.existsSync(OUT_DASH)) {
      const published = JSON.parse(fs.readFileSync(OUT_DASH, 'utf8'))
      publishedHasEffective = (published.days || []).some((d) => String(d.date) === effective)
    }
  } catch {
    publishedHasEffective = false
  }
  if (process.env.EMOTION_NON_TRADING_OK === '1' && publishedHasEffective) {
    console.log('[midday] non-trading day / already up to date')
    process.exit(0)
  }
  console.error('[midday] FAIL: effective date is not today — abort export overwrite of prior good day')
  process.exit(2)
}

saveSnapshot(TODAY, snapshot)
console.log('[midday] saved snapshot')

const dates = listStoredTradeDates().slice().sort((a, b) => a.localeCompare(b))
const days = []
const failed = []
for (const d of dates) {
  const rec = getStoredSnapshot(d)
  if (!rec?.snapshot?.marketSummary) {
    failed.push({ date: d, reason: 'missing snapshot' })
    continue
  }
  // Skip misaligned snapshots (effectiveDate != stored key)
  const eff = String(rec.snapshot.marketSummary.effectiveDate || '').replace(/-/g, '')
  const raw = rec.snapshot.dataMeta?.tradeDateRaw
  if (eff && eff !== d && raw && raw !== d) {
    console.warn('[midday] skip misaligned', d, 'eff', eff)
    failed.push({ date: d, reason: `misaligned effectiveDate=${eff}` })
    continue
  }
  days.push(fixAmountUnitsInDay(dayFromSnapshot(d, rec.snapshot)))
}

const payload = {
  algoVersion: config.algoVersion || 'market-emotion-eod-v3',
  exportedAt: new Date().toISOString(),
  source: 'sina/tencent (eastmoney provider; EM push2 skipped on box)',
  days,
  failed,
  notes: [
    '成交额单位已统一为亿元（部分日期原始为错位单位，已/1000 修正；量能比不受影响）',
    process.env.MIDDAY_NOTE || '2026-10-26 午间盘中快照（未收盘，收盘后将覆盖）',
  ],
}

fs.writeFileSync(OUT_EXPORT, JSON.stringify(payload, null, 2))
fs.mkdirSync(path.dirname(OUT_DASH), { recursive: true })
fs.writeFileSync(OUT_DASH, JSON.stringify(payload, null, 2))
console.log('[midday] exported', days.length, 'days; failed', failed.length)
const last = days.at(-1)
console.log('[midday] last day', JSON.stringify({
  date: last?.date,
  emotionScore: last?.emotionScore,
  regime: last?.regime,
  regimeLabel: last?.regimeLabel,
  allowOpen: last?.allowOpen,
  suggestedPosition: last?.suggestedPosition,
  positionTier: last?.positionTier,
  hs300Close: last?.hs300Close,
  hs300ChangePct: last?.hs300ChangePct,
  volumeRatio: last?.volumeRatio,
  gates: last?.gates,
  banReasons: last?.banReasons,
}))
