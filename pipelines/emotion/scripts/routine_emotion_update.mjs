import fs from 'fs';
import path from 'path';
import { spawn, spawnSync } from 'child_process';
import { createRequire } from 'module';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const DASH_ROOT = process.env.GITHUB_WORKSPACE || path.resolve(__dirname, '../../..');
const EXPORT = path.join(ROOT, 'data/history_export.json');
const DASH = path.join(DASH_ROOT, 'sentiment/data/history.json');
const req = createRequire(path.join(ROOT, 'package.json'));
const [mode, today, prev] = process.argv.slice(2);
const label = d => d.slice(0, 4) + '-' + d.slice(4, 6) + '-' + d.slice(6);
const md5 = b => req('crypto').createHash('md5').update(b).digest('hex');
const json = p => JSON.parse(fs.readFileSync(p, 'utf8'));

function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { cwd: ROOT, encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, ...opts });
  if (r.error) throw r.error;
  return r;
}

function loadTradeCalendar() {
  const py = [
    'import json, akshare as ak',
    'fn = getattr(ak, "tool_trade_date_hist_sina", None) or getattr(ak, "calendar_trade_date_hist_sina", None)',
    'if fn is None: raise SystemExit("akshare trade calendar API missing")',
    'cal = fn()',
    'print("CAL="+json.dumps([str(x).replace("-","")[:8] for x in cal["trade_date"].tolist()]))',
  ].join('\n');
  const r = run('python3', ['-c', py], { timeout: 30000 });
  const line = (r.stdout || '').split('\n').find(l => l.startsWith('CAL='));
  if (r.status !== 0 || !line) throw new Error('交易日历获取失败: ' + (r.stderr || r.stdout || '').slice(-1000));
  return JSON.parse(line.slice(4));
}

function publishedLastDate() {
  if (!fs.existsSync(DASH)) return null;
  const days = json(DASH).days || [];
  return days.length ? String(days.at(-1).date) : null;
}

if (mode === 'calendar') {
  const cal = loadTradeCalendar();
  if (!cal.length || cal.at(-1) < today) throw new Error('交易日历未覆盖 ' + today);
  console.log('RESULT=' + JSON.stringify({ trading: cal.includes(today), prev: cal.filter(d => d < today).at(-1) }));
  process.exit(0);
}

let tradeDate = today;
let nonTradingDay = false;
try {
  const cal = loadTradeCalendar();
  if (cal.length && !cal.includes(today)) {
    nonTradingDay = true;
    const lastTrading = cal.filter(d => d <= today).at(-1) || null;
    const publishedLast = publishedLastDate();
    if (!lastTrading || (publishedLast && publishedLast >= lastTrading)) {
      console.log('non-trading day / already up to date');
      console.log('RESULT=' + JSON.stringify({
        skipped: true,
        reason: 'non-trading day / already up to date',
        today,
        lastTrading,
        publishedLast,
      }));
      process.exit(0);
    }
    tradeDate = lastTrading;
    console.log(`non-trading day ${today}; latest trading day ${lastTrading} is not yet published`);
  }
} catch (e) {
  console.warn('[calendar] unavailable, continuing with requested date:', e.message || e);
}

const seed = run(process.execPath, [path.join(ROOT, 'scripts/seed_published_history.mjs')]);
if (seed.status !== 0) throw new Error('seed published history failed: ' + ((seed.stderr || seed.stdout || '').slice(-2000)));

const target = mode === 'preopen' ? prev : tradeDate;
const Database = req('better-sqlite3');
const db = new Database(path.join(ROOT, 'data/market-emotion.db'));
const algo = 'market-emotion-eod-v3';

async function healthy() {
  try {
    const r = await fetch('http://127.0.0.1:4174/api/health', { signal: AbortSignal.timeout(3000) });
    return r.ok && (await r.json()).ok;
  } catch {
    return false;
  }
}
if (!(await healthy())) {
  const fd = fs.openSync('/tmp/market-emotion-backend.log', 'a');
  const p = spawn(process.execPath, ['server/index.js'], {
    cwd: ROOT,
    detached: true,
    stdio: ['ignore', fd, fd],
    env: { ...process.env, DATA_PROVIDER: 'eastmoney', EM_SKIP_PUSH2: '1' },
  });
  p.unref();
  fs.closeSync(fd);
  let ok = false;
  for (let i = 0; i < 20; i++) {
    await new Promise(r => setTimeout(r, 500));
    if (await healthy()) { ok = true; break; }
  }
  if (!ok) throw new Error('后端 4174 启动失败');
}

function complete(d, date) {
  return !!d && d.date === date && typeof d.emotionScore === 'number' && Number.isFinite(d.emotionScore)
    && d.factors?.length === 8 && d.factors.every(f => typeof f.score === 'number' && Number.isFinite(f.score))
    && d.gates?.length === 3 && typeof d.allowOpen === 'boolean' && typeof d.suggestedPosition === 'number' && d.hs300Close > 0;
}

const before = json(EXPORT);
const publishedBefore = fs.existsSync(DASH) ? json(DASH) : before;
const oldDay = before.days.find(d => d.date === target);
const hadMidday = (before.notes || []).some(n => n.startsWith(label(target)) && n.includes('午间'));
const alreadyClose = (before.notes || []).some(n => n.startsWith(label(target) + ' 收盘'));
let needs = true;
if (mode === 'preopen') {
  needs = hadMidday || !complete(oldDay, target);
  if (!needs) {
    const qr = await fetch('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000300,day,,,10,qfq', { signal: AbortSignal.timeout(15000) });
    if (!qr.ok) throw new Error('校验前一交易日收盘失败: HTTP ' + qr.status);
    const q = (await qr.json()).data?.sh000300;
    const bar = (q?.day || q?.qfqday || []).find(x => x[0] === label(target));
    if (!bar) throw new Error('未找到前一交易日 ' + target + ' 的行情');
    if (Math.abs(Number(bar[2]) - oldDay.hs300Close) > 0.02) needs = true;
  }
}
if (mode === 'midday' && alreadyClose && complete(oldDay, target)) throw new Error('今天已有收盘数据，拒绝用午间数据覆盖');

const forceSkip = process.env.EMOTION_SKIP_FETCH === '1';
if (forceSkip) needs = false;

if (needs) {
  const row = db.prepare('select * from market_emotion_snapshots where trade_date=? and algo_version=?').get(target, algo);
  const cache = path.join(ROOT, 'data/market-cache/daily/' + target + '.json');
  const oldCache = fs.existsSync(cache) ? fs.readFileSync(cache) : null;
  const oldExport = fs.readFileSync(EXPORT);
  const oldDash = fs.existsSync(DASH) ? fs.readFileSync(DASH) : null;
  const tag = 'pre-' + mode + '-' + today;
  fs.mkdirSync(path.join(ROOT, 'data'), { recursive: true });
  fs.writeFileSync(path.join(ROOT, 'data/history_export.' + tag + '.json'), oldExport);

  if (mode !== 'midday' && oldCache) fs.unlinkSync(cache);
  const script = path.join(ROOT, 'scripts', mode === 'midday' ? 'midday_emotion_update.mjs' : 'close_emotion_update.mjs');
  const env = {
    ...process.env,
    DATA_PROVIDER: 'eastmoney',
    EM_SKIP_PUSH2: '1',
    TRADE_DATE: target,
    EMOTION_NON_TRADING_OK: nonTradingDay ? '1' : '0',
    FAKE_NOW: label(target) + 'T15:31:00+08:00',
    MIDDAY_NOTE: label(target) + ' 午间盘中快照（未收盘，收盘后将覆盖）',
    GITHUB_WORKSPACE: DASH_ROOT,
  };
  function restore() {
    db.prepare('delete from market_emotion_snapshots where trade_date=? and algo_version=?').run(target, algo);
    if (row) {
      db.prepare('insert into market_emotion_snapshots (trade_date,algo_version,snapshot_json,created_at,updated_at) values (?,?,?,?,?)')
        .run(row.trade_date, row.algo_version, row.snapshot_json, row.created_at, row.updated_at);
    }
    fs.writeFileSync(EXPORT, oldExport);
    if (oldDash) fs.writeFileSync(DASH, oldDash);
    if (oldCache) fs.writeFileSync(cache, oldCache);
  }
  try {
    let r = run(process.execPath, [script], { env, timeout: 600000 });
    let log = (r.stdout || '') + '\n' + (r.stderr || '');
    if (r.status !== 0 && log.includes('收盘数据暂未同步')) {
      restore();
      if (mode !== 'midday' && oldCache) fs.unlinkSync(cache);
      r = run(process.execPath, [script], { env: { ...env, DATA_PROVIDER: 'eastmoney', EM_SKIP_PUSH2: '1' }, timeout: 600000 });
      log = (r.stdout || '') + '\n' + (r.stderr || '');
    }
    if (r.status !== 0) throw new Error('取数/重算失败: ' + log.slice(-2000));
    const h = json(EXPORT);
    const d = h.days.find(x => x.date === target);
    if (!complete(d, target)) throw new Error('计算结果不完整: ' + target);
  } catch (e) {
    restore();
    throw e;
  }
}
db.close();

const h = json(EXPORT);
for (const d of h.days) {
  for (const f of d.factors || []) {
    if (typeof f.rawValue === 'string') {
      f.rawValue = f.rawValue.replace(/(当日成交额|20日均额|60日均额)\s+([0-9.]+)\s*亿/g, (_, l, n) => {
        let v = Number(n);
        if (Number.isFinite(v) && v > 20000) v = v / 1000;
        return l + ' ' + (Math.round(v * 100) / 100) + ' 亿';
      });
    }
  }
}

// Preserve every previously published historical day object. Only the target
// session day may change, so a cold sqlite seed cannot rewrite history.
const publishedDays = new Map((publishedBefore.days || []).map(d => [d.date, d]));
const mergedDays = [];
const seen = new Set();
for (const day of publishedBefore.days || []) {
  if (day.date === target) {
    const fresh = h.days.find(x => x.date === target);
    mergedDays.push(fresh || day);
  } else {
    mergedDays.push(day);
  }
  seen.add(day.date);
}
for (const day of h.days) {
  if (!seen.has(day.date)) mergedDays.push(day);
}
mergedDays.sort((a, b) => a.date.localeCompare(b.date));
if ((publishedBefore.days || []).some(d => !mergedDays.find(x => x.date === d.date))) {
  throw new Error('导出丢失历史日期');
}

const outObj = {
  algoVersion: h.algoVersion || publishedBefore.algoVersion || 'market-emotion-eod-v3',
  exportedAt: h.exportedAt || new Date().toISOString(),
  source: h.source || publishedBefore.source,
  days: mergedDays,
  failed: h.failed || [],
  notes: h.notes || publishedBefore.notes || [],
};
const out = JSON.stringify(outObj, null, 2);
fs.writeFileSync(EXPORT, out);
if (!fs.existsSync(DASH) || fs.readFileSync(DASH, 'utf8') !== out) fs.writeFileSync(DASH, out);

const latest = outObj.days.at(-1);
const previous = outObj.days.at(-2) || null;
const midday = (outObj.notes || []).some(n => n.startsWith(label(latest.date)) && n.includes('午间'));
console.log('RESULT=' + JSON.stringify({
  fetched: needs,
  target,
  latest,
  previous,
  midday,
  count: outObj.days.length,
  md5: md5(out),
  changed: JSON.stringify(publishedBefore.days) !== JSON.stringify(outObj.days) || JSON.stringify(publishedBefore.notes) !== JSON.stringify(outObj.notes),
}));
