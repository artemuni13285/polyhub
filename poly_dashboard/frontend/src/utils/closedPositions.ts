import type { BotData, PositionItem } from '../types';

export type ClosedOutcomeKind =
  | 'win'
  | 'loss'
  | 'sold_profit'
  | 'sold_loss'
  | 'manual'
  | 'closed';

export interface StrategyFinancialMetrics {
  closedCount: number;
  openCount: number;
  totalDealsCount: number;
  closedTurnoverUsd: number;
  openTurnoverUsd: number;
  totalTurnoverUsd: number;
  initialDepositUsd: number;
  bankrollMultiplier: number;
  realizedPnlUsd: number;
  turnoverYieldPct: number | null;
  winsCount: number;
  lossesCount: number;
  manualCount: number;
  winRatePct: number | null;
  avgStakeUsd: number | null;
  avgWinUsd: number | null;
  avgLossUsd: number | null;
  maxDrawdownUsd: number;
  maxDrawdownPct: number;
}

export interface ResolvedClosedPosition {
  position: PositionItem;
  kind: ClosedOutcomeKind;
  costUsd: number;
  payoutUsd: number | null;
  realizedPnlUsd: number | null;
  roiPct: number | null;
}

export interface ClosedPositionsTotals {
  totalCostUsd: number;
  totalPayoutUsd: number;
  totalRealizedPnlUsd: number;
  totalRoiPct: number;
  resolvedCount: number;
}

interface CloseLogCandidate {
  idx: number;
  action: string;
  tokenId: string;
  city: string;
  bucket: string;
  side: string;
  market: string;
  timestampMs: number | null;
  shares: number | null;
  sizeUsd: number | null;
  feeUsd: number;
  pnlUsd: number | null;
}

function parseTsMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const norm = iso.includes('T') ? iso : iso.replace(' ', 'T');
  const withTz = /(?:Z|[+-]\d{2}:?\d{2})$/.test(norm) ? norm : `${norm}Z`;
  const ms = Date.parse(withTz);
  return Number.isFinite(ms) ? ms : null;
}

const VALID_CLOSE_KINDS = new Set<ClosedOutcomeKind>([
  'win',
  'loss',
  'sold_profit',
  'sold_loss',
  'manual',
  'closed',
]);

function classifyClosedKind(
  status: string | undefined,
  realizedPnlUsd: number | null,
  matchedAction?: string
): ClosedOutcomeKind {
  const st = (status || '').toUpperCase();
  if (st.includes('MANUAL')) return 'manual';
  const act = (matchedAction || '').toUpperCase();
  if (act === 'SELL' || act === 'TAKE_PROFIT' || act === 'ARB_EARLY_EXIT' || act === 'BOND_EARLY_EXIT' || act === 'BOND_DISPUTE_STOP' || act === 'TRACKER_TP' || act === 'MERGE' || act === 'ADVERSE_UNLOAD') {
    if (realizedPnlUsd !== null) {
      if (realizedPnlUsd > 0.004) return 'sold_profit';
      if (realizedPnlUsd < -0.004) return 'sold_loss';
    }
    return 'closed';
  }
  if (realizedPnlUsd !== null) {
    if (realizedPnlUsd > 0.004) return 'win';
    if (realizedPnlUsd < -0.004) return 'loss';
  }
  return 'closed';
}

/**
 * Resolves actual realized payout, PnL, ROI, and status kind for every closed position.
 * - Prefers server-computed fields (`entry_cost_usd`, `payout_usd`, `realized_pnl_usd`,
 *   `roi_pct`, `close_status`) from `hub_collector.py` as the primary source of truth.
 * - Keeps client-side `trades_log` matching as a fallback for legacy/mock snapshots.
 */
export function resolveClosedPositions(
  closedPositions: PositionItem[],
  tradesLog?: Array<Record<string, unknown>>
): { rows: ResolvedClosedPosition[]; totals: ClosedPositionsTotals } {
  const closeLogs: CloseLogCandidate[] = [];
  if (Array.isArray(tradesLog)) {
    tradesLog.forEach((raw, idx) => {
      const act = String(raw.action || '').toUpperCase();
      if (act !== 'RESOLVE' && act !== 'SELL' && act !== 'TAKE_PROFIT' && act !== 'ARB_EARLY_EXIT' && act !== 'BOND_EARLY_EXIT' && act !== 'BOND_DISPUTE_STOP' && act !== 'TRACKER_TP' && act !== 'REWARD_PAYOUT' && act !== 'MERGE' && act !== 'ADVERSE_UNLOAD') return;
      const pnlVal = raw.pnl_usd;
      const pnlNum = pnlVal !== null && pnlVal !== undefined && Number.isFinite(Number(pnlVal))
        ? Number(pnlVal)
        : null;
      const sizeVal = raw.size_usd;
      const sizeNum = sizeVal !== null && sizeVal !== undefined && Number.isFinite(Number(sizeVal))
        ? Number(sizeVal)
        : null;
      const feeVal = raw.fee_usd;
      const feeNum = feeVal !== null && feeVal !== undefined && Number.isFinite(Number(feeVal))
        ? Number(feeVal)
        : 0;
      const sharesVal = raw.shares;
      const sharesNum = sharesVal !== null && sharesVal !== undefined && Number.isFinite(Number(sharesVal))
        ? Number(sharesVal)
        : null;
      closeLogs.push({
        idx,
        action: act,
        tokenId: String(raw.token_id || '').trim(),
        city: String(raw.city || '').trim().toLowerCase(),
        bucket: String(raw.bucket_label || '').trim().toLowerCase(),
        side: String(raw.side || raw.outcome || '').trim().toUpperCase(),
        market: String(raw.market_question || raw.question || '').trim().toLowerCase(),
        timestampMs: parseTsMs(typeof raw.timestamp === 'string' ? raw.timestamp : null),
        shares: sharesNum,
        sizeUsd: sizeNum,
        feeUsd: feeNum,
        pnlUsd: pnlNum,
      });
    });
  }

  const usedLogIdxs = new Set<number>();

  const findMatchingLog = (p: PositionItem): CloseLogCandidate | null => {
    const pToken = String(p.token_id || '').trim();
    const pCity = String(p.city || '').trim().toLowerCase();
    const pBucket = String(p.bucket_label || '').trim().toLowerCase();
    const pSide = String(p.side || p.outcome || '').trim().toUpperCase();
    const pMarket = String(p.market_question || p.question || p.market_label || '').trim().toLowerCase();
    const pClosedMs = parseTsMs(p.closed_at);

    let best: CloseLogCandidate | null = null;
    let bestScore = -1;

    for (const c of closeLogs) {
      if (usedLogIdxs.has(c.idx)) continue;
      let score = 0;

      // Key match: token_id, or weather (city + bucket + side), or copy (market + side)
      const tokenMatch = Boolean(pToken && c.tokenId && pToken === c.tokenId);
      const weatherMatch = Boolean(
        pCity && c.city && pCity === c.city &&
        (!pBucket || !c.bucket || pBucket === c.bucket) &&
        (!pSide || !c.side || pSide === c.side)
      );
      const marketMatch = Boolean(
        pMarket && c.market && pMarket === c.market &&
        (!pSide || !c.side || pSide === c.side)
      );

      if (!tokenMatch && !weatherMatch && !marketMatch) continue;
      if (tokenMatch) score += 100;
      if (weatherMatch) score += 80;
      if (marketMatch) score += 60;

      if (pClosedMs !== null && c.timestampMs !== null) {
        const diffMs = Math.abs(pClosedMs - c.timestampMs);
        if (diffMs <= 2000) score += 50;
        else if (diffMs <= 60_000) score += 30;
        else if (diffMs <= 600_000) score += 10;
      }

      if (c.shares !== null && Number.isFinite(p.shares) && Math.abs(c.shares - p.shares) < 0.05) {
        score += 20;
      }

      if (score > bestScore) {
        bestScore = score;
        best = c;
      }
    }

    if (best !== null) {
      usedLogIdxs.add(best.idx);
    }
    return best;
  };

  let totalCostUsd = 0;
  let totalPayoutUsd = 0;
  let totalRealizedPnlUsd = 0;
  let resolvedCount = 0;

  const rows: ResolvedClosedPosition[] = closedPositions.map((p) => {
    const serverEntryCost =
      p.entry_cost_usd !== null &&
      p.entry_cost_usd !== undefined &&
      Number.isFinite(Number(p.entry_cost_usd)) &&
      Number(p.entry_cost_usd) > 0
        ? Number(p.entry_cost_usd)
        : null;
    let costUsd = serverEntryCost !== null ? serverEntryCost : Number(p.cost_usd || 0);

    const serverRealizedPnl =
      p.realized_pnl_usd !== null &&
      p.realized_pnl_usd !== undefined &&
      Number.isFinite(Number(p.realized_pnl_usd))
        ? Number(p.realized_pnl_usd)
        : p.pnl_usd !== null && p.pnl_usd !== undefined && Number.isFinite(Number(p.pnl_usd))
          ? Number(p.pnl_usd)
          : null;

    const serverPayout =
      p.payout_usd !== null &&
      p.payout_usd !== undefined &&
      Number.isFinite(Number(p.payout_usd))
        ? Math.max(0, Number(p.payout_usd))
        : null;

    let realizedPnlUsd: number | null = serverRealizedPnl;
    let payoutUsd: number | null = serverPayout;
    let matchedAction: string | undefined;

    if (realizedPnlUsd !== null) {
      if (payoutUsd === null) {
        if (p.exit_price !== null && p.exit_price !== undefined && Number.isFinite(Number(p.exit_price))) {
          payoutUsd = Number((p.shares * Number(p.exit_price)).toFixed(2));
        } else {
          payoutUsd = Math.max(0, Number((costUsd + realizedPnlUsd).toFixed(2)));
        }
      }
    } else {
      const matched = findMatchingLog(p);
      if (matched && matched.pnlUsd !== null) {
        matchedAction = matched.action;
        realizedPnlUsd = Number(matched.pnlUsd.toFixed(2));
        payoutUsd =
          matched.sizeUsd !== null
            ? Math.max(0, Number((matched.sizeUsd - matched.feeUsd).toFixed(2)))
            : Math.max(0, Number((costUsd + realizedPnlUsd).toFixed(2)));
      }
    }

    if (costUsd <= 0.004 && payoutUsd !== null && realizedPnlUsd !== null) {
      costUsd = Math.max(0, Number((payoutUsd - realizedPnlUsd).toFixed(2)));
    }

    totalCostUsd += costUsd;

    const serverRoi =
      p.roi_pct !== null && p.roi_pct !== undefined && Number.isFinite(Number(p.roi_pct))
        ? Number(p.roi_pct)
        : null;
    const roiPct =
      serverRoi !== null
        ? serverRoi
        : realizedPnlUsd !== null && costUsd > 0.004
          ? Number(((realizedPnlUsd / costUsd) * 100).toFixed(1))
          : null;

    if (realizedPnlUsd !== null && payoutUsd !== null) {
      totalPayoutUsd += payoutUsd;
      totalRealizedPnlUsd += realizedPnlUsd;
      resolvedCount += 1;
    }

    const serverCloseStatus = String(p.close_status || '').trim() as ClosedOutcomeKind;
    const kind: ClosedOutcomeKind = VALID_CLOSE_KINDS.has(serverCloseStatus)
      ? serverCloseStatus
      : classifyClosedKind(p.status, realizedPnlUsd, matchedAction);

    return {
      position: p,
      kind,
      costUsd: Number(costUsd.toFixed(2)),
      payoutUsd: payoutUsd !== null ? Number(payoutUsd.toFixed(2)) : null,
      realizedPnlUsd: realizedPnlUsd !== null ? Number(realizedPnlUsd.toFixed(2)) : null,
      roiPct,
    };
  });

  // Sort most recently closed first
  rows.sort((a, b) => {
    const ta = parseTsMs(a.position.closed_at) ?? 0;
    const tb = parseTsMs(b.position.closed_at) ?? 0;
    return tb - ta;
  });

  const totalRoiPct =
    totalCostUsd > 0 ? Number(((totalRealizedPnlUsd / totalCostUsd) * 100).toFixed(1)) : 0;

  return {
    rows,
    totals: {
      totalCostUsd: Number(totalCostUsd.toFixed(2)),
      totalPayoutUsd: Number(totalPayoutUsd.toFixed(2)),
      totalRealizedPnlUsd: Number(totalRealizedPnlUsd.toFixed(2)),
      totalRoiPct,
      resolvedCount,
    },
  };
}

/**
 * Computes institutional-grade strategy financial metrics (turnover, bankroll velocity,
 * yield on settled turnover, win rate, avg stake/win/loss, and closed max drawdown).
 */
export function computeStrategyFinancialMetrics(bot: BotData): StrategyFinancialMetrics {
  const tradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;
  const closedPositions = bot.closed_positions || [];
  const openPositions = bot.open_positions || [];
  const resolved = resolveClosedPositions(closedPositions, tradesLog);

  const initialDepositUsd = Number(bot.metrics?.initial_balance_usd || 2000);
  const closedTurnoverUsd = resolved.totals.totalCostUsd;
  const openTurnoverRaw =
    openPositions.length > 0
      ? openPositions.reduce((sum, p) => sum + Number(p.cost_usd || 0), 0)
      : Number(bot.metrics?.open_cost_usd || 0);
  const openTurnoverUsd = Number(openTurnoverRaw.toFixed(2));
  const totalTurnoverUsd = Number((closedTurnoverUsd + openTurnoverUsd).toFixed(2));
  const bankrollMultiplier =
    initialDepositUsd > 0 ? Number((totalTurnoverUsd / initialDepositUsd).toFixed(2)) : 0;

  const closedCount = resolved.rows.length;
  const openCount = openPositions.length;
  const totalDealsCount = closedCount + openCount;

  const realizedPnlUsd =
    resolved.totals.resolvedCount > 0
      ? resolved.totals.totalRealizedPnlUsd
      : Number(bot.metrics?.realized_pnl_usd || 0);

  const turnoverYieldPct =
    closedTurnoverUsd > 0.004
      ? Number(((realizedPnlUsd / closedTurnoverUsd) * 100).toFixed(1))
      : null;

  let winsCount = 0;
  let lossesCount = 0;
  let manualCount = 0;
  let winsSum = 0;
  let lossesSum = 0;

  for (const r of resolved.rows) {
    if (r.kind === 'manual') manualCount += 1;
    if (r.realizedPnlUsd === null) continue;
    if (r.realizedPnlUsd > 0.004) {
      winsCount += 1;
      winsSum += r.realizedPnlUsd;
    } else if (r.realizedPnlUsd < -0.004) {
      lossesCount += 1;
      lossesSum += r.realizedPnlUsd;
    }
  }

  const decidedCount = winsCount + lossesCount;
  const winRatePct =
    decidedCount > 0 ? Number(((winsCount / decidedCount) * 100).toFixed(1)) : null;

  const avgStakeUsd =
    totalDealsCount > 0 ? Number((totalTurnoverUsd / totalDealsCount).toFixed(2)) : null;
  const avgWinUsd = winsCount > 0 ? Number((winsSum / winsCount).toFixed(2)) : null;
  const avgLossUsd = lossesCount > 0 ? Number((lossesSum / lossesCount).toFixed(2)) : null;

  // Max drawdown across closed trades in chronological order
  const chronological = [...resolved.rows]
    .filter((r) => r.realizedPnlUsd !== null)
    .sort((a, b) => (parseTsMs(a.position.closed_at) ?? 0) - (parseTsMs(b.position.closed_at) ?? 0));

  let equity = initialDepositUsd;
  let peak = initialDepositUsd;
  let maxDrawdownUsd = 0;
  let maxDrawdownPct = 0;

  for (const r of chronological) {
    equity += r.realizedPnlUsd || 0;
    if (equity > peak) {
      peak = equity;
    }
    const dd = Math.max(0, peak - equity);
    if (dd > maxDrawdownUsd) {
      maxDrawdownUsd = dd;
      maxDrawdownPct = peak > 0 ? (dd / peak) * 100 : 0;
    }
  }

  return {
    closedCount,
    openCount,
    totalDealsCount,
    closedTurnoverUsd,
    openTurnoverUsd,
    totalTurnoverUsd,
    initialDepositUsd,
    bankrollMultiplier,
    realizedPnlUsd: Number(realizedPnlUsd.toFixed(2)),
    turnoverYieldPct,
    winsCount,
    lossesCount,
    manualCount,
    winRatePct,
    avgStakeUsd,
    avgWinUsd,
    avgLossUsd,
    maxDrawdownUsd: Number(maxDrawdownUsd.toFixed(2)),
    maxDrawdownPct: Number(maxDrawdownPct.toFixed(1)),
  };
}
