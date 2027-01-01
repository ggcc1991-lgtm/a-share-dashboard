import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'
import { saveSnapshot, listStoredTradeDates } from '../server/snapshotStore.js'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(__dirname, '..')
const DASH_ROOT = process.env.GITHUB_WORKSPACE || path.resolve(__dirname, '../../..')
const DASH = path.join(DASH_ROOT, 'sentiment/data/history.json')
const EXPORT = path.join(ROOT, 'data/history_export.json')

function label(date) {
  return `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`
}

function snapshotFromDay(day) {
  return {
    marketSummary: {
      emotionScore: day.emotionScore,
      regime: day.regime,
      regimeLabel: day.regimeLabel,
      suggestedPosition: day.suggestedPosition,
      positionTier: day.positionTier,
      allowOpen: day.allowOpen,
      hs300Close: day.hs300Close,
      hs300ChangePct: day.hs300ChangePct,
      volumeRatio: day.volumeRatio,
      banReasons: day.banReasons || [],
      gateStatus: day.gates || [],
      effectiveDate: label(day.date),
    },
    factorScores: day.factors || [],
    dataMeta: { tradeDateRaw: day.date },
  }
}

if (!fs.existsSync(DASH)) {
  throw new Error(`missing published history: ${DASH}`)
}

fs.mkdirSync(path.join(ROOT, 'data'), { recursive: true })
const published = JSON.parse(fs.readFileSync(DASH, 'utf8'))
if (!Array.isArray(published.days) || published.days.length === 0) {
  throw new Error('published sentiment history has no days')
}

const existing = new Set(listStoredTradeDates())
let seeded = 0
for (const day of published.days) {
  if (!day?.date || existing.has(day.date)) continue
  saveSnapshot(day.date, snapshotFromDay(day))
  seeded += 1
}

if (!fs.existsSync(EXPORT)) {
  fs.writeFileSync(EXPORT, JSON.stringify(published, null, 2))
}

console.log(JSON.stringify({
  seeded,
  stored: listStoredTradeDates().length,
  publishedDays: published.days.length,
  export: EXPORT,
}))
