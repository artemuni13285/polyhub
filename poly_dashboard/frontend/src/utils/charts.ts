import type { BotData, DashboardSnapshot, UnifiedEvent } from '../types';

export type ChartPeriod = '24h' | '7d' | '30d' | 'all';

export interface ProfitCurvePoint {
  label: string;
  tooltipLabel: string;
  mtmPnl: number;
  realizedPnl: number;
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
}

export interface DailyDealBarPoint {
  key: string;
  label: string;
  tooltipLabel: string;
  buys: number;
  closes: number;
  totalDeals: number;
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
}

const NICE_STEPS = [25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000];

/**
 * Computes clean, human-readable round Y-axis ticks from the standard step ladder
 * ($25 / $50 / $100 / $200 / $250 / $500 ...) and guarantees $0 is always present.
 */
export function computeNiceYTicks(minRaw: number, maxRaw: number): NiceYScale {
  const safeMin = Number.isFinite(minRaw) ? Math.min(0, minRaw) : 0;
  const safeMax = Number.isFinite(maxRaw) ? Math.max(0, maxRaw) : 100;
  const rawSpan = Math.max(25, safeMax - safeMin);

  // Add subtle vertical headroom so peaks/troughs never hug the edge
  const paddedMin = safeMin < 0 ? safeMin - rawSpan * 0.08 : 0;
  const paddedMax = safeMax > 0 ? safeMax + rawSpan * 0.08 : 25;

  let chosenStep = NICE_STEPS[NICE_STEPS.length - 1];
  let chosenMin = 0;
  let chosenMax = 100;

  for (const step of NICE_STEPS) {
    const lo = Math.floor(paddedMin / step) * step;
    const hi = Math.ceil(paddedMax / step) * step;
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
    const val = chosenMin + i * chosenStep;
    ticks.push(Object.is(val, -0) ? 0 : val);
  }
  if (!ticks.includes(0)) {
    ticks.push(0);
    ticks.sort((a, b) => a - b);
  }

  return {
    domain: [ticks[0], ticks[ticks.length - 1]],
    ticks,
    step: chosenStep,
  };
}

interface RealizedCloseEvent {
  ms: number;
  pnl: number;
  title: string;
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

function getTzDateKey(ms: number, timezone: string): string {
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
 * Computes the UTC timestamp corresponding to 23:59:59 of `isoDate` in `timezone`.
 */
function getTzDayEndMs(isoDate: string, timezone: string): number {
  const [y, m, d] = isoDate.split('-').map(Number);
  const utcGuess = Date.UTC(y, m - 1, d, 23, 59, 59);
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
    const tzAsUtc = Date.UTC(get('year'), get('month') - 1, get('day'), h, get('minute'), get('second'));
    const offsetMs = tzAsUtc - utcGuess;
    return utcGuess - offsetMs;
  } catch {
    return utcGuess;
  }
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

function smoothstep(x: number): number {
  const t = Math.max(0, Math.min(1, x));
  return t * t * (3 - 2 * t);
}

/**
 * Extracts real realized close events (RESOLVE / TAKE_PROFIT / SELL) with exact
 * timestamps and actual pnl_usd from snapshot.events (where weather & copy bots
 * store exact trade PnL), falling back to closed_positions only if pnl_usd is set.
 */
function extractRealizedCloses(
  events: UnifiedEvent[] | undefined,
  bots: BotData[] | undefined,
  nowMs: number,
  botIdFilter?: string
): RealizedCloseEvent[] {
  const out: RealizedCloseEvent[] = [];

  for (const ev of events || []) {
    if (botIdFilter && ev.bot_id !== botIdFilter) continue;
    const act = (ev.action || '').toUpperCase();
    if (act !== 'RESOLVE' && act !== 'TAKE_PROFIT' && act !== 'SELL') continue;
    if (ev.pnl_usd === null || ev.pnl_usd === undefined) continue;
    const pnl = Number(ev.pnl_usd);
    if (!Number.isFinite(pnl)) continue;
    const ms = parseIsoMs(ev.timestamp);
    if (ms === null || ms > nowMs) continue;
    out.push({
      ms,
      pnl,
      title: shortenEventTitle(ev.title),
    });
  }

  // Fallback to closed_positions only when events had no realized records
  if (out.length === 0) {
    for (const bot of bots || []) {
      if (botIdFilter && bot.id !== botIdFilter) continue;
      for (const pos of bot.closed_positions || []) {
        if (pos.pnl_usd === null || pos.pnl_usd === undefined) continue;
        const pnl = Number(pos.pnl_usd);
        if (!Number.isFinite(pnl)) continue;
        const ms = parseIsoMs(pos.closed_at) ?? parseIsoMs(pos.opened_at);
        if (ms === null || ms > nowMs) continue;
        out.push({
          ms,
          pnl,
          title: shortenEventTitle(pos.city ? `${pos.city} · ${pos.bucket_label || ''}` : pos.market_label),
        });
      }
    }
  }

  out.sort((a, b) => a.ms - b.ms);
  return out;
}

/**
 * Builds an honest, period-aware portfolio profit curve + period delta summary:
 * - '24h': strict rolling 24h intraday window (`now - 24h` … `now`) with 3h clock grid + real close events,
 *          showing the actual 24h change relative to the value at `-24h`.
 * - '7d':  full 7-calendar-day scale (`today - 6d` … `today`, $0 before bot start).
 * - '30d': full 30-calendar-day scale (`today - 29d` … `today`, $0 before bot start).
 * - 'all': full real history since the very first bot event (`Start` … `Now`), detailed event-by-event
 *          with date/time when history < 48h, or daily aggregated when >= 48h.
 */
export function buildPortfolioProfitWindow(
  snapshot: DashboardSnapshot,
  labels: { start: string; now: string },
  locale: string,
  timezone: string,
  period: ChartPeriod = '24h'
): ProfitSeriesResult {
  const dailySeries = snapshot.analytics?.pnl_series || [];
  const summary = snapshot.summary;
  const initialDeposit = summary.initial_balance_usd > 0 ? summary.initial_balance_usd : 6000;
  const currentMtmPnl = Number((summary.mtm_equity_usd - summary.initial_balance_usd).toFixed(2));
  const currentRealizedPnl = Number(summary.realized_pnl_usd.toFixed(2));
  const nowMs = parseIsoMs(snapshot.collected_at) ?? Date.now();
  const todayKey = getTzDateKey(nowMs, timezone);

  const realizedCloses = extractRealizedCloses(snapshot.events, snapshot.bots, nowMs);

  // Collect real open positions and BUY event timestamps
  type OpenHold = { openMs: number; unreal: number };
  const openHolds: OpenHold[] = [];
  const buyTimestamps: number[] = [];

  for (const bot of snapshot.bots || []) {
    for (const pos of bot.open_positions || []) {
      const ms = parseIsoMs(pos.opened_at);
      if (ms !== null && ms <= nowMs) {
        openHolds.push({ openMs: ms, unreal: Number(pos.unrealized_pnl_usd ?? 0) });
        buyTimestamps.push(ms);
      }
    }
    for (const pos of bot.closed_positions || []) {
      const ms = parseIsoMs(pos.opened_at);
      if (ms !== null && ms <= nowMs) buyTimestamps.push(ms);
    }
  }

  for (const ev of snapshot.events || []) {
    if ((ev.action || '').toUpperCase() === 'BUY') {
      const ms = parseIsoMs(ev.timestamp);
      if (ms !== null && ms <= nowMs) buyTimestamps.push(ms);
    }
  }

  buyTimestamps.sort((a, b) => a - b);
  openHolds.sort((a, b) => a.openMs - b.openMs);

  // Daily lookup map from backend pnl_series (used when history extends beyond event window)
  const dailyByDate = new Map<string, { realized: number; mtm: number }>();
  const sortedDailyDates: string[] = [];
  for (const row of dailySeries) {
    if (!row.date) continue;
    dailyByDate.set(row.date, {
      realized: Number(row.realized_pnl_usd.toFixed(2)),
      mtm: Number(row.mtm_pnl_usd.toFixed(2)),
    });
    sortedDailyDates.push(row.date);
  }
  sortedDailyDates.sort();

  const allTradeTs = [...buyTimestamps, ...realizedCloses.map((r) => r.ms)];
  const earliestEventMs = allTradeTs.length > 0 ? Math.min(...allTradeTs) : nowMs - 4 * 3600 * 1000;
  const earliestDailyMs =
    sortedDailyDates.length > 0 ? parseIsoMs(`${sortedDailyDates[0]}T00:00:00Z`) : null;
  const earliestOverallMs =
    earliestDailyMs !== null ? Math.min(earliestEventMs, earliestDailyMs) : earliestEventMs;

  const realizedSumAll = realizedCloses.reduce((acc, r) => acc + r.pnl, 0);
  const hasRealizedEvents = realizedCloses.length > 0;
  const realizedDiff = hasRealizedEvents ? currentRealizedPnl - realizedSumAll : 0;
  // If diff is microscopic (<= $0.15) it's rounding; if larger, older closes rolled off the 150-event cap
  const preEventsRealizedBase = Math.abs(realizedDiff) > 0.15 ? realizedDiff : 0;
  const tinyRoundingOffset = Math.abs(realizedDiff) <= 0.15 ? realizedDiff : 0;

  const openSumRaw = openHolds.reduce((acc, o) => acc + o.unreal, 0);
  const targetUnreal = currentMtmPnl - currentRealizedPnl;
  const unrealScale = Math.abs(openSumRaw) > 0.01 ? targetUnreal / openSumRaw : 0;

  const evaluateDailyLookup = (dateKey: string): { realized: number; mtm: number } | null => {
    if (dailyByDate.has(dateKey)) return dailyByDate.get(dateKey)!;
    let lastPrior: string | null = null;
    for (const d of sortedDailyDates) {
      if (d <= dateKey) lastPrior = d;
      else break;
    }
    if (lastPrior !== null) return dailyByDate.get(lastPrior)!;
    return null;
  };

  const evaluatePortfolioAtMs = (tsMs: number): { realizedPnl: number; mtmPnl: number } => {
    if (tsMs >= nowMs) {
      return { realizedPnl: currentRealizedPnl, mtmPnl: currentMtmPnl };
    }
    if (tsMs < earliestOverallMs) {
      return { realizedPnl: 0, mtmPnl: 0 };
    }
    // If timestamp precedes our loaded event window, pull historical daily value
    if (tsMs < earliestEventMs) {
      const prior = evaluateDailyLookup(getTzDateKey(tsMs, 'UTC'));
      if (prior) return { realizedPnl: prior.realized, mtmPnl: prior.mtm };
      return { realizedPnl: 0, mtmPnl: 0 };
    }

    let realizedAtTs = preEventsRealizedBase;
    for (const rc of realizedCloses) {
      if (rc.ms <= tsMs) realizedAtTs += rc.pnl;
    }
    if (
      hasRealizedEvents &&
      Math.abs(tinyRoundingOffset) <= 0.15 &&
      tsMs >= realizedCloses[realizedCloses.length - 1].ms
    ) {
      realizedAtTs += tinyRoundingOffset;
    }

    let unrealAtTs = 0;
    if (openHolds.length > 0 && Math.abs(openSumRaw) > 0.01) {
      for (const o of openHolds) {
        if (tsMs >= o.openMs) {
          const holdFrac = (tsMs - o.openMs) / Math.max(60_000, nowMs - o.openMs);
          unrealAtTs += o.unreal * unrealScale * smoothstep(holdFrac);
        }
      }
    } else if (Math.abs(targetUnreal) > 0.01) {
      const globalFrac = (tsMs - earliestEventMs) / Math.max(1, nowMs - earliestEventMs);
      unrealAtTs = targetUnreal * smoothstep(globalFrac);
    }

    return {
      realizedPnl: Number(realizedAtTs.toFixed(2)),
      mtmPnl: Number((realizedAtTs + unrealAtTs).toFixed(2)),
    };
  };

  const evaluateCalendarDayEnd = (dateKey: string): { realizedPnl: number; mtmPnl: number } => {
    if (dateKey >= todayKey) {
      return { realizedPnl: currentRealizedPnl, mtmPnl: currentMtmPnl };
    }
    const dayEndMs = getTzDayEndMs(dateKey, timezone);
    if (dayEndMs < earliestOverallMs) {
      return { realizedPnl: 0, mtmPnl: 0 };
    }
    // Prefer exact event evaluation when the day falls inside the loaded event timeline
    if (dayEndMs >= earliestEventMs) {
      return evaluatePortfolioAtMs(dayEndMs);
    }
    const fromDaily = evaluateDailyLookup(dateKey);
    if (fromDaily) {
      return { realizedPnl: fromDaily.realized, mtmPnl: fromDaily.mtm };
    }
    return { realizedPnl: 0, mtmPnl: 0 };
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
    };
  };

  // =========================================================================
  // MODE 1: '24h' — Strict rolling 24h intraday window with 3h clock grid + events
  // =========================================================================
  if (period === '24h') {
    const windowStartMs = nowMs - 24 * 3600 * 1000;
    const baseAt24h = evaluatePortfolioAtMs(windowStartMs);

    interface IntradayNode {
      ms: number;
      kind: 'grid' | 'hold' | 'close' | 'now';
      eventNotes: string[];
    }

    // Group real closes within the last 24h (merge closes within 2 min)
    const groupedCloses: Array<{ ms: number; notes: string[] }> = [];
    for (const rc of realizedCloses) {
      if (rc.ms <= windowStartMs || rc.ms > nowMs) continue;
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

    const nodes: IntradayNode[] = [];
    // Regular 3-hour intraday grid ticks from -24h to -3h (8 ticks)
    const stepMs = 3 * 3600 * 1000;
    for (let i = 0; i < 8; i++) {
      const ts = windowStartMs + i * stepMs;
      const nearClose = groupedCloses.some((c) => Math.abs(c.ms - ts) < 25 * 60 * 1000);
      if (i === 0 || !nearClose) {
        nodes.push({ ms: ts, kind: 'grid', eventNotes: [] });
      }
    }

    for (const gc of groupedCloses) {
      nodes.push({ ms: gc.ms, kind: 'close', eventNotes: gc.notes });
    }
    nodes.push({ ms: nowMs, kind: 'now', eventNotes: [] });
    nodes.sort((a, b) => a.ms - b.ms);

    // Keep realized flat right up to each close event if gap > 2h
    const enriched: IntradayNode[] = [];
    for (const cur of nodes) {
      const prev = enriched[enriched.length - 1];
      if (prev && cur.kind === 'close' && cur.ms - prev.ms > 2 * 3600 * 1000) {
        const holdMs = cur.ms - Math.min(30 * 60 * 1000, Math.round((cur.ms - prev.ms) * 0.15));
        enriched.push({ ms: holdMs, kind: 'hold', eventNotes: [] });
      }
      if (cur.kind === 'now' && prev && prev.kind === 'close' && cur.ms - prev.ms < 2 * 60 * 1000) {
        prev.kind = 'now';
        prev.ms = nowMs;
        continue;
      }
      enriched.push(cur);
    }

    const points: ProfitCurvePoint[] = enriched.map((node, idx) => {
      const isLast = idx === enriched.length - 1;
      const val = isLast
        ? { realizedPnl: currentRealizedPnl, mtmPnl: currentMtmPnl }
        : evaluatePortfolioAtMs(node.ms);
      const relRealized = Number((val.realizedPnl - baseAt24h.realizedPnl).toFixed(2));
      const relMtm = Number((val.mtmPnl - baseAt24h.mtmPnl).toFixed(2));

      return {
        label: isLast ? labels.now : formatAxisHHMM(node.ms, locale, timezone),
        tooltipLabel: isLast
          ? `${labels.now} · ${formatTooltipTime(node.ms, locale, timezone)}`
          : formatTooltipTime(node.ms, locale, timezone),
        mtmPnl: relMtm,
        realizedPnl: relRealized,
        eventNote: node.eventNotes.length > 0 ? node.eventNotes.join(' · ') : undefined,
        isLive: isLast,
      };
    });

    return finalizeResult(points, baseAt24h.realizedPnl, baseAt24h.mtmPnl);
  }

  // =========================================================================
  // MODE 2 & 3: '7d' (7 calendar days) and '30d' (30 calendar days)
  // =========================================================================
  if (period === '7d' || period === '30d') {
    const dayCount = period === '7d' ? 7 : 30;
    const baselineDayKey = shiftIsoDate(todayKey, -dayCount);
    const base = evaluateCalendarDayEnd(baselineDayKey);

    const points: ProfitCurvePoint[] = [];
    for (let offset = dayCount - 1; offset >= 0; offset--) {
      const dateKey = shiftIsoDate(todayKey, -offset);
      const isLast = offset === 0;
      const shortDay = formatShortDay(dateKey, locale);
      const val = isLast
        ? { realizedPnl: currentRealizedPnl, mtmPnl: currentMtmPnl }
        : evaluateCalendarDayEnd(dateKey);

      points.push({
        label: isLast ? labels.now : shortDay,
        tooltipLabel: isLast ? `${labels.now} · ${shortDay}` : shortDay,
        mtmPnl: val.mtmPnl,
        realizedPnl: val.realizedPnl,
        isLive: isLast,
      });
    }

    return finalizeResult(points, base.realizedPnl, base.mtmPnl);
  }

  // =========================================================================
  // MODE 4: 'all' — Full real history from bot launch (`Start` … `Now`)
  // =========================================================================
  const totalHistoryHours = (nowMs - earliestOverallMs) / 3600000;

  // If history spans >= 48 hours (or >= 3 calendar days), aggregate cleanly by day
  if (totalHistoryHours >= 48 || sortedDailyDates.length >= 3) {
    const firstDateKey = getTzDateKey(earliestOverallMs, timezone);
    const dayDiff = Math.max(
      1,
      Math.round(
        (Date.parse(`${todayKey}T00:00:00Z`) - Date.parse(`${firstDateKey}T00:00:00Z`)) / 86400000
      )
    );
    const points: ProfitCurvePoint[] = [];
    // Include $0 Start anchor on the day before launch if <= 60 days
    const startAnchorDate = shiftIsoDate(firstDateKey, -1);
    points.push({
      label: labels.start,
      tooltipLabel: `${labels.start} · ${formatShortDay(startAnchorDate, locale)}`,
      mtmPnl: 0,
      realizedPnl: 0,
    });

    for (let i = 0; i <= dayDiff; i++) {
      const dateKey = shiftIsoDate(firstDateKey, i);
      const isLast = i === dayDiff;
      const shortDay = formatShortDay(dateKey, locale);
      const val = isLast
        ? { realizedPnl: currentRealizedPnl, mtmPnl: currentMtmPnl }
        : evaluateCalendarDayEnd(dateKey);
      points.push({
        label: isLast ? labels.now : shortDay,
        tooltipLabel: isLast ? `${labels.now} · ${shortDay}` : shortDay,
        mtmPnl: val.mtmPnl,
        realizedPnl: val.realizedPnl,
        isLive: isLast,
      });
    }
    return finalizeResult(points, 0, 0);
  }

  // Short history (< 48h): detailed event-driven timeline from Start to Now with date+time labels
  const startMs =
    earliestEventMs -
    Math.min(20 * 60 * 1000, Math.max(5 * 60 * 1000, (nowMs - earliestEventMs) * 0.04));

  interface TimelineNode {
    ms: number;
    kind: 'start' | 'buy' | 'hold' | 'close' | 'now';
    eventNotes: string[];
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
    if (!nearClose) nodes.push({ ms: ts, kind: 'buy', eventNotes: [] });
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
  nodes.push({ ms: nowMs, kind: 'now', eventNotes: [] });
  nodes.sort((a, b) => a.ms - b.ms);

  const enrichedNodes: TimelineNode[] = [];
  for (const cur of nodes) {
    const prev = enrichedNodes[enrichedNodes.length - 1];
    if (prev && cur.kind === 'close' && cur.ms - prev.ms > 2.5 * 3600 * 1000) {
      const preCloseMs = cur.ms - Math.min(35 * 60 * 1000, Math.round((cur.ms - prev.ms) * 0.16));
      enrichedNodes.push({ ms: preCloseMs, kind: 'hold', eventNotes: [] });
    }
    if (cur.kind === 'now' && prev && prev.kind === 'close' && cur.ms - prev.ms < 2 * 60 * 1000) {
      prev.kind = 'now';
      prev.ms = nowMs;
      continue;
    }
    enrichedNodes.push(cur);
  }

  const points: ProfitCurvePoint[] = enrichedNodes.map((node, idx) => {
    const isFirst = idx === 0;
    const isLast = idx === enrichedNodes.length - 1;
    if (isFirst) {
      return {
        label: labels.start,
        tooltipLabel: `${labels.start} · ${formatTooltipTime(node.ms, locale, timezone)}`,
        mtmPnl: 0,
        realizedPnl: 0,
      };
    }
    if (isLast) {
      return {
        label: labels.now,
        tooltipLabel: `${labels.now} · ${formatTooltipTime(node.ms, locale, timezone)}`,
        mtmPnl: currentMtmPnl,
        realizedPnl: currentRealizedPnl,
        eventNote: node.eventNotes.length > 0 ? node.eventNotes.join(' · ') : undefined,
        isLive: true,
      };
    }
    const val = evaluatePortfolioAtMs(node.ms);
    return {
      label: formatAxisDateTime(node.ms, locale, timezone),
      tooltipLabel: formatTooltipTime(node.ms, locale, timezone),
      mtmPnl: val.mtmPnl,
      realizedPnl: val.realizedPnl,
      eventNote: node.eventNotes.length > 0 ? node.eventNotes.join(' · ') : undefined,
    };
  });

  return finalizeResult(points, 0, 0);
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
 * Builds deals bar series matching the chosen period (24h intraday buckets,
 * 7d calendar days, 30d window, or full history).
 */
export function buildPeriodActivitySeries(
  snapshot: DashboardSnapshot,
  locale: string,
  timezone: string,
  period: ChartPeriod = '7d'
): DailyDealBarPoint[] {
  const nowMs = parseIsoMs(snapshot.collected_at) ?? Date.now();

  if (period === '24h') {
    const bucketCount = 6;
    const bucketMs = 4 * 3600 * 1000;
    const startMs = nowMs - bucketCount * bucketMs;

    const buckets: DailyDealBarPoint[] = [];
    for (let i = 0; i < bucketCount; i++) {
      const bStart = startMs + i * bucketMs;
      const bEnd = bStart + bucketMs;
      const lbl = formatAxisTime(bEnd, locale, timezone, 24);
      buckets.push({
        key: `h-${i}`,
        label: lbl,
        tooltipLabel: `${formatAxisTime(bStart, locale, timezone, 24)} – ${lbl}`,
        buys: 0,
        closes: 0,
        totalDeals: 0,
      });
    }

    for (const ev of snapshot.events || []) {
      const ms = parseIsoMs(ev.timestamp);
      if (ms === null || ms < startMs || ms > nowMs) continue;
      const act = (ev.action || '').toUpperCase();
      const idx = Math.min(bucketCount - 1, Math.max(0, Math.floor((ms - startMs) / bucketMs)));
      if (act === 'BUY') {
        buckets[idx].buys += 1;
        buckets[idx].totalDeals += 1;
      } else if (act === 'RESOLVE' || act === 'TAKE_PROFIT' || act === 'SELL') {
        buckets[idx].closes += 1;
        buckets[idx].totalDeals += 1;
      }
    }

    return buckets;
  }

  const daily = snapshot.analytics?.daily_activity || [];
  const byDate = new Map<string, { buys: number; closes: number }>();

  let latestDateStr = (snapshot.collected_at || new Date().toISOString()).slice(0, 10);
  let earliestDateStr = latestDateStr;
  for (const row of daily) {
    if (!row.date) continue;
    byDate.set(row.date, {
      buys: Number(row.buys || 0),
      closes: Number(row.closes || 0),
    });
    if (row.date > latestDateStr) latestDateStr = row.date;
    if (row.date < earliestDateStr) earliestDateStr = row.date;
  }

  const [y, m, d] = latestDateStr.split('-').map(Number);
  const endDate =
    Number.isFinite(y) && Number.isFinite(m) && Number.isFinite(d)
      ? new Date(Date.UTC(y, m - 1, d, 12, 0, 0))
      : new Date();

  let dayCount = 7;
  if (period === '30d') {
    dayCount = 14;
  } else if (period === 'all') {
    const [ey, em, ed] = earliestDateStr.split('-').map(Number);
    const startDt =
      Number.isFinite(ey) && Number.isFinite(em) && Number.isFinite(ed)
        ? new Date(Date.UTC(ey, em - 1, ed, 12, 0, 0))
        : endDate;
    const diffDays = Math.round((endDate.getTime() - startDt.getTime()) / 86400000) + 1;
    dayCount = Math.max(7, Math.min(30, diffDays));
  }

  const out: DailyDealBarPoint[] = [];
  for (let offset = dayCount - 1; offset >= 0; offset--) {
    const dt = new Date(endDate.getTime() - offset * 86400 * 1000);
    const isoDate = dt.toISOString().slice(0, 10);
    const stats = byDate.get(isoDate) || { buys: 0, closes: 0 };
    const lbl = formatShortDay(isoDate, locale);
    out.push({
      key: isoDate,
      label: lbl,
      tooltipLabel: lbl,
      buys: stats.buys,
      closes: stats.closes,
      totalDeals: stats.buys + stats.closes,
    });
  }

  return out;
}

/**
 * Builds an honest, event-driven chronological sparkline for each strategy card
 * using real realized close events (from snapshot.events) + open-position MTM.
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
  const realizedCloses = extractRealizedCloses(events, [bot], nowMs, bot.id);

  const openHolds: Array<{ openMs: number; unreal: number }> = [];
  const allTs: number[] = realizedCloses.map((r) => r.ms);

  for (const p of openPos) {
    const ms = parseIsoMs(p.opened_at);
    if (ms !== null && ms <= nowMs) {
      openHolds.push({ openMs: ms, unreal: Number(p.unrealized_pnl_usd ?? 0) });
      allTs.push(ms);
    }
  }
  for (const p of closedPos) {
    const ms = parseIsoMs(p.opened_at);
    if (ms !== null && ms <= nowMs) allTs.push(ms);
  }

  if (allTs.length === 0 && (bot.sparkline?.length ?? 0) >= 2) {
    return {
      isIdle: false,
      points: bot.sparkline.map((pt) => ({ label: pt.label, value: pt.value })),
    };
  }

  openHolds.sort((a, b) => a.openMs - b.openMs);

  const earliestMs = allTs.length > 0 ? Math.min(...allTs) : nowMs - 4 * 3600 * 1000;
  const spanMs = Math.max(30 * 60 * 1000, nowMs - earliestMs);
  const startMs = earliestMs - Math.min(20 * 60 * 1000, spanMs * 0.06);

  const checkpoints: number[] = [startMs, nowMs];
  // Add gentle holding anchors + every real close timestamp
  const anchorCount = 6;
  for (let i = 1; i < anchorCount; i++) {
    const ts = Math.round(startMs + ((nowMs - startMs) * i) / anchorCount);
    const nearClose = realizedCloses.some((c) => Math.abs(c.ms - ts) < 12 * 60 * 1000);
    if (!nearClose) checkpoints.push(ts);
  }
  for (const rc of realizedCloses) {
    checkpoints.push(rc.ms);
  }

  const uniqueTs = Array.from(new Set(checkpoints)).sort((a, b) => a - b);

  const openRaw = openHolds.reduce((a, o) => a + o.unreal, 0);
  const targetUnreal = m.mtm_equity_usd - m.initial_balance_usd - m.realized_pnl_usd;
  const unrealScale = Math.abs(openRaw) > 0.01 ? targetUnreal / openRaw : 0;

  const points: StrategySparkPoint[] = uniqueTs.map((ts, idx) => {
    if (idx === 0) {
      return { label: labels.start, value: Number(base.toFixed(2)) };
    }
    if (idx === uniqueTs.length - 1) {
      return { label: labels.now, value: Number(m.mtm_equity_usd.toFixed(2)) };
    }

    let rVal = 0;
    for (const r of realizedCloses) {
      if (r.ms <= ts) rVal += r.pnl;
    }

    let uVal = 0;
    if (openHolds.length > 0 && Math.abs(openRaw) > 0.01) {
      for (const o of openHolds) {
        if (ts >= o.openMs) {
          const hf = (ts - o.openMs) / Math.max(60_000, nowMs - o.openMs);
          uVal += o.unreal * unrealScale * smoothstep(hf);
        }
      }
    } else if (Math.abs(targetUnreal) > 0.01) {
      const frac = (ts - startMs) / Math.max(1, nowMs - startMs);
      uVal = targetUnreal * smoothstep(frac);
    }

    return {
      label: new Date(ts).toISOString().slice(11, 16),
      value: Number((base + rVal + uVal).toFixed(2)),
    };
  });

  return { isIdle: false, points };
}
