import type {
  BotData,
  DailyActivityPoint,
  DashboardSnapshot,
  MtmHistoryPoint,
  PnlSeriesPoint,
  UnifiedEvent,
} from '../types';

export type ChartPeriod = 'today' | '24h' | '7d' | '30d' | 'all';

export interface ProfitCurvePoint {
  label: string;
  tooltipLabel: string;
  mtmPnl: number | null;
  realizedPnl: number;
  unrealizedMtm: number | null;
  hasMtmSnapshot: boolean;
  timestampUtc?: string;
  eventNote?: string;
  isLive?: boolean;
}

export interface ProfitSeriesResult {
  points: ProfitCurvePoint[];
  periodMtmDeltaUsd: number;
  periodRealizedDeltaUsd: number;
  periodMtmDeltaPct: number;
  baselineMtmPnl: number;
  baselineRealizedPnl: number;
  hasActivity: boolean;
}

export interface DailyDealBarPoint {
  key: string;
  label: string;
  tooltipLabel: string;
  buys: number;
  closes: number;
  totalDeals: number;
  wins: number;
  losses: number;
  turnoverUsd: number;
  payoutUsd: number;
  realizedPnlUsd: number;
}

export interface PeriodTradeStats {
  buys: number;
  closes: number;
  totalDeals: number;
  wins: number;
  losses: number;
  turnoverUsd: number;
  payoutUsd: number;
  realizedPnlUsd: number;
}

export interface StrategySparkPoint {
  label: string;
  value: number;
}

export interface StrategySparkSeries {
  isIdle: boolean;
  points: StrategySparkPoint[];
}

export interface NiceYScale {
  domain: [number, number];
  ticks: number[];
  step: number;
  decimals: number;
}

const NICE_STEPS = [
  0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000,
  10000, 25000,
];

/**
 * Computes clean, human-readable round Y-axis ticks across both Live ($200 / cent-level)
 * and Paper ($2k-$8k) ranges, always guaranteeing $0 is present.
 * For flat $0 / empty series, returns a balanced symmetric axis [-10..10] with $0 centered.
 */
export function computeNiceYTicks(minRaw: number, maxRaw: number): NiceYScale {
  const safeMin = Number.isFinite(minRaw) ? Math.min(0, minRaw) : 0;
  const safeMax = Number.isFinite(maxRaw) ? Math.max(0, maxRaw) : 0;

  // Flat zero / empty strategy (e.g. Sports Value with 0 trades): symmetric scale around $0
  if (Math.abs(safeMin) < 0.005 && Math.abs(safeMax) < 0.005) {
    return {
      domain: [-10, 10],
      ticks: [-10, -5, 0, 5, 10],
      step: 5,
      decimals: 0,
    };
  }

  const rawSpan = Math.max(0.2, safeMax - safeMin);
  const pad = rawSpan * 0.08;
  const paddedMin = safeMin < 0 ? safeMin - pad : 0;
  // Give small headroom above $0 when curve is strictly negative so $0 badge never clips
  const paddedMax = safeMax > 0 ? safeMax + pad : Math.min(rawSpan * 0.25, 5);

  let chosenStep = NICE_STEPS[NICE_STEPS.length - 1];
  let chosenMin = 0;
  let chosenMax = 100;

  for (const step of NICE_STEPS) {
    const lo = Math.floor(paddedMin / step - 1e-9) * step;
    const hi = Math.ceil(paddedMax / step + 1e-9) * step;
    const count = Math.round((hi - lo) / step) + 1;
    if (count >= 4 && count <= 7) {
      chosenStep = step;
      chosenMin = lo;
      chosenMax = hi;
      break;
    }
    if (count < 4) {
      chosenStep = step;
      chosenMin = lo;
      chosenMax = Math.max(hi, lo + step * 3);
      break;
    }
  }

  const ticks: number[] = [];
  const totalSteps = Math.max(1, Math.round((chosenMax - chosenMin) / chosenStep));
  for (let i = 0; i <= totalSteps; i++) {
    const raw = chosenMin + i * chosenStep;
    const val = Number(raw.toFixed(4));
    ticks.push(Object.is(val, -0) || Math.abs(val) < 1e-9 ? 0 : val);
  }
  if (!ticks.includes(0)) {
    ticks.push(0);
    ticks.sort((a, b) => a - b);
  }

  const finalSpan = ticks[ticks.length - 1] - ticks[0];
  const hasFractionalStep = Math.abs(chosenStep - Math.round(chosenStep)) > 1e-6;
  const decimals = hasFractionalStep || finalSpan <= 10 ? 2 : 0;

  return {
    domain: [ticks[0], ticks[ticks.length - 1]],
    ticks,
    step: chosenStep,
    decimals,
  };
}

/**
 * Formats Y-axis tick values with cent precision on small ranges ($0.25 / -$1.50)
 * and clean integers on large Paper ranges ($100 / $500). Always renders $0 cleanly.
 */
export function formatChartYAxisTick(value: number, decimals = 0): string {
  if (!Number.isFinite(value) || Math.abs(value) < 1e-9) return '$0';
  const abs = Math.abs(value);
  const formatted =
    decimals > 0
      ? abs.toLocaleString('en-US', {
          minimumFractionDigits: decimals,
          maximumFractionDigits: decimals,
        })
      : Math.round(abs).toLocaleString('en-US');
  return value < 0 ? `-$${formatted}` : `$${formatted}`;
}

/**
 * Formats right-edge chart value badges:
 * - Shows exact 2 decimals (+$2.45, -$1.20, -$0.75) whenever values or chart span are small
 *   (so Live $200 strategies never coarsely round to +$0).
 * - Shows compact integers (+$876, -$55) on large Paper curves.
 */
export function formatChartBadgeUsd(value: number, chartSpan?: number): string {
  if (!Number.isFinite(value) || Math.abs(value) < 0.005) return '$0';
  const abs = Math.abs(value);
  const useCents =
    abs < 20 || (abs < 100 && (chartSpan === undefined || chartSpan < 100));
  if (useCents) {
    const formatted = abs.toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    return value < 0 ? `-$${formatted}` : `+$${formatted}`;
  }
  const rounded = Math.round(abs).toLocaleString('en-US');
  return value < 0 ? `-$${rounded}` : `+$${rounded}`;
}

export function summarizeActivitySeries(bars: DailyDealBarPoint[]): PeriodTradeStats {
  let buys = 0;
  let closes = 0;
  let wins = 0;
  let losses = 0;
  let turnoverUsd = 0;
  let payoutUsd = 0;
  let realizedPnlUsd = 0;
  for (const b of bars) {
    buys += b.buys;
    closes += b.closes;
    wins += b.wins;
    losses += b.losses;
    turnoverUsd += b.turnoverUsd;
    payoutUsd += b.payoutUsd;
    realizedPnlUsd += b.realizedPnlUsd;
  }
  return {
    buys,
    closes,
    totalDeals: buys + closes,
    wins,
    losses,
    turnoverUsd: Number(turnoverUsd.toFixed(2)),
    payoutUsd: Number(payoutUsd.toFixed(2)),
    realizedPnlUsd: Number(realizedPnlUsd.toFixed(2)),
  };
}

interface RealizedCloseEvent {
  ms: number;
  pnl: number;
  payout: number;
  title: string;
}

interface BuyTradeEvent {
  ms: number;
  sizeUsd: number;
  title: string;
}

interface ClosedPosRecord {
  ms: number;
  pnl: number | null;
  costUsd: number;
  payoutUsd: number;
  title: string;
}

interface OpenHold {
  openMs: number;
  unreal: number;
}

function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const normalized = iso.includes('T') ? iso : iso.replace(' ', 'T');
  const withTz = /(?:Z|[+-]\d{2}:?\d{2})$/.test(normalized) ? normalized : `${normalized}Z`;
  const ms = Date.parse(withTz);
  return Number.isFinite(ms) ? ms : null;
}

function formatShortDay(isoDate: string, locale: string): string {
  const parts = isoDate.split('-').map(Number);
  if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return isoDate;
  const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2], 12, 0, 0));
  return new Intl.DateTimeFormat(locale, {
    day: 'numeric',
    month: 'short',
    timeZone: 'UTC',
  })
    .format(d)
    .replace('.', '');
}

export function getTzDateKey(ms: number, timezone: string): string {
  try {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: timezone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(new Date(ms));
  } catch {
    return new Date(ms).toISOString().slice(0, 10);
  }
}

function shiftIsoDate(isoDate: string, deltaDays: number): string {
  const [y, m, d] = isoDate.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays, 12, 0, 0));
  return dt.toISOString().slice(0, 10);
}

/**
 * Computes the UTC timestamp corresponding to a given local wall-clock time on `isoDate` in `timezone`.
 */
function getTzWallClockMs(
  isoDate: string,
  hour: number,
  minute: number,
  second: number,
  timezone: string
): number {
  const [y, m, d] = isoDate.split('-').map(Number);
  const utcGuess = Date.UTC(y, m - 1, d, hour, minute, second);
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: timezone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).formatToParts(new Date(utcGuess));
    const get = (type: string) => Number(parts.find((p) => p.type === type)?.value ?? 0);
    const h = get('hour') === 24 ? 0 : get('hour');
    const tzAsUtc = Date.UTC(
      get('year'),
      get('month') - 1,
      get('day'),
      h,
      get('minute'),
      get('second')
    );
    const offsetMs = tzAsUtc - utcGuess;
    return utcGuess - offsetMs;
  } catch {
    return utcGuess;
  }
}

/**
 * Computes the UTC timestamp corresponding to 00:00:00 of `isoDate` in `timezone` (e.g. Asia/Tomsk).
 */
export function getTzDayStartMs(isoDate: string, timezone: string): number {
  return getTzWallClockMs(isoDate, 0, 0, 0, timezone);
}

/**
 * Computes the UTC timestamp corresponding to 23:59:59 of `isoDate` in `timezone`.
 */
function getTzDayEndMs(isoDate: string, timezone: string): number {
  return getTzWallClockMs(isoDate, 23, 59, 59, timezone);
}

function formatAxisHHMM(ms: number, locale: string, timezone: string): string {
  const d = new Date(ms);
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone: timezone,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(d);
  } catch {
    return d.toISOString().slice(11, 16);
  }
}

function formatAxisDateTime(ms: number, locale: string, timezone: string): string {
  const d = new Date(ms);
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone: timezone,
      day: 'numeric',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
      .format(d)
      .replace('.', '');
  } catch {
    return d.toISOString().slice(5, 16).replace('T', ' ');
  }
}

function formatAxisTime(ms: number, locale: string, timezone: string, spanHours: number): string {
  if (spanHours <= 40) {
    return formatAxisHHMM(ms, locale, timezone);
  }
  const d = new Date(ms);
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone: timezone,
      day: 'numeric',
      month: 'short',
    })
      .format(d)
      .replace('.', '');
  } catch {
    return d.toISOString().slice(5, 10);
  }
}

function formatTooltipTime(ms: number, locale: string, timezone: string): string {
  const d = new Date(ms);
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone: timezone,
      day: '2-digit',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
    }).format(d);
  } catch {
    return d.toISOString().slice(0, 16).replace('T', ' ');
  }
}

function shortenEventTitle(raw: string | null | undefined): string {
  if (!raw) return '';
  const cleaned = raw.replace(/\s*\(\d{4}-\d{2}-\d{2}[^)]*\)\s*/g, '').trim();
  return cleaned.length > 34 ? `${cleaned.slice(0, 32)}…` : cleaned;
}

function formatEventDelta(pnl: number): string {
  const abs = Math.abs(pnl).toFixed(2);
  return pnl < 0 ? `-$${abs}` : `+$${abs}`;
}

interface ParsedMtmSnapshot {
  ms: number;
  tsUtc: string;
  realizedPnl: number;
  unrealizedMtm: number;
  totalMtmPnl: number;
}

function parseMtmHistory(
  rawHistory: MtmHistoryPoint[] | undefined,
  nowMs: number
): ParsedMtmSnapshot[] {
  const out: ParsedMtmSnapshot[] = [];
  for (const row of rawHistory || []) {
    if (!row || !row.ts_utc) continue;
    const ms = parseIsoMs(row.ts_utc);
    if (ms === null || ms > nowMs) continue;
    const realized = Number(Number(row.realized_pnl ?? 0).toFixed(2));
    const unrealized = Number(Number(row.unrealized_mtm ?? 0).toFixed(2));
    const totalRaw =
      row.total_mtm_pnl !== null && row.total_mtm_pnl !== undefined
        ? Number(row.total_mtm_pnl)
        : realized + unrealized;
    if (!Number.isFinite(realized) || !Number.isFinite(unrealized) || !Number.isFinite(totalRaw)) {
      continue;
    }
    out.push({
      ms,
      tsUtc: new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z'),
      realizedPnl: realized,
      unrealizedMtm: unrealized,
      totalMtmPnl: Number(totalRaw.toFixed(2)),
    });
  }
  out.sort((a, b) => a.ms - b.ms);
  return out;
}

/**
 * Extracts strictly bot-local buy records, realized close events, and closed positions.
 * Prefers full bot `details.trades_log` / `signals_log`, falling back to `closed_positions`
 * and filtered `fallbackEvents` strictly matching `bot.id`.
 */
function extractBotTradeData(
  bot: BotData,
  nowMs: number,
  fallbackEvents?: UnifiedEvent[]
): {
  buys: BuyTradeEvent[];
  realizedCloses: RealizedCloseEvent[];
  closedPositions: ClosedPosRecord[];
  openHolds: OpenHold[];
} {
  const buys: BuyTradeEvent[] = [];
  const realizedCloses: RealizedCloseEvent[] = [];
  const closedPositions: ClosedPosRecord[] = [];
  const openHolds: OpenHold[] = [];

  for (const pos of bot.open_positions || []) {
    const ms = parseIsoMs(pos.opened_at);
    if (ms !== null && ms <= nowMs) {
      openHolds.push({ openMs: ms, unreal: Number(pos.unrealized_pnl_usd ?? 0) });
    }
  }

  const rawLog = (bot.details?.trades_log || bot.details?.signals_log || []) as Array<
    Record<string, unknown>
  >;

  for (const row of rawLog) {
    const act = String(row.action || '').toUpperCase();
    if (act !== 'BUY' && act !== 'SELL' && act !== 'RESOLVE' && act !== 'TAKE_PROFIT' && act !== 'ARB_EARLY_EXIT' && act !== 'BOND_EARLY_EXIT' && act !== 'BOND_DISPUTE_STOP' && act !== 'TRACKER_TP' && act !== 'REWARD_PAYOUT' && act !== 'MERGE' && act !== 'ADVERSE_UNLOAD') continue;
    const ms = parseIsoMs(typeof row.timestamp === 'string' ? row.timestamp : null);
    if (ms === null || ms > nowMs) continue;
    const rawTitle =
      (row.market_question as string) ||
      (row.question as string) ||
      (row.match_title as string) ||
      (row.city ? `${String(row.city)} · ${String(row.bucket_label || '')}` : '');
    const title = shortenEventTitle(rawTitle);

    if (act === 'BUY') {
      const sizeUsd = Math.max(0, Number(row.size_usd ?? 0));
      buys.push({ ms, sizeUsd: Number.isFinite(sizeUsd) ? sizeUsd : 0, title });
    } else if (row.pnl_usd !== null && row.pnl_usd !== undefined) {
      const pnl = Number(row.pnl_usd);
      if (!Number.isFinite(pnl)) continue;
      const sizeNum =
        row.size_usd !== null && row.size_usd !== undefined ? Number(row.size_usd) : null;
      const feeNum = Math.max(0, Number(row.fee_usd ?? 0) || 0);
      const payout =
        sizeNum !== null && Number.isFinite(sizeNum)
          ? Math.max(0, sizeNum - feeNum)
          : Math.max(0, pnl);
      realizedCloses.push({ ms, pnl, payout, title });
    }
  }

  // Fallback to strictly bot-filtered unified events if bot trades_log had no executed records
  if (buys.length === 0 && realizedCloses.length === 0 && fallbackEvents) {
    for (const ev of fallbackEvents) {
      if (ev.bot_id !== bot.id) continue;
      const act = (ev.action || '').toUpperCase();
      if (act !== 'BUY' && act !== 'SELL' && act !== 'RESOLVE' && act !== 'TAKE_PROFIT' && act !== 'ARB_EARLY_EXIT' && act !== 'BOND_EARLY_EXIT' && act !== 'BOND_DISPUTE_STOP' && act !== 'TRACKER_TP' && act !== 'REWARD_PAYOUT' && act !== 'MERGE' && act !== 'ADVERSE_UNLOAD') continue;
      const ms = parseIsoMs(ev.timestamp);
      if (ms === null || ms > nowMs) continue;
      const title = shortenEventTitle(ev.title);
      if (act === 'BUY') {
        const sizeUsd = Math.max(0, Number(ev.size_usd ?? 0));
        buys.push({ ms, sizeUsd: Number.isFinite(sizeUsd) ? sizeUsd : 0, title });
      } else if (ev.pnl_usd !== null && ev.pnl_usd !== undefined) {
        const pnl = Number(ev.pnl_usd);
        if (!Number.isFinite(pnl)) continue;
        const sizeNum =
          ev.size_usd !== null && ev.size_usd !== undefined ? Number(ev.size_usd) : null;
        const payout =
          sizeNum !== null && Number.isFinite(sizeNum) ? Math.max(0, sizeNum) : Math.max(0, pnl);
        realizedCloses.push({ ms, pnl, payout, title });
      }
    }
  }

  for (const pos of bot.closed_positions || []) {
    const ms = parseIsoMs(pos.closed_at) ?? parseIsoMs(pos.opened_at);
    if (ms === null || ms > nowMs) continue;
    const rawPnl =
      pos.realized_pnl_usd !== null && pos.realized_pnl_usd !== undefined
        ? Number(pos.realized_pnl_usd)
        : pos.pnl_usd !== null && pos.pnl_usd !== undefined
          ? Number(pos.pnl_usd)
          : null;
    const pnl = rawPnl !== null && Number.isFinite(rawPnl) ? rawPnl : null;
    const costRaw =
      pos.entry_cost_usd !== null && pos.entry_cost_usd !== undefined && Number(pos.entry_cost_usd) > 0
        ? Number(pos.entry_cost_usd)
        : Number(pos.cost_usd ?? 0);
    const costUsd = Number.isFinite(costRaw) ? Math.max(0, costRaw) : 0;
    const payoutRaw =
      pos.payout_usd !== null && pos.payout_usd !== undefined && Number.isFinite(Number(pos.payout_usd))
        ? Math.max(0, Number(pos.payout_usd))
        : pnl !== null
          ? Math.max(0, costUsd + pnl)
          : 0;
    const title = shortenEventTitle(
      pos.city ? `${pos.city} · ${pos.bucket_label || ''}` : pos.market_label
    );
    closedPositions.push({ ms, pnl, costUsd, payoutUsd: payoutRaw, title });
  }

  // Fallback to closed_positions for realized close curve if log & events had none
  if (realizedCloses.length === 0 && closedPositions.length > 0) {
    for (const cp of closedPositions) {
      if (cp.pnl !== null) {
        realizedCloses.push({
          ms: cp.ms,
          pnl: cp.pnl,
          payout: cp.payoutUsd,
          title: cp.title,
        });
      }
    }
  }

  // Fallback to position opened_at if BUY logs were absent
  if (buys.length === 0) {
    for (const pos of [...(bot.open_positions || []), ...(bot.closed_positions || [])]) {
      const ms = parseIsoMs(pos.opened_at);
      if (ms !== null && ms <= nowMs) {
        const sizeUsd = Math.max(
          0,
          Number(pos.entry_cost_usd ?? pos.cost_usd ?? 0) || 0
        );
        buys.push({ ms, sizeUsd, title: shortenEventTitle(pos.market_label) });
      }
    }
  }

  buys.sort((a, b) => a.ms - b.ms);
  realizedCloses.sort((a, b) => a.ms - b.ms);
  closedPositions.sort((a, b) => a.ms - b.ms);
  openHolds.sort((a, b) => a.openMs - b.openMs);

  return { buys, realizedCloses, closedPositions, openHolds };
}

interface ProfitWindowCoreInput {
  initialDeposit: number;
  currentRealizedPnl: number;
  currentMtmPnl: number;
  nowMs: number;
  openHolds: OpenHold[];
  buyTimestamps: number[];
  realizedCloses: RealizedCloseEvent[];
  dailySeries: PnlSeriesPoint[];
  mtmHistory?: MtmHistoryPoint[];
}

function buildProfitWindowCore(
  input: ProfitWindowCoreInput,
  labels: { start: string; now: string },
  locale: string,
  timezone: string,
  period: ChartPeriod
): ProfitSeriesResult {
  const {
    initialDeposit,
    currentRealizedPnl,
    currentMtmPnl,
    nowMs,
    openHolds,
    buyTimestamps,
    realizedCloses,
    dailySeries,
    mtmHistory,
  } = input;

  const todayKey = getTzDateKey(nowMs, timezone);
  const currentUnrealizedPnl = Number((currentMtmPnl - currentRealizedPnl).toFixed(2));

  const mtmSnaps = parseMtmHistory(mtmHistory, nowMs);
  const firstMtmMs: number | null = mtmSnaps.length > 0 ? mtmSnaps[0].ms : null;

  // Last recorded real MTM snapshot per local calendar day (in user's timezone)
  const lastMtmByLocalDay = new Map<string, ParsedMtmSnapshot>();
  for (const snap of mtmSnaps) {
    lastMtmByLocalDay.set(getTzDateKey(snap.ms, timezone), snap);
  }

  // Only include daily rows with actual trading activity (skip-only days do NOT count as trades!)
  const dailyRealizedByDate = new Map<string, number>();
  const sortedDailyDates: string[] = [];
  for (const row of dailySeries) {
    if (!row.date) continue;
    const hasRowActivity =
      Number(row.buys || 0) > 0 ||
      Number(row.closes || 0) > 0 ||
      Math.abs(Number(row.realized_pnl_usd || 0)) > 0.004 ||
      Math.abs(Number(row.mtm_pnl_usd || 0)) > 0.004;
    if (!hasRowActivity) continue;
    dailyRealizedByDate.set(row.date, Number(row.realized_pnl_usd.toFixed(2)));
    sortedDailyDates.push(row.date);
  }
  sortedDailyDates.sort();

  const nonZeroMtmTs = mtmSnaps
    .filter(
      (s) =>
        Math.abs(s.realizedPnl) > 0.004 ||
        Math.abs(s.unrealizedMtm) > 0.004 ||
        Math.abs(s.totalMtmPnl) > 0.004
    )
    .map((s) => s.ms);

  const hasActivity =
    openHolds.length > 0 ||
    buyTimestamps.length > 0 ||
    realizedCloses.length > 0 ||
    sortedDailyDates.length > 0 ||
    nonZeroMtmTs.length > 0 ||
    Math.abs(currentRealizedPnl) > 0.004 ||
    Math.abs(currentMtmPnl) > 0.004;

  const allTradeTs = [
    ...buyTimestamps,
    ...realizedCloses.map((r) => r.ms),
    ...openHolds.map((o) => o.openMs),
    ...nonZeroMtmTs,
  ];
  const earliestEventMs =
    allTradeTs.length > 0 ? Math.min(...allTradeTs) : nowMs - 4 * 3600 * 1000;
  const earliestEventUtcDate = getTzDateKey(earliestEventMs, 'UTC');
  const earliestDailyMs =
    sortedDailyDates.length > 0 && sortedDailyDates[0] < earliestEventUtcDate
      ? parseIsoMs(`${sortedDailyDates[0]}T00:00:00Z`)
      : null;
  const earliestOverallMs =
    earliestDailyMs !== null ? Math.min(earliestEventMs, earliestDailyMs) : earliestEventMs;

  const realizedSumAll = realizedCloses.reduce((acc, r) => acc + r.pnl, 0);
  const hasRealizedEvents = realizedCloses.length > 0;
  const realizedDiff = hasRealizedEvents ? currentRealizedPnl - realizedSumAll : 0;
  const preEventsRealizedBase = Math.abs(realizedDiff) > 0.15 ? realizedDiff : 0;
  const tinyRoundingOffset = Math.abs(realizedDiff) <= 0.15 ? realizedDiff : 0;

  const evaluateDailyRealizedLookup = (
    dateKey: string,
    strictPriorDay = false
  ): number | null => {
    if (!strictPriorDay && dailyRealizedByDate.has(dateKey)) {
      return dailyRealizedByDate.get(dateKey)!;
    }
    let lastPrior: string | null = null;
    for (const d of sortedDailyDates) {
      if (strictPriorDay ? d < dateKey : d <= dateKey) lastPrior = d;
      else break;
    }
    if (lastPrior !== null) return dailyRealizedByDate.get(lastPrior)!;
    return null;
  };

  const evaluateRealizedAtMs = (tsMs: number, strictBefore = false): number => {
    if (!hasActivity) return 0;
    if (!strictBefore && tsMs >= nowMs) {
      return currentRealizedPnl;
    }
    if (tsMs < earliestOverallMs) {
      return 0;
    }
    if (tsMs < earliestEventMs) {
      const prior = evaluateDailyRealizedLookup(getTzDateKey(tsMs, 'UTC'), true);
      return prior !== null ? prior : 0;
    }

    let realizedAtTs = preEventsRealizedBase;
    for (const rc of realizedCloses) {
      if (strictBefore ? rc.ms < tsMs : rc.ms <= tsMs) {
        realizedAtTs += rc.pnl;
      }
    }
    if (
      hasRealizedEvents &&
      Math.abs(tinyRoundingOffset) <= 0.15 &&
      (strictBefore
        ? tsMs > realizedCloses[realizedCloses.length - 1].ms
        : tsMs >= realizedCloses[realizedCloses.length - 1].ms)
    ) {
      realizedAtTs += tinyRoundingOffset;
    }
    return Number(realizedAtTs.toFixed(2));
  };

  const evaluateCalendarDayEndRealized = (dateKey: string): number => {
    if (!hasActivity) return 0;
    if (dateKey >= todayKey) {
      return currentRealizedPnl;
    }
    const dayEndMs = getTzDayEndMs(dateKey, timezone);
    if (dayEndMs < earliestOverallMs) {
      return 0;
    }
    if (dayEndMs >= earliestEventMs) {
      return evaluateRealizedAtMs(dayEndMs);
    }
    const fromDaily = evaluateDailyRealizedLookup(dateKey);
    return fromDaily !== null ? fromDaily : 0;
  };

  const latestMtmAtOrBefore = (tsMs: number): ParsedMtmSnapshot | null => {
    if (firstMtmMs === null || tsMs < firstMtmMs) return null;
    let chosen: ParsedMtmSnapshot | null = null;
    for (const snap of mtmSnaps) {
      if (snap.ms <= tsMs) chosen = snap;
      else break;
    }
    return chosen;
  };

  const evaluateIntradayMtm = (
    nodeMs: number,
    nodeKind: string,
    nodeMtmSnap: ParsedMtmSnapshot | undefined,
    absRealized: number,
    isFirst: boolean,
    isLast: boolean
  ): { absMtm: number | null; unrealizedMtm: number | null; hasMtmSnapshot: boolean } => {
    if (!hasActivity) {
      return { absMtm: 0, unrealizedMtm: 0, hasMtmSnapshot: false };
    }
    if (isLast) {
      return {
        absMtm: currentMtmPnl,
        unrealizedMtm: currentUnrealizedPnl,
        hasMtmSnapshot: true,
      };
    }
    if (nodeMtmSnap) {
      return {
        absMtm: nodeMtmSnap.totalMtmPnl,
        unrealizedMtm: nodeMtmSnap.unrealizedMtm,
        hasMtmSnapshot: true,
      };
    }
    if (firstMtmMs === null || nodeMs < firstMtmMs) {
      return { absMtm: null, unrealizedMtm: null, hasMtmSnapshot: false };
    }
    const prevSnap = latestMtmAtOrBefore(nodeMs);
    if (!prevSnap) {
      return { absMtm: null, unrealizedMtm: null, hasMtmSnapshot: false };
    }
    const absMtm = prevSnap.totalMtmPnl;
    const unreal =
      isFirst || nodeKind === 'grid'
        ? prevSnap.unrealizedMtm
        : Number((absMtm - absRealized).toFixed(2));
    return { absMtm, unrealizedMtm: unreal, hasMtmSnapshot: true };
  };

  const finalizeResult = (
    points: ProfitCurvePoint[],
    baseRealized: number,
    baseMtm: number
  ): ProfitSeriesResult => {
    const deltaMtm = Number((currentMtmPnl - baseMtm).toFixed(2));
    const deltaRealized = Number((currentRealizedPnl - baseRealized).toFixed(2));
    const baseEquity = Math.max(1, initialDeposit + baseMtm);
    const deltaPct = Number(((deltaMtm / baseEquity) * 100).toFixed(2));
    return {
      points,
      periodMtmDeltaUsd: deltaMtm,
      periodRealizedDeltaUsd: deltaRealized,
      periodMtmDeltaPct: deltaPct,
      baselineMtmPnl: Number(baseMtm.toFixed(2)),
      baselineRealizedPnl: Number(baseRealized.toFixed(2)),
      hasActivity,
    };
  };

  const toUtcIso = (ms: number): string => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');

  // =========================================================================
  // MODE 0 & 1: 'today' (00:00 local Tomsk → Now) and '24h' (rolling 24h)
  // =========================================================================
  if (period === 'today' || period === '24h') {
    const windowStartMs =
      period === 'today' ? getTzDayStartMs(todayKey, timezone) : nowMs - 24 * 3600 * 1000;
    const baseRealized = evaluateRealizedAtMs(windowStartMs, true);
    const baseMtmSnap = latestMtmAtOrBefore(windowStartMs);
    const baseMtm = baseMtmSnap !== null ? baseMtmSnap.totalMtmPnl : baseRealized;

    interface IntradayNode {
      ms: number;
      kind: 'start' | 'grid' | 'hold' | 'close' | 'mtm' | 'now';
      eventNotes: string[];
      mtmSnap?: ParsedMtmSnapshot;
    }

    const groupedCloses: Array<{ ms: number; notes: string[] }> = [];
    for (const rc of realizedCloses) {
      if (rc.ms < windowStartMs || rc.ms > nowMs) continue;
      const note = rc.title
        ? `${rc.title} (${formatEventDelta(rc.pnl)})`
        : formatEventDelta(rc.pnl);
      const prev = groupedCloses[groupedCloses.length - 1];
      if (prev && rc.ms - prev.ms <= 2 * 60 * 1000) {
        prev.ms = rc.ms;
        prev.notes.push(note);
      } else {
        groupedCloses.push({ ms: rc.ms, notes: [note] });
      }
    }

    const windowMtmSnaps = mtmSnaps.filter((s) => s.ms >= windowStartMs && s.ms <= nowMs);

    const nodes: IntradayNode[] = [{ ms: windowStartMs, kind: 'start', eventNotes: [] }];

    const elapsedHours = Math.max(0, (nowMs - windowStartMs) / 3600000);
    let stepHours = 3;
    if (period === 'today') {
      if (elapsedHours <= 1.5) stepHours = 0.5;
      else if (elapsedHours <= 5) stepHours = 1;
      else if (elapsedHours <= 12) stepHours = 2;
      else stepHours = 3;
    }
    const stepMs = stepHours * 3600 * 1000;
    const minTailGapMs = period === 'today' && elapsedHours <= 2 ? 5 * 60 * 1000 : 20 * 60 * 1000;

    for (let ts = windowStartMs + stepMs; ts < nowMs - minTailGapMs; ts += stepMs) {
      const nearClose = groupedCloses.some((c) => Math.abs(c.ms - ts) < 25 * 60 * 1000);
      const nearMtm = windowMtmSnaps.some((s) => Math.abs(s.ms - ts) < 25 * 60 * 1000);
      if (!nearClose && !nearMtm) {
        nodes.push({ ms: ts, kind: 'grid', eventNotes: [] });
      }
    }

    for (const gc of groupedCloses) {
      if (gc.ms - windowStartMs < 60_000) {
        nodes[0].eventNotes.push(...gc.notes);
      } else {
        nodes.push({ ms: gc.ms, kind: 'close', eventNotes: gc.notes });
      }
    }

    for (const snap of windowMtmSnaps) {
      if (nowMs - snap.ms < 60_000) continue;
      if (snap.ms - windowStartMs < 60_000) {
        nodes[0].mtmSnap = snap;
        continue;
      }
      const nearCloseNode = nodes.find(
        (n) => n.kind === 'close' && Math.abs(n.ms - snap.ms) <= 60_000
      );
      if (nearCloseNode) {
        nearCloseNode.mtmSnap = snap;
      } else {
        nodes.push({ ms: snap.ms, kind: 'mtm', eventNotes: [], mtmSnap: snap });
      }
    }

    nodes.push({ ms: nowMs, kind: 'now', eventNotes: [] });
    nodes.sort((a, b) => a.ms - b.ms);

    const enriched: IntradayNode[] = [];
    for (const cur of nodes) {
      const prev = enriched[enriched.length - 1];
      if (prev && cur.kind === 'close' && cur.ms - prev.ms > 2 * 3600 * 1000) {
        const holdMs = cur.ms - Math.min(30 * 60 * 1000, Math.round((cur.ms - prev.ms) * 0.15));
        enriched.push({ ms: holdMs, kind: 'hold', eventNotes: [] });
      }
      if (
        cur.kind === 'now' &&
        prev &&
        (prev.kind === 'close' || prev.kind === 'mtm') &&
        cur.ms - prev.ms < 60_000
      ) {
        prev.kind = 'now';
        prev.ms = nowMs;
        prev.mtmSnap = undefined;
        continue;
      }
      enriched.push(cur);
    }

    const points: ProfitCurvePoint[] = enriched.map((node, idx) => {
      const isFirst = idx === 0;
      const isLast = idx === enriched.length - 1;
      const absRealized =
        isFirst && node.eventNotes.length === 0
          ? baseRealized
          : isLast
            ? currentRealizedPnl
            : !hasRealizedEvents && Math.abs(preEventsRealizedBase) <= 0.004 && node.mtmSnap
              ? node.mtmSnap.realizedPnl
              : evaluateRealizedAtMs(node.ms);
      const mtmEval = evaluateIntradayMtm(
        node.ms,
        node.kind,
        node.mtmSnap,
        absRealized,
        isFirst,
        isLast
      );
      const relRealized = Number((absRealized - baseRealized).toFixed(2));
      const relMtm =
        mtmEval.absMtm !== null ? Number((mtmEval.absMtm - baseMtm).toFixed(2)) : null;

      return {
        label: isLast ? labels.now : formatAxisHHMM(node.ms, locale, timezone),
        tooltipLabel: isLast
          ? `${labels.now} · ${formatTooltipTime(node.ms, locale, timezone)}`
          : formatTooltipTime(node.ms, locale, timezone),
        mtmPnl: relMtm,
        realizedPnl: relRealized,
        unrealizedMtm: mtmEval.unrealizedMtm,
        hasMtmSnapshot: mtmEval.hasMtmSnapshot,
        timestampUtc: toUtcIso(node.ms),
        eventNote: node.eventNotes.length > 0 ? node.eventNotes.join(' · ') : undefined,
        isLive: isLast,
      };
    });

    return finalizeResult(points, baseRealized, baseMtm);
  }

  // =========================================================================
  // MODE 2 & 3: '7d' (7 calendar days) and '30d' (30 calendar days)
  // Real MTM snapshots aggregated per local calendar day (last snapshot of day + live Now)
  // =========================================================================
  if (period === '7d' || period === '30d') {
    const dayCount = period === '7d' ? 7 : 30;
    const baselineDayKey = shiftIsoDate(todayKey, -dayCount);
    const baseRealized = evaluateCalendarDayEndRealized(baselineDayKey);
    const baseMtmSnap = latestMtmAtOrBefore(getTzDayEndMs(baselineDayKey, timezone));
    const baseMtm = baseMtmSnap !== null ? baseMtmSnap.totalMtmPnl : baseRealized;

    const points: ProfitCurvePoint[] = [];
    for (let offset = dayCount - 1; offset >= 0; offset--) {
      const dateKey = shiftIsoDate(todayKey, -offset);
      const isLast = offset === 0;
      const shortDay = formatShortDay(dateKey, locale);
      const absRealized = isLast ? currentRealizedPnl : evaluateCalendarDayEndRealized(dateKey);
      const pointMs = isLast ? nowMs : getTzDayEndMs(dateKey, timezone);

      let absMtm: number | null;
      let unrealizedMtm: number | null;
      let hasMtmSnapshot: boolean;
      if (!hasActivity) {
        absMtm = 0;
        unrealizedMtm = 0;
        hasMtmSnapshot = false;
      } else if (isLast) {
        absMtm = currentMtmPnl;
        unrealizedMtm = currentUnrealizedPnl;
        hasMtmSnapshot = true;
      } else {
        const daySnap = lastMtmByLocalDay.get(dateKey);
        if (daySnap) {
          absMtm = daySnap.totalMtmPnl;
          unrealizedMtm = daySnap.unrealizedMtm;
          hasMtmSnapshot = true;
        } else {
          absMtm = null;
          unrealizedMtm = null;
          hasMtmSnapshot = false;
        }
      }

      points.push({
        label: isLast ? labels.now : shortDay,
        tooltipLabel: isLast ? `${labels.now} · ${shortDay}` : shortDay,
        mtmPnl: absMtm !== null ? Number((absMtm - baseMtm).toFixed(2)) : null,
        realizedPnl: Number((absRealized - baseRealized).toFixed(2)),
        unrealizedMtm,
        hasMtmSnapshot,
        timestampUtc: toUtcIso(pointMs),
        isLive: isLast,
      });
    }

    return finalizeResult(points, baseRealized, baseMtm);
  }

  // =========================================================================
  // MODE 4: 'all' — Full real history from launch (`Start` … `Now`)
  // =========================================================================
  if (!hasActivity) {
    const startMs = getTzDayStartMs(todayKey, timezone);
    return finalizeResult(
      [
        {
          label: labels.start,
          tooltipLabel: `${labels.start} · ${formatTooltipTime(startMs, locale, timezone)}`,
          mtmPnl: 0,
          realizedPnl: 0,
          unrealizedMtm: 0,
          hasMtmSnapshot: false,
          timestampUtc: toUtcIso(startMs),
        },
        {
          label: labels.now,
          tooltipLabel: `${labels.now} · ${formatTooltipTime(nowMs, locale, timezone)}`,
          mtmPnl: 0,
          realizedPnl: 0,
          unrealizedMtm: 0,
          hasMtmSnapshot: false,
          timestampUtc: toUtcIso(nowMs),
          isLive: true,
        },
      ],
      0,
      0
    );
  }

  const totalHistoryHours = (nowMs - earliestOverallMs) / 3600000;

  if (totalHistoryHours >= 48 || sortedDailyDates.length >= 3) {
    const firstDateKey = getTzDateKey(earliestOverallMs, timezone);
    const dayDiff = Math.max(
      1,
      Math.round(
        (Date.parse(`${todayKey}T00:00:00Z`) - Date.parse(`${firstDateKey}T00:00:00Z`)) / 86400000
      )
    );
    const points: ProfitCurvePoint[] = [];
    const startAnchorDate = shiftIsoDate(firstDateKey, -1);
    const anchorSnap = lastMtmByLocalDay.get(startAnchorDate);
    points.push({
      label: labels.start,
      tooltipLabel: `${labels.start} · ${formatShortDay(startAnchorDate, locale)}`,
      mtmPnl: anchorSnap ? anchorSnap.totalMtmPnl : null,
      realizedPnl: 0,
      unrealizedMtm: anchorSnap ? anchorSnap.unrealizedMtm : null,
      hasMtmSnapshot: Boolean(anchorSnap),
      timestampUtc: toUtcIso(getTzDayEndMs(startAnchorDate, timezone)),
    });

    for (let i = 0; i <= dayDiff; i++) {
      const dateKey = shiftIsoDate(firstDateKey, i);
      const isLast = i === dayDiff;
      const shortDay = formatShortDay(dateKey, locale);
      const absRealized = isLast ? currentRealizedPnl : evaluateCalendarDayEndRealized(dateKey);
      const pointMs = isLast ? nowMs : getTzDayEndMs(dateKey, timezone);

      let absMtm: number | null;
      let unrealizedMtm: number | null;
      let hasMtmSnapshot: boolean;
      if (isLast) {
        absMtm = currentMtmPnl;
        unrealizedMtm = currentUnrealizedPnl;
        hasMtmSnapshot = true;
      } else {
        const daySnap = lastMtmByLocalDay.get(dateKey);
        if (daySnap) {
          absMtm = daySnap.totalMtmPnl;
          unrealizedMtm = daySnap.unrealizedMtm;
          hasMtmSnapshot = true;
        } else {
          absMtm = null;
          unrealizedMtm = null;
          hasMtmSnapshot = false;
        }
      }

      points.push({
        label: isLast ? labels.now : shortDay,
        tooltipLabel: isLast ? `${labels.now} · ${shortDay}` : shortDay,
        mtmPnl: absMtm,
        realizedPnl: absRealized,
        unrealizedMtm,
        hasMtmSnapshot,
        timestampUtc: toUtcIso(pointMs),
        isLive: isLast,
      });
    }
    return finalizeResult(points, 0, 0);
  }

  // Short history (< 48h): detailed event + real MTM timeline from Start to Now
  const startMs =
    earliestEventMs -
    Math.min(20 * 60 * 1000, Math.max(5 * 60 * 1000, (nowMs - earliestEventMs) * 0.04));

  interface TimelineNode {
    ms: number;
    kind: 'start' | 'buy' | 'hold' | 'close' | 'mtm' | 'now';
    eventNotes: string[];
    mtmSnap?: ParsedMtmSnapshot;
  }

  const nodes: TimelineNode[] = [{ ms: startMs, kind: 'start', eventNotes: [] }];

  const clusteredBuys: number[] = [];
  const buyGapMs = Math.max(45 * 60 * 1000, (nowMs - startMs) * 0.14);
  for (const ts of buyTimestamps) {
    if (ts <= startMs + 60_000 || ts >= nowMs - 2 * 60_000) continue;
    if (
      clusteredBuys.length === 0 ||
      ts - clusteredBuys[clusteredBuys.length - 1] >= buyGapMs
    ) {
      clusteredBuys.push(ts);
    }
  }
  for (const ts of clusteredBuys) {
    const nearClose = realizedCloses.some((c) => Math.abs(c.ms - ts) < 15 * 60 * 1000);
    const nearMtm = mtmSnaps.some((s) => Math.abs(s.ms - ts) < 15 * 60 * 1000);
    if (!nearClose && !nearMtm) nodes.push({ ms: ts, kind: 'buy', eventNotes: [] });
  }

  const groupedCloses: Array<{ ms: number; notes: string[] }> = [];
  for (const rc of realizedCloses) {
    if (rc.ms < startMs) continue;
    const note = rc.title
      ? `${rc.title} (${formatEventDelta(rc.pnl)})`
      : formatEventDelta(rc.pnl);
    const prev = groupedCloses[groupedCloses.length - 1];
    if (prev && rc.ms - prev.ms <= 2 * 60 * 1000) {
      prev.ms = rc.ms;
      prev.notes.push(note);
    } else {
      groupedCloses.push({ ms: rc.ms, notes: [note] });
    }
  }
  for (const gc of groupedCloses) {
    nodes.push({ ms: gc.ms, kind: 'close', eventNotes: gc.notes });
  }

  for (const snap of mtmSnaps) {
    if (snap.ms < startMs || nowMs - snap.ms < 60_000) continue;
    const nearNode = nodes.find(
      (n) =>
        (n.kind === 'close' || n.kind === 'buy' || n.kind === 'start') &&
        Math.abs(n.ms - snap.ms) <= 60_000
    );
    if (nearNode) {
      nearNode.mtmSnap = snap;
    } else {
      nodes.push({ ms: snap.ms, kind: 'mtm', eventNotes: [], mtmSnap: snap });
    }
  }

  nodes.push({ ms: nowMs, kind: 'now', eventNotes: [] });
  nodes.sort((a, b) => a.ms - b.ms);

  const enrichedNodes: TimelineNode[] = [];
  for (const cur of nodes) {
    const prev = enrichedNodes[enrichedNodes.length - 1];
    if (prev && cur.kind === 'close' && cur.ms - prev.ms > 2.5 * 3600 * 1000) {
      const preCloseMs =
        cur.ms - Math.min(35 * 60 * 1000, Math.round((cur.ms - prev.ms) * 0.16));
      enrichedNodes.push({ ms: preCloseMs, kind: 'hold', eventNotes: [] });
    }
    if (
      cur.kind === 'now' &&
      prev &&
      (prev.kind === 'close' || prev.kind === 'mtm') &&
      cur.ms - prev.ms < 60_000
    ) {
      prev.kind = 'now';
      prev.ms = nowMs;
      prev.mtmSnap = undefined;
      continue;
    }
    enrichedNodes.push(cur);
  }

  const points: ProfitCurvePoint[] = enrichedNodes.map((node, idx) => {
    const isFirst = idx === 0;
    const isLast = idx === enrichedNodes.length - 1;
    const absRealized = isFirst
      ? 0
      : isLast
        ? currentRealizedPnl
        : !hasRealizedEvents && Math.abs(preEventsRealizedBase) <= 0.004 && node.mtmSnap
          ? node.mtmSnap.realizedPnl
          : evaluateRealizedAtMs(node.ms);
    const mtmEval = evaluateIntradayMtm(
      node.ms,
      node.kind,
      node.mtmSnap,
      absRealized,
      isFirst,
      isLast
    );

    return {
      label: isFirst
        ? labels.start
        : isLast
          ? labels.now
          : formatAxisDateTime(node.ms, locale, timezone),
      tooltipLabel: isFirst
        ? `${labels.start} · ${formatTooltipTime(node.ms, locale, timezone)}`
        : isLast
          ? `${labels.now} · ${formatTooltipTime(node.ms, locale, timezone)}`
          : formatTooltipTime(node.ms, locale, timezone),
      mtmPnl: mtmEval.absMtm,
      realizedPnl: absRealized,
      unrealizedMtm: mtmEval.unrealizedMtm,
      hasMtmSnapshot: mtmEval.hasMtmSnapshot,
      timestampUtc: toUtcIso(node.ms),
      eventNote: node.eventNotes.length > 0 ? node.eventNotes.join(' · ') : undefined,
      isLive: isLast || undefined,
    };
  });

  return finalizeResult(points, 0, 0);
}

/**
 * Builds an honest, period-aware portfolio profit curve + period delta summary across all 5 periods
 * ('today' strictly from 00:00 Asia/Tomsk, '24h', '7d', '30d', 'all').
 */
export function buildPortfolioProfitWindow(
  snapshot: DashboardSnapshot,
  labels: { start: string; now: string },
  locale: string,
  timezone: string,
  period: ChartPeriod = '24h'
): ProfitSeriesResult {
  const summary = snapshot.summary;
  const initialDeposit = summary.initial_balance_usd > 0 ? summary.initial_balance_usd : 6000;
  const currentMtmPnl = Number((summary.mtm_equity_usd - summary.initial_balance_usd).toFixed(2));
  const currentRealizedPnl = Number(summary.realized_pnl_usd.toFixed(2));
  const nowMs = parseIsoMs(snapshot.collected_at) ?? Date.now();

  const openHolds: OpenHold[] = [];
  const buyTimestamps: number[] = [];
  const realizedCloses: RealizedCloseEvent[] = [];

  for (const bot of snapshot.bots || []) {
    const bd = extractBotTradeData(bot, nowMs, snapshot.events);
    openHolds.push(...bd.openHolds);
    buyTimestamps.push(...bd.buys.map((b) => b.ms));
    realizedCloses.push(...bd.realizedCloses);
  }

  // Include any snapshot-level events whose bot_id isn't in snapshot.bots (legacy test fixtures)
  const botIds = new Set((snapshot.bots || []).map((b) => b.id));
  for (const ev of snapshot.events || []) {
    if (botIds.has(ev.bot_id)) continue;
    const ms = parseIsoMs(ev.timestamp);
    if (ms === null || ms > nowMs) continue;
    const act = (ev.action || '').toUpperCase();
    if (act === 'BUY') {
      buyTimestamps.push(ms);
    } else if (
      (act === 'RESOLVE' || act === 'TAKE_PROFIT' || act === 'ARB_EARLY_EXIT' || act === 'BOND_EARLY_EXIT' || act === 'BOND_DISPUTE_STOP' || act === 'TRACKER_TP' || act === 'REWARD_PAYOUT' || act === 'MERGE' || act === 'ADVERSE_UNLOAD' || act === 'SELL') &&
      ev.pnl_usd !== null &&
      ev.pnl_usd !== undefined
    ) {
      const pnl = Number(ev.pnl_usd);
      if (Number.isFinite(pnl)) {
        realizedCloses.push({
          ms,
          pnl,
          payout: Math.max(0, Number(ev.size_usd ?? 0) || Math.max(0, pnl)),
          title: shortenEventTitle(ev.title),
        });
      }
    }
  }

  openHolds.sort((a, b) => a.openMs - b.openMs);
  buyTimestamps.sort((a, b) => a - b);
  realizedCloses.sort((a, b) => a.ms - b.ms);

  return buildProfitWindowCore(
    {
      initialDeposit,
      currentRealizedPnl,
      currentMtmPnl,
      nowMs,
      openHolds,
      buyTimestamps,
      realizedCloses,
      dailySeries: snapshot.analytics?.pnl_series || [],
      mtmHistory: snapshot.analytics?.mtm_history || [],
    },
    labels,
    locale,
    timezone,
    period
  );
}

export function buildPortfolioProfitSeries(
  snapshot: DashboardSnapshot,
  labels: { start: string; now: string },
  locale: string,
  timezone: string,
  period: ChartPeriod = '24h'
): ProfitCurvePoint[] {
  return buildPortfolioProfitWindow(snapshot, labels, locale, timezone, period).points;
}

/**
 * Builds an honest, strictly isolated profit curve + period delta summary for a single bot
 * across all 5 periods ('today', '24h', '7d', '30d', 'all').
 */
export function buildBotProfitWindow(
  bot: BotData,
  collectedAt: string | null | undefined,
  labels: { start: string; now: string },
  locale: string,
  timezone: string,
  period: ChartPeriod = '24h',
  fallbackEvents?: UnifiedEvent[]
): ProfitSeriesResult {
  const m = bot.metrics;
  const initialDeposit = m.initial_balance_usd > 0 ? m.initial_balance_usd : 200;
  const currentMtmPnl = Number((m.mtm_equity_usd - m.initial_balance_usd).toFixed(2));
  const currentRealizedPnl = Number(m.realized_pnl_usd.toFixed(2));
  const nowMs = parseIsoMs(collectedAt) ?? Date.now();

  const bd = extractBotTradeData(bot, nowMs, fallbackEvents);

  // Build fallback daily pnl_series from bot.daily_stats if bot.analytics is not yet populated
  let dailySeries: PnlSeriesPoint[] = bot.analytics?.pnl_series || [];
  if (dailySeries.length === 0 && (bot.daily_stats?.length ?? 0) > 0) {
    let cum = 0;
    const unreal = currentMtmPnl - currentRealizedPnl;
    dailySeries = bot.daily_stats.map((row, idx) => {
      cum = Number((cum + Number(row.realized_pnl_usd || 0)).toFixed(2));
      const isLast = idx === bot.daily_stats.length - 1;
      const mtm = Number((cum + (isLast ? unreal : 0)).toFixed(2));
      return {
        date: row.date,
        realized_pnl_usd: cum,
        mtm_pnl_usd: mtm,
        portfolio_mtm_usd: Number((initialDeposit + mtm).toFixed(2)),
        daily_realized_pnl_usd: Number(row.realized_pnl_usd || 0),
        buys: Number(row.buys || 0),
        closes: Number(row.closes || 0),
        wins: row.wins,
        losses: row.losses,
        skips: Number(row.skips || 0),
        buy_volume_usd: Number(row.buy_volume_usd || 0),
        payout_usd: row.payout_usd,
      };
    });
  }

  return buildProfitWindowCore(
    {
      initialDeposit,
      currentRealizedPnl,
      currentMtmPnl,
      nowMs,
      openHolds: bd.openHolds,
      buyTimestamps: bd.buys.map((b) => b.ms),
      realizedCloses: bd.realizedCloses,
      dailySeries,
      mtmHistory: bot.analytics?.mtm_history || [],
    },
    labels,
    locale,
    timezone,
    period
  );
}

interface ActivityCoreInput {
  nowMs: number;
  buys: BuyTradeEvent[];
  closes: Array<{ ms: number; pnl: number | null; payoutUsd: number }>;
  dailyActivity: DailyActivityPoint[];
}

function buildActivitySeriesCore(
  input: ActivityCoreInput,
  locale: string,
  timezone: string,
  period: ChartPeriod
): DailyDealBarPoint[] {
  const { nowMs, buys, closes, dailyActivity } = input;
  const todayKey = getTzDateKey(nowMs, timezone);

  if (period === 'today' || period === '24h') {
    const windowStartMs =
      period === 'today' ? getTzDayStartMs(todayKey, timezone) : nowMs - 24 * 3600 * 1000;
    const totalMs = Math.max(60_000, nowMs - windowStartMs);

    let bucketCount: number;
    let bucketMs: number;
    if (period === '24h') {
      bucketCount = 6;
      bucketMs = 4 * 3600 * 1000;
    } else {
      const elapsedH = totalMs / 3600000;
      const stepH = elapsedH <= 4 ? 1 : elapsedH <= 12 ? 2 : 3;
      bucketMs = stepH * 3600 * 1000;
      bucketCount = Math.max(1, Math.ceil(totalMs / bucketMs));
    }

    const buckets: DailyDealBarPoint[] = [];
    for (let i = 0; i < bucketCount; i++) {
      const bStart = windowStartMs + i * bucketMs;
      const bEnd = Math.min(nowMs, bStart + bucketMs);
      const lbl = formatAxisTime(bEnd, locale, timezone, 24);
      buckets.push({
        key: `${period}-${i}`,
        label: lbl,
        tooltipLabel: `${formatAxisTime(bStart, locale, timezone, 24)} – ${lbl}`,
        buys: 0,
        closes: 0,
        totalDeals: 0,
        wins: 0,
        losses: 0,
        turnoverUsd: 0,
        payoutUsd: 0,
        realizedPnlUsd: 0,
      });
    }

    for (const b of buys) {
      if (b.ms < windowStartMs || b.ms > nowMs) continue;
      const idx = Math.min(bucketCount - 1, Math.max(0, Math.floor((b.ms - windowStartMs) / bucketMs)));
      buckets[idx].buys += 1;
      buckets[idx].totalDeals += 1;
      buckets[idx].turnoverUsd = Number((buckets[idx].turnoverUsd + b.sizeUsd).toFixed(2));
    }

    for (const c of closes) {
      if (c.ms < windowStartMs || c.ms > nowMs) continue;
      const idx = Math.min(bucketCount - 1, Math.max(0, Math.floor((c.ms - windowStartMs) / bucketMs)));
      buckets[idx].closes += 1;
      buckets[idx].totalDeals += 1;
      buckets[idx].payoutUsd = Number((buckets[idx].payoutUsd + c.payoutUsd).toFixed(2));
      if (c.pnl !== null && Number.isFinite(c.pnl)) {
        buckets[idx].realizedPnlUsd = Number((buckets[idx].realizedPnlUsd + c.pnl).toFixed(2));
        if (c.pnl > 0.004) buckets[idx].wins += 1;
        else if (c.pnl < -0.004) buckets[idx].losses += 1;
      }
    }

    return buckets;
  }

  // Multi-day ('7d' | '30d' | 'all') aligned to local timezone dates
  const byDailyRow = new Map<string, DailyActivityPoint>();
  let earliestActiveDate = todayKey;
  for (const row of dailyActivity) {
    if (!row.date) continue;
    byDailyRow.set(row.date, row);
    if ((row.buys > 0 || row.closes > 0) && row.date < earliestActiveDate) {
      earliestActiveDate = row.date;
    }
  }

  const allEventMs = [...buys.map((b) => b.ms), ...closes.map((c) => c.ms)];
  const earliestEventMs = allEventMs.length > 0 ? Math.min(...allEventMs) : Infinity;

  const evByLocalDate = new Map<
    string,
    {
      buys: number;
      closes: number;
      wins: number;
      losses: number;
      turnoverUsd: number;
      payoutUsd: number;
      realizedPnlUsd: number;
    }
  >();

  const ensureDay = (dk: string) => {
    let entry = evByLocalDate.get(dk);
    if (!entry) {
      entry = {
        buys: 0,
        closes: 0,
        wins: 0,
        losses: 0,
        turnoverUsd: 0,
        payoutUsd: 0,
        realizedPnlUsd: 0,
      };
      evByLocalDate.set(dk, entry);
    }
    return entry;
  };

  for (const b of buys) {
    const dk = getTzDateKey(b.ms, timezone);
    if (dk < earliestActiveDate) earliestActiveDate = dk;
    const entry = ensureDay(dk);
    entry.buys += 1;
    entry.turnoverUsd = Number((entry.turnoverUsd + b.sizeUsd).toFixed(2));
  }
  for (const c of closes) {
    const dk = getTzDateKey(c.ms, timezone);
    if (dk < earliestActiveDate) earliestActiveDate = dk;
    const entry = ensureDay(dk);
    entry.closes += 1;
    entry.payoutUsd = Number((entry.payoutUsd + c.payoutUsd).toFixed(2));
    if (c.pnl !== null && Number.isFinite(c.pnl)) {
      entry.realizedPnlUsd = Number((entry.realizedPnlUsd + c.pnl).toFixed(2));
      if (c.pnl > 0.004) entry.wins += 1;
      else if (c.pnl < -0.004) entry.losses += 1;
    }
  }

  let dayCount = 7;
  if (period === '30d') {
    dayCount = 30;
  } else if (period === 'all') {
    const diffDays =
      Math.round(
        (Date.parse(`${todayKey}T00:00:00Z`) - Date.parse(`${earliestActiveDate}T00:00:00Z`)) /
          86400000
      ) + 1;
    dayCount = Math.max(7, Math.min(30, diffDays));
  }

  const out: DailyDealBarPoint[] = [];
  for (let offset = dayCount - 1; offset >= 0; offset--) {
    const isoDate = shiftIsoDate(todayKey, -offset);
    const dayEndMs = getTzDayEndMs(isoDate, timezone);
    const lbl = formatShortDay(isoDate, locale);

    if (evByLocalDate.has(isoDate) || (Number.isFinite(earliestEventMs) && dayEndMs >= earliestEventMs)) {
      const st = evByLocalDate.get(isoDate);
      const bCnt = st?.buys ?? 0;
      const cCnt = st?.closes ?? 0;
      out.push({
        key: isoDate,
        label: lbl,
        tooltipLabel: lbl,
        buys: bCnt,
        closes: cCnt,
        totalDeals: bCnt + cCnt,
        wins: st?.wins ?? 0,
        losses: st?.losses ?? 0,
        turnoverUsd: st?.turnoverUsd ?? 0,
        payoutUsd: st?.payoutUsd ?? 0,
        realizedPnlUsd: st?.realizedPnlUsd ?? 0,
      });
    } else {
      const row = byDailyRow.get(isoDate);
      const bCnt = Number(row?.buys || 0);
      const cCnt = Number(row?.closes || 0);
      out.push({
        key: isoDate,
        label: lbl,
        tooltipLabel: lbl,
        buys: bCnt,
        closes: cCnt,
        totalDeals: bCnt + cCnt,
        wins: Number(row?.wins || 0),
        losses: Number(row?.losses || 0),
        turnoverUsd: Number((row?.buy_volume_usd || 0).toFixed(2)),
        payoutUsd: Number((row?.payout_usd || 0).toFixed(2)),
        realizedPnlUsd: Number((row?.realized_pnl_usd || 0).toFixed(2)),
      });
    }
  }

  return out;
}

/**
 * Builds deals bar series matching the chosen period ('today', '24h', '7d', '30d', 'all')
 * for the entire active portfolio contour.
 */
export function buildPeriodActivitySeries(
  snapshot: DashboardSnapshot,
  locale: string,
  timezone: string,
  period: ChartPeriod = '7d'
): DailyDealBarPoint[] {
  const nowMs = parseIsoMs(snapshot.collected_at) ?? Date.now();
  const allBuys: BuyTradeEvent[] = [];
  const allCloses: Array<{ ms: number; pnl: number | null; payoutUsd: number }> = [];

  for (const bot of snapshot.bots || []) {
    const bd = extractBotTradeData(bot, nowMs, snapshot.events);
    allBuys.push(...bd.buys);
    if (bd.closedPositions.length > 0) {
      allCloses.push(
        ...bd.closedPositions.map((cp) => ({
          ms: cp.ms,
          pnl: cp.pnl,
          payoutUsd: cp.payoutUsd,
        }))
      );
    } else {
      allCloses.push(
        ...bd.realizedCloses.map((rc) => ({
          ms: rc.ms,
          pnl: rc.pnl,
          payoutUsd: rc.payout,
        }))
      );
    }
  }

  return buildActivitySeriesCore(
    {
      nowMs,
      buys: allBuys,
      closes: allCloses,
      dailyActivity: snapshot.analytics?.daily_activity || [],
    },
    locale,
    timezone,
    period
  );
}

/**
 * Builds strictly isolated deals bar series (with turnover, payouts, and W/L counts)
 * for a single bot across all 5 periods ('today', '24h', '7d', '30d', 'all').
 */
export function buildBotActivitySeries(
  bot: BotData,
  collectedAt: string | null | undefined,
  locale: string,
  timezone: string,
  period: ChartPeriod = '24h',
  fallbackEvents?: UnifiedEvent[]
): DailyDealBarPoint[] {
  const nowMs = parseIsoMs(collectedAt) ?? Date.now();
  const bd = extractBotTradeData(bot, nowMs, fallbackEvents);

  const closes =
    bd.closedPositions.length > 0
      ? bd.closedPositions.map((cp) => ({
          ms: cp.ms,
          pnl: cp.pnl,
          payoutUsd: cp.payoutUsd,
        }))
      : bd.realizedCloses.map((rc) => ({
          ms: rc.ms,
          pnl: rc.pnl,
          payoutUsd: rc.payout,
        }));

  return buildActivitySeriesCore(
    {
      nowMs,
      buys: bd.buys,
      closes,
      dailyActivity: bot.analytics?.daily_activity || bot.daily_stats || [],
    },
    locale,
    timezone,
    period
  );
}

/**
 * Builds an honest, event-driven chronological sparkline for each strategy card
 * using real realized close events + open-position MTM.
 */
export function buildBotSparklineSeries(
  bot: BotData,
  labels: { start: string; now: string },
  events?: UnifiedEvent[]
): StrategySparkSeries {
  const m = bot.metrics;
  const openPos = bot.open_positions || [];
  const closedPos = bot.closed_positions || [];
  const totalDelta = Math.abs(m.mtm_equity_usd - m.initial_balance_usd);
  const hasActivity =
    openPos.length > 0 ||
    closedPos.length > 0 ||
    Math.abs(m.realized_pnl_usd) > 0.01 ||
    totalDelta > 0.01;

  if (!hasActivity) {
    return { isIdle: true, points: [] };
  }

  const base = m.initial_balance_usd;
  const nowMs = Date.now();
  const bd = extractBotTradeData(bot, nowMs, events);
  const realizedCloses = bd.realizedCloses;
  const openHolds = bd.openHolds;
  const mtmSnaps = parseMtmHistory(bot.analytics?.mtm_history, nowMs);

  const allTs: number[] = [
    ...realizedCloses.map((r) => r.ms),
    ...openHolds.map((o) => o.openMs),
    ...bd.buys.map((b) => b.ms),
    ...mtmSnaps.map((s) => s.ms),
  ];

  if (allTs.length === 0 && (bot.sparkline?.length ?? 0) >= 2) {
    return {
      isIdle: false,
      points: bot.sparkline.map((pt) => ({ label: pt.label, value: pt.value })),
    };
  }

  const earliestMs = allTs.length > 0 ? Math.min(...allTs) : nowMs - 4 * 3600 * 1000;
  const spanMs = Math.max(30 * 60 * 1000, nowMs - earliestMs);
  const startMs = earliestMs - Math.min(20 * 60 * 1000, spanMs * 0.06);

  const checkpoints: number[] = [startMs, nowMs];
  for (const rc of realizedCloses) {
    checkpoints.push(rc.ms);
  }
  // Sample up to 24 real MTM snapshots evenly for a crisp sparkline
  if (mtmSnaps.length > 0) {
    const step = Math.max(1, Math.floor(mtmSnaps.length / 24));
    for (let i = 0; i < mtmSnaps.length; i += step) {
      checkpoints.push(mtmSnaps[i].ms);
    }
    checkpoints.push(mtmSnaps[mtmSnaps.length - 1].ms);
  } else {
    const anchorCount = 6;
    for (let i = 1; i < anchorCount; i++) {
      const ts = Math.round(startMs + ((nowMs - startMs) * i) / anchorCount);
      const nearClose = realizedCloses.some((c) => Math.abs(c.ms - ts) < 12 * 60 * 1000);
      if (!nearClose) checkpoints.push(ts);
    }
  }

  const uniqueTs = Array.from(new Set(checkpoints)).sort((a, b) => a - b);
  const firstMtmMs = mtmSnaps.length > 0 ? mtmSnaps[0].ms : null;

  const points: StrategySparkPoint[] = uniqueTs.map((ts, idx) => {
    if (idx === 0) {
      return { label: labels.start, value: Number(base.toFixed(2)) };
    }
    if (idx === uniqueTs.length - 1) {
      return { label: labels.now, value: Number(m.mtm_equity_usd.toFixed(2)) };
    }

    if (firstMtmMs !== null && ts >= firstMtmMs) {
      let chosen: ParsedMtmSnapshot | null = null;
      for (const s of mtmSnaps) {
        if (s.ms <= ts) chosen = s;
        else break;
      }
      if (chosen) {
        return {
          label: new Date(ts).toISOString().slice(11, 16),
          value: Number((base + chosen.totalMtmPnl).toFixed(2)),
        };
      }
    }

    let rVal = 0;
    for (const r of realizedCloses) {
      if (r.ms <= ts) rVal += r.pnl;
    }

    return {
      label: new Date(ts).toISOString().slice(11, 16),
      value: Number((base + rVal).toFixed(2)),
    };
  });

  return { isIdle: false, points };
}
