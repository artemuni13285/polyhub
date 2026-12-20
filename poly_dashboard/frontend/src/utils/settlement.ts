import type { TranslationDict } from '../i18n/types';
import type {
  DashboardSnapshot,
  NextSettlementSummary,
  OutcomeHint,
  PositionItem,
  SettlementInfo,
  SettlementPhase,
} from '../types';
import {
  resolveClosedPositions,
  type ClosedOutcomeKind,
  type ResolvedClosedPosition,
} from './closedPositions.ts';

export const DEFAULT_TIMEZONE = 'Asia/Tomsk';
export const DELAYED_SETTLEMENT_GRACE_MS = 4 * 3600 * 1000;
export const RECENT_CLOSED_FEED_LIMIT = 30;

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
  const livePrice =
    typeof pos.current_price === 'number' && Number.isFinite(pos.current_price)
      ? pos.current_price
      : (pos.mtm_source === 'clob_mid' || pos.mtm_source === 'empty_bids_zero') &&
          typeof pos.mtm_price === 'number' &&
          Number.isFinite(pos.mtm_price)
        ? pos.mtm_price
        : null;
  if (livePrice === null) return 'in_play';
  if (livePrice >= 0.85) return 'likely_win';
  if (livePrice <= 0.15) return 'likely_loss';
  return 'in_play';
}

export type WinChanceTone = 'high' | 'mid' | 'low';

function toFiniteNumber(value: number | null | undefined): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return value;
}

function clamp01(value: number): number {
  return Math.min(1, Math.max(0, value));
}

/**
 * Computes current market win probability in percent [0..100]:
 * prefers live `current_price` (or `clob_mid` `mtm_price`), falling back to `entry_price` / `entry_vwap`.
 */
export function getPositionWinChancePct(
  pos: Pick<
    PositionItem,
    'current_price' | 'mtm_price' | 'mtm_source' | 'entry_price' | 'entry_vwap' | 'effective_price'
  >
): number | null {
  const cur = toFiniteNumber(pos.current_price);
  if (cur !== null) {
    return Number((clamp01(cur) * 100).toFixed(1));
  }
  const mtm = toFiniteNumber(pos.mtm_price);
  if (mtm !== null && (pos.mtm_source === 'clob_mid' || pos.mtm_source !== 'entry_fallback')) {
    return Number((clamp01(mtm) * 100).toFixed(1));
  }
  return getEntryWinChancePct(pos);
}

/**
 * Computes entry win probability in percent [0..100] from entry price (used on Closed deal cards).
 */
export function getEntryWinChancePct(
  pos: Pick<PositionItem, 'entry_price' | 'entry_vwap' | 'effective_price'>
): number | null {
  const candidates = [
    toFiniteNumber(pos.entry_price),
    toFiniteNumber(pos.entry_vwap),
    toFiniteNumber(pos.effective_price),
  ];
  for (const c of candidates) {
    if (c !== null && c > 0) {
      return Number((clamp01(c) * 100).toFixed(1));
    }
  }
  return null;
}

/**
 * Formats win chance percent:
 * - 'precise': "50.5%", "44.5%", "61.5%", with clean integer "0%" and "100%" at endpoints.
 * - 'integer': rounded integer percent ("44%") for compact closed-deal metadata.
 */
export function fmtWinChancePct(
  pct: number | null | undefined,
  mode: 'precise' | 'integer' = 'precise'
): string | null {
  const n = toFiniteNumber(pct);
  if (n === null) return null;
  const clamped = Math.min(100, Math.max(0, n));
  if (mode === 'integer') {
    return `${Math.round(clamped)}%`;
  }
  const rounded = Math.round(clamped * 10) / 10;
  if (rounded <= 0) return '0%';
  if (rounded >= 100) return '100%';
  return `${rounded.toFixed(1)}%`;
}

/**
 * Color tone for current win chance:
 * - >= 65% => 'high' (green)
 * - 35%..65% => 'mid' (neutral/sky)
 * - < 35% => 'low' (red)
 */
export function getWinChanceTone(pct: number): WinChanceTone {
  if (pct >= 65) return 'high';
  if (pct < 35) return 'low';
  return 'mid';
}

export function winChanceColorClass(pct: number): string {
  const tone = getWinChanceTone(pct);
  if (tone === 'high') return 'text-emerald-600 dark:text-emerald-400';
  if (tone === 'low') return 'text-rose-600 dark:text-rose-400';
  return 'text-sky-600 dark:text-sky-300';
}

export type PayoutBoxTone = 'win' | 'loss' | 'neutral';

export interface FeedPayoutBoxData {
  tone: PayoutBoxTone;
  amountUsd: number | null;
  payoutUsd: number | null;
}

/**
 * Resolves the green/red Profit + Payout box for Open and Settling Trade Feed cards:
 * - `likely_loss` => red box with expected loss (`-cost_usd`) and `$0.00` payout.
 * - `in_play` / `likely_win` => green box with exact net win profit and potential payout.
 */
export function getOpenFeedPayoutBox(pos: PositionItem): FeedPayoutBoxData {
  const hint = resolveOutcomeHint(pos);
  const cost = Math.max(0, toFiniteNumber(pos.cost_usd) ?? 0);
  if (hint === 'likely_loss') {
    const lossAmount =
      cost > 0.004 ? Number((-Math.abs(cost)).toFixed(2)) : getPositionMtmPnl(pos);
    return {
      tone: 'loss',
      amountUsd: lossAmount,
      payoutUsd: 0,
    };
  }
  const potPayout =
    toFiniteNumber(pos.potential_payout_usd) ??
    toFiniteNumber(pos.win_potential?.payout_usd) ??
    toFiniteNumber(pos.shares) ??
    0;
  const winNet =
    toFiniteNumber(pos.win_potential?.net_profit_usd) ?? Number((potPayout - cost).toFixed(2));
  return {
    tone: 'win',
    amountUsd: Number(winNet.toFixed(2)),
    payoutUsd: Number(Math.max(0, potPayout).toFixed(2)),
  };
}

/**
 * Resolves the green/red Profit + Payout box for Closed Trade Feed cards:
 * - `PnL >= 0` => green box with booked profit and actual payout.
 * - `PnL < 0` => red box with booked loss and actual payout (`$0.00` on binary loss, or sale proceeds).
 */
export function getClosedFeedPayoutBox(
  row: Pick<ResolvedClosedPosition, 'realizedPnlUsd' | 'payoutUsd' | 'costUsd'>
): FeedPayoutBoxData {
  const pnl = toFiniteNumber(row.realizedPnlUsd);
  const rawPayout = toFiniteNumber(row.payoutUsd);
  if (pnl === null) {
    return {
      tone: 'neutral',
      amountUsd: null,
      payoutUsd: rawPayout !== null ? Number(Math.max(0, rawPayout).toFixed(2)) : null,
    };
  }
  const payout =
    rawPayout !== null
      ? Number(Math.max(0, rawPayout).toFixed(2))
      : Number(Math.max(0, (toFiniteNumber(row.costUsd) ?? 0) + pnl).toFixed(2));
  return {
    tone: pnl < -0.004 ? 'loss' : 'win',
    amountUsd: Number(pnl.toFixed(2)),
    payoutUsd: payout,
  };
}

export function payoutBoxClasses(tone: PayoutBoxTone): {
  container: string;
  amount: string;
} {
  if (tone === 'win') {
    return {
      container: 'bg-emerald-500/15 border-emerald-400/25',
      amount: 'text-emerald-700 dark:text-emerald-300',
    };
  }
  if (tone === 'loss') {
    return {
      container: 'bg-rose-500/15 border-rose-400/30',
      amount: 'text-rose-700 dark:text-rose-300',
    };
  }
  return {
    container: 'bg-slate-200/60 dark:bg-white/[0.05] border-slate-300/60 dark:border-white/10',
    amount: 'text-slate-600 dark:text-slate-300',
  };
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

export type FeedFilter = 'open' | 'settling' | 'closed';
export type LegacyFeedFilter = FeedFilter | 'all' | '24h';

export function shouldShowFeedSummary(filter: LegacyFeedFilter): boolean {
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
  filter: LegacyFeedFilter,
  nowMs: number
): PositionItem[] {
  if (filter === 'open' || filter === 'all') return positions;
  if (filter === 'closed') return [];
  return positions.filter((p) => {
    if (filter === 'settling') return getLivePhase(p.settlement, nowMs) === 'awaiting_oracle';
    return isWithin24Hours(p.settlement, nowMs);
  });
}

export function computeSettlementFeedSummary(
  positions: PositionItem[],
  filter: LegacyFeedFilter,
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

/**
 * Formats closed deal timestamp cleanly in user's locale & timezone (e.g., "17 дек., 21:30").
 */
export function fmtClosedFeedTime(
  iso: string | null | undefined,
  locale: string,
  timeZone: string = DEFAULT_TIMEZONE
): string {
  const ms = parseUtcMs(iso);
  if (ms === null) return '—';
  const opts: Intl.DateTimeFormatOptions = {
    timeZone,
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  };
  try {
    return new Intl.DateTimeFormat(locale, opts).format(new Date(ms));
  } catch {
    return new Intl.DateTimeFormat(locale, { ...opts, timeZone: DEFAULT_TIMEZONE }).format(
      new Date(ms)
    );
  }
}

export function getClosedFeedStatusMeta(
  kind: ClosedOutcomeKind,
  t: TranslationDict
): { label: string; desktopClass: string; mobileClass: string } {
  if (kind === 'win') {
    return {
      label: t.feed.closedWin,
      desktopClass:
        'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25',
      mobileClass: 'm-pill-pos',
    };
  }
  if (kind === 'loss') {
    return {
      label: t.feed.closedLoss,
      desktopClass: 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/25',
      mobileClass: 'm-pill-neg',
    };
  }
  if (kind === 'sold_profit') {
    return {
      label: t.feed.closedTakeProfit,
      desktopClass:
        'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25',
      mobileClass: 'm-pill-pos',
    };
  }
  if (kind === 'sold_loss') {
    return {
      label: t.feed.closedSold,
      desktopClass: 'bg-amber-500/15 text-amber-800 dark:text-amber-300 border-amber-400/30',
      mobileClass: 'm-pill-amber',
    };
  }
  if (kind === 'manual') {
    return {
      label: t.feed.closedManual,
      desktopClass: 'bg-amber-500/15 text-amber-800 dark:text-amber-300 border-amber-400/30',
      mobileClass: 'm-pill-amber',
    };
  }
  return {
    label: t.feed.closedNeutral,
    desktopClass:
      'bg-slate-200/70 dark:bg-white/[0.06] text-slate-600 dark:text-slate-300 border-slate-300/60 dark:border-white/10',
    mobileClass: 'm-pill-neutral',
  };
}

/**
 * Collects recent closed positions for the Trade Feed, preferring server-supplied `snapshot.recent_closed`
 * and falling back to `snapshot.bots[].closed_positions` when absent, strictly scoped to visible bots.
 */
export function collectRecentClosedPositions(
  snapshot: Pick<DashboardSnapshot, 'bots' | 'recent_closed'>,
  allowedBotIds?: Set<string> | null,
  limit: number = RECENT_CLOSED_FEED_LIMIT
): ResolvedClosedPosition[] {
  const bots = snapshot.bots || [];
  const visibleBotIds = new Set(bots.map((b) => b.id));
  const tradesLogByBot = new Map<string, Array<Record<string, unknown>>>();
  const botMetaById = new Map<string, { name: string; color: string; moduleType: string }>();

  for (const bot of bots) {
    botMetaById.set(bot.id, {
      name: bot.name,
      color: bot.accent_color,
      moduleType: bot.module_type,
    });
    const log = bot.details?.trades_log;
    if (Array.isArray(log)) {
      tradesLogByBot.set(bot.id, log as Array<Record<string, unknown>>);
    }
  }

  const isAllowed = (botId: string): boolean => {
    if (visibleBotIds.size > 0 && !visibleBotIds.has(botId)) return false;
    if (allowedBotIds && !allowedBotIds.has(botId)) return false;
    return true;
  };

  let resolvedRows: ResolvedClosedPosition[] = [];

  if (Array.isArray(snapshot.recent_closed) && snapshot.recent_closed.length > 0) {
    const grouped = new Map<string, PositionItem[]>();
    for (const raw of snapshot.recent_closed) {
      if (!raw || !isAllowed(raw.bot_id)) continue;
      const meta = botMetaById.get(raw.bot_id);
      const pos: PositionItem = {
        ...raw,
        bot_name: raw.bot_name || meta?.name || raw.bot_id,
        bot_color: raw.bot_color || meta?.color || '#6366f1',
        module_type: raw.module_type || meta?.moduleType,
      };
      const list = grouped.get(pos.bot_id) || [];
      list.push(pos);
      grouped.set(pos.bot_id, list);
    }
    for (const [bid, items] of grouped.entries()) {
      const res = resolveClosedPositions(items, tradesLogByBot.get(bid));
      resolvedRows.push(...res.rows);
    }
  } else {
    for (const bot of bots) {
      if (!isAllowed(bot.id)) continue;
      const items = (bot.closed_positions || []).map((p) => ({
        ...p,
        bot_id: p.bot_id || bot.id,
        bot_name: p.bot_name || bot.name,
        bot_color: p.bot_color || bot.accent_color,
        module_type: p.module_type || bot.module_type,
      }));
      if (items.length === 0) continue;
      const res = resolveClosedPositions(items, tradesLogByBot.get(bot.id));
      resolvedRows.push(...res.rows);
    }
  }

  resolvedRows.sort((a, b) => {
    const ta = parseUtcMs(a.position.closed_at) ?? parseUtcMs(a.position.opened_at) ?? 0;
    const tb = parseUtcMs(b.position.closed_at) ?? parseUtcMs(b.position.opened_at) ?? 0;
    if (tb !== ta) return tb - ta;
    return (b.position.id || 0) - (a.position.id || 0);
  });

  return resolvedRows.slice(0, Math.max(0, limit));
}
