import type { TranslationDict } from '../i18n/types';
import type {
  NextSettlementSummary,
  OutcomeHint,
  PositionItem,
  SettlementInfo,
  SettlementPhase,
} from '../types';

export const DEFAULT_TIMEZONE = 'Asia/Tomsk';
export const DELAYED_SETTLEMENT_GRACE_MS = 4 * 3600 * 1000;

export function parseUtcMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

export function getLivePhase(
  settlement: Pick<SettlementInfo, 'phase' | 'market_end_utc'> | null | undefined,
  nowMs: number
): SettlementPhase {
  if (!settlement) return 'unknown';
  const endMs = parseUtcMs(settlement.market_end_utc);
  if (endMs === null) return settlement.phase === 'unknown' ? 'unknown' : settlement.phase;
  return nowMs >= endMs ? 'awaiting_oracle' : 'in_progress';
}

/**
 * Returns true when a position is in `awaiting_oracle` AND more than 4 hours
 * have passed since `resolve_end_utc` (overdue / delayed oracle settlement).
 */
export function isSettlementDelayed(
  settlement: Pick<
    SettlementInfo,
    'phase' | 'market_end_utc' | 'resolve_start_utc' | 'resolve_end_utc'
  > | null | undefined,
  nowMs: number
): boolean {
  if (!settlement) return false;
  if (getLivePhase(settlement, nowMs) !== 'awaiting_oracle') return false;
  const windowEndMs =
    parseUtcMs(settlement.resolve_end_utc) ??
    parseUtcMs(settlement.resolve_start_utc) ??
    parseUtcMs(settlement.market_end_utc);
  if (windowEndMs === null) return false;
  return nowMs > windowEndMs + DELAYED_SETTLEMENT_GRACE_MS;
}

/**
 * Sort group priority for upcoming settlements:
 * 0 = Fresh `awaiting_oracle` (within oracle window + 4h grace)
 * 1 = Upcoming `in_progress`
 * 2 = Delayed / overdue `awaiting_oracle` (> resolve_end_utc + 4h)
 * 3 = Unknown date
 */
export function getSettlementSortGroup(
  settlement: Pick<
    SettlementInfo,
    'phase' | 'market_end_utc' | 'resolve_start_utc' | 'resolve_end_utc'
  > | null | undefined,
  nowMs: number
): 0 | 1 | 2 | 3 {
  const phase = getLivePhase(settlement, nowMs);
  if (phase === 'awaiting_oracle') {
    return isSettlementDelayed(settlement, nowMs) ? 2 : 0;
  }
  if (phase === 'in_progress') return 1;
  return 3;
}

export function getSecondsToEnd(
  settlement: Pick<SettlementInfo, 'market_end_utc'> | null | undefined,
  nowMs: number
): number | null {
  const endMs = parseUtcMs(settlement?.market_end_utc);
  if (endMs === null) return null;
  return Math.floor((endMs - nowMs) / 1000);
}

export function isWithin24Hours(
  settlement: Pick<SettlementInfo, 'phase' | 'market_end_utc'> | null | undefined,
  nowMs: number
): boolean {
  const phase = getLivePhase(settlement, nowMs);
  if (phase === 'awaiting_oracle') return true;
  if (phase !== 'in_progress') return false;
  const sec = getSecondsToEnd(settlement, nowMs);
  return sec !== null && sec <= 86400;
}

export function fmtCountdown(seconds: number | null, t: TranslationDict): string {
  if (seconds === null) return t.status.tbd;
  if (seconds <= 0) return t.status.settling;
  const totalMins = Math.ceil(seconds / 60);
  if (totalMins < 1) return t.time.lessThanMin;
  const days = Math.floor(totalMins / (60 * 24));
  const hours = Math.floor((totalMins % (60 * 24)) / 60);
  const mins = totalMins % 60;
  if (days > 0) {
    return hours > 0
      ? `${t.time.inPrefix} ${days}${t.time.dayShort} ${hours}${t.time.hourShort}`
      : `${t.time.inPrefix} ${days}${t.time.dayShort}`;
  }
  if (hours > 0) {
    return mins > 0
      ? `${t.time.inPrefix} ${hours}${t.time.hourShort} ${mins}${t.time.minShort}`
      : `${t.time.inPrefix} ${hours}${t.time.hourShort}`;
  }
  return `${t.time.inPrefix} ${mins}${t.time.minShort}`;
}

export function fmtTzHHMM(
  iso: string | null | undefined,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string {
  const ms = parseUtcMs(iso);
  if (ms === null) return '—';
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(new Date(ms));
  } catch {
    return new Intl.DateTimeFormat(locale, {
      timeZone: DEFAULT_TIMEZONE,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(new Date(ms));
  }
}

function getTzDayOffset(targetMs: number, nowMs: number, timeZone: string): number {
  const fmt = new Intl.DateTimeFormat('en-CA', {
    timeZone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  });
  const targetKey = fmt.format(new Date(targetMs));
  const nowKey = fmt.format(new Date(nowMs));
  const t0 = Date.parse(`${nowKey}T00:00:00Z`);
  const t1 = Date.parse(`${targetKey}T00:00:00Z`);
  return Math.round((t1 - t0) / 86400000);
}

export function fmtTzRelativeDay(
  iso: string | null | undefined,
  nowMs: number,
  t: TranslationDict,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string {
  const ms = parseUtcMs(iso);
  if (ms === null) return '';
  let diffDays = 0;
  try {
    diffDays = getTzDayOffset(ms, nowMs, timeZone);
  } catch {
    diffDays = getTzDayOffset(ms, nowMs, DEFAULT_TIMEZONE);
  }
  if (diffDays === 0) return t.time.today;
  if (diffDays === 1) return t.time.tomorrow;
  if (diffDays === -1) return t.time.yesterday;
  return new Intl.DateTimeFormat(locale, {
    timeZone,
    day: 'numeric',
    month: 'short',
  })
    .format(new Date(ms))
    .replace('.', '');
}

function formatShortTzDate(ms: number, locale: string, timeZone: string): string {
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone,
      day: 'numeric',
      month: 'short',
    })
      .format(new Date(ms))
      .replace('.', '');
  } catch {
    return new Intl.DateTimeFormat(locale, {
      timeZone: DEFAULT_TIMEZONE,
      day: 'numeric',
      month: 'short',
    })
      .format(new Date(ms))
      .replace('.', '');
  }
}

export function fmtTzShortEstimate(
  settlement: SettlementInfo | null | undefined,
  nowMs: number,
  t: TranslationDict,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string {
  if (!settlement) return t.status.tbd;
  const targetIso = settlement.resolve_start_utc || settlement.market_end_utc;
  const targetMs = parseUtcMs(targetIso);
  if (!targetIso || targetMs === null) return t.status.tbd;
  const hhmm = fmtTzHHMM(targetIso, locale, timeZone);

  let diffDays = 0;
  try {
    diffDays = getTzDayOffset(targetMs, nowMs, timeZone);
  } catch {
    diffDays = getTzDayOffset(targetMs, nowMs, DEFAULT_TIMEZONE);
  }

  if (isSettlementDelayed(settlement, nowMs)) {
    if (diffDays === -1) return `${t.time.yesterday} ~${hhmm}`;
    return `${formatShortTzDate(targetMs, locale, timeZone)} · ~${hhmm}`;
  }

  const dayLabel = fmtTzRelativeDay(targetIso, nowMs, t, locale, timeZone);
  if (Math.abs(diffDays) > 1) {
    return `${dayLabel} · ~${hhmm}`;
  }
  return `${dayLabel} ~${hhmm}`;
}

/**
 * Formats the compact time label on cards in the Upcoming Settlements feed:
 * - Delayed settlements ALWAYS include the date ("вчера ~08:00" or "12 дек · ~08:00")
 * - Settlements beyond the next 24h ALWAYS include short date ("14 дек · ~08:00")
 * - Fresh / upcoming settlements within 24h show compact "~00:59"
 */
export function fmtFeedSettlementTime(
  settlement: SettlementInfo | null | undefined,
  nowMs: number,
  t: TranslationDict,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string {
  if (!settlement) return '';
  const targetIso = settlement.resolve_start_utc || settlement.market_end_utc;
  const targetMs = parseUtcMs(targetIso);
  if (!targetIso || targetMs === null) return '';
  const hhmm = fmtTzHHMM(targetIso, locale, timeZone);
  if (hhmm === '—') return '';

  let diffDays = 0;
  try {
    diffDays = getTzDayOffset(targetMs, nowMs, timeZone);
  } catch {
    diffDays = getTzDayOffset(targetMs, nowMs, DEFAULT_TIMEZONE);
  }

  if (isSettlementDelayed(settlement, nowMs)) {
    if (diffDays === -1) return `${t.time.yesterday} ~${hhmm}`;
    return `${formatShortTzDate(targetMs, locale, timeZone)} · ~${hhmm}`;
  }

  const deltaMs = targetMs - nowMs;
  if (deltaMs > 24 * 3600 * 1000 || deltaMs < -24 * 3600 * 1000) {
    return `${formatShortTzDate(targetMs, locale, timeZone)} · ~${hhmm}`;
  }

  return `~${hhmm}`;
}

export function fmtSettlementTooltip(
  settlement: SettlementInfo | null | undefined,
  nowMs: number,
  t: TranslationDict,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE,
  tzShort: string = 'Томск'
): string {
  if (!settlement || !settlement.market_end_utc) {
    return t.time.dateTbdTooltip;
  }
  const phase = getLivePhase(settlement, nowMs);
  const endDay = fmtTzRelativeDay(settlement.market_end_utc, nowMs, t, locale, timeZone);
  const endClock = `${endDay}, ${fmtTzHHMM(settlement.market_end_utc, locale, timeZone)} (${tzShort})`;
  const resStart = fmtTzHHMM(
    settlement.resolve_start_utc || settlement.market_end_utc,
    locale,
    timeZone
  );
  const resEnd = fmtTzHHMM(settlement.resolve_end_utc, locale, timeZone);
  const resDay = fmtTzRelativeDay(
    settlement.resolve_start_utc || settlement.market_end_utc,
    nowMs,
    t,
    locale,
    timeZone
  );
  const lines: string[] = [];
  if (phase === 'awaiting_oracle') {
    lines.push(
      isSettlementDelayed(settlement, nowMs)
        ? t.status.settlingDelayedTooltip
        : t.status.settlingTooltip
    );
  }
  lines.push(`${t.time.closeTimeLabel}: ${endClock}`);
  if (settlement.local_end_str && settlement.local_timezone) {
    lines.push(`${t.time.localTimeLabel} (${settlement.local_timezone}): ${settlement.local_end_str}`);
  }
  lines.push(`${t.time.payoutWindowLabel}: ${resDay}, ~${resStart}–${resEnd} (${tzShort})`);
  return lines.join('\n');
}

export function fmtBotNextSettlement(
  next: NextSettlementSummary | null | undefined,
  nowMs: number,
  t: TranslationDict,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string | null {
  if (!next) return null;
  const phase = getLivePhase(next, nowMs);
  const targetIso = next.resolve_start_utc || next.market_end_utc;
  const hhmm = fmtTzHHMM(targetIso, locale, timeZone);
  if (phase === 'awaiting_oracle') {
    return hhmm !== '—' ? `${t.time.settlementAt} ~${hhmm}` : t.status.settling.toLowerCase();
  }
  if (phase === 'in_progress') {
    return hhmm !== '—' ? `${t.time.settlementAt} ~${hhmm}` : fmtCountdown(getSecondsToEnd(next, nowMs), t);
  }
  return t.status.tbd.toLowerCase();
}

export function resolveOutcomeHint(pos: PositionItem): OutcomeHint {
  if (pos.outcome_hint) return pos.outcome_hint;
  if (pos.mtm_source !== 'clob_mid' || pos.mtm_price === undefined) return 'in_play';
  if (pos.mtm_price >= 0.85) return 'likely_win';
  if (pos.mtm_price <= 0.15) return 'likely_loss';
  return 'in_play';
}

export function comparePositionsBySettlement(
  a: PositionItem,
  b: PositionItem,
  nowMs: number,
  direction: 'asc' | 'desc' = 'asc'
): number {
  const rank = (p: PositionItem): [number, number] => {
    const group = getSettlementSortGroup(p.settlement, nowMs);
    // For in_progress (group 1), sort strictly by market_end_utc (same timestamp as the "in Xh Ym" countdown timer).
    // For awaiting_oracle (groups 0 and 2), sort by expected payout start (resolve_start_utc).
    const ms =
      group === 1
        ? (parseUtcMs(p.settlement?.market_end_utc) ??
            parseUtcMs(p.settlement?.resolve_start_utc) ??
            Number.POSITIVE_INFINITY)
        : (parseUtcMs(p.settlement?.resolve_start_utc) ??
            parseUtcMs(p.settlement?.market_end_utc) ??
            Number.POSITIVE_INFINITY);
    return [group, group === 3 ? Number.POSITIVE_INFINITY : ms];
  };

  const [ra, ta] = rank(a);
  const [rb, tb] = rank(b);

  if (ra === 3 && rb !== 3) return 1;
  if (rb === 3 && ra !== 3) return -1;

  let cmp = ra - rb;
  if (cmp === 0) cmp = ta - tb;
  if (cmp === 0) cmp = a.id - b.id;
  return direction === 'asc' ? cmp : -cmp;
}

export type FeedFilter = 'all' | '24h' | 'settling';

export function shouldShowFeedSummary(filter: FeedFilter): boolean {
  return filter === 'settling';
}

export interface SettlementFeedSummary {
  count: number;
  mtmPnlUsd: number;
  winProfitUsd: number;
}

/**
 * Single source of truth for a position's honest live MTM PnL (`mtm_value - cost_usd`),
 * rounded to 2 decimal places so card values always sum to the exact cent of strip & KPI totals.
 */
export function getPositionMtmPnl(
  pos: Pick<PositionItem, 'unrealized_pnl_usd' | 'mtm_value_usd' | 'cost_usd'>
): number {
  if (typeof pos.unrealized_pnl_usd === 'number' && Number.isFinite(pos.unrealized_pnl_usd)) {
    return Number(pos.unrealized_pnl_usd.toFixed(2));
  }
  const cost = Number(pos.cost_usd || 0);
  const mtmVal =
    typeof pos.mtm_value_usd === 'number' && Number.isFinite(pos.mtm_value_usd)
      ? pos.mtm_value_usd
      : cost;
  return Number((mtmVal - cost).toFixed(2));
}

export function filterPositionsByFeedTab(
  positions: PositionItem[],
  filter: FeedFilter,
  nowMs: number
): PositionItem[] {
  if (filter === 'all') return positions;
  return positions.filter((p) => {
    if (filter === 'settling') return getLivePhase(p.settlement, nowMs) === 'awaiting_oracle';
    return isWithin24Hours(p.settlement, nowMs);
  });
}

export function computeSettlementFeedSummary(
  positions: PositionItem[],
  filter: FeedFilter,
  nowMs: number
): SettlementFeedSummary {
  const subset = filterPositionsByFeedTab(positions, filter, nowMs);
  let mtmCents = 0;
  let winProfit = 0;
  for (const p of subset) {
    mtmCents += Math.round(getPositionMtmPnl(p) * 100);
    winProfit += p.win_potential?.net_profit_usd ?? 0;
  }
  return {
    count: subset.length,
    mtmPnlUsd: Number((mtmCents / 100).toFixed(2)),
    winProfitUsd: Number(winProfit.toFixed(2)),
  };
}
