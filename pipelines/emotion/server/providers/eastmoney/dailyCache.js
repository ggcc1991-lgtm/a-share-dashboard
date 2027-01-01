import fs from 'node:fs'
import path from 'node:path'
import { projectRoot } from '../../config.js'

const cacheDir = path.join(projectRoot, 'data', 'market-cache', 'daily')
fs.mkdirSync(cacheDir, { recursive: true })

function fileFor(tradeDate) {
  return path.join(cacheDir, `${tradeDate}.json`)
}

export function readDailyCache(tradeDate) {
  const file = fileFor(tradeDate)
  if (!fs.existsSync(file)) return null
  try {
    const parsed = JSON.parse(fs.readFileSync(file, 'utf8'))
    return Array.isArray(parsed) ? parsed : null
  } catch {
    return null
  }
}

export function writeDailyCache(tradeDate, rows) {
  if (!tradeDate || !Array.isArray(rows) || !rows.length) return
  const tmp = fileFor(tradeDate) + `.${process.pid}.tmp`
  fs.writeFileSync(tmp, JSON.stringify(rows))
  fs.renameSync(tmp, fileFor(tradeDate))
}

export function listCachedTradeDates() {
  return fs
    .readdirSync(cacheDir)
    .filter((name) => /^\d{8}\.json$/.test(name))
    .map((name) => name.slice(0, 8))
    .sort()
}

const listingFile = path.join(cacheDir, '..', 'listing.json')

/** { ts_code: [上市后前 5 个交易日 YYYYMMDD] } */
export function readListingMeta() {
  try {
    return JSON.parse(fs.readFileSync(listingFile, 'utf8'))
  } catch {
    return {}
  }
}

export function writeListingMeta(meta) {
  fs.writeFileSync(listingFile, JSON.stringify(meta))
}
