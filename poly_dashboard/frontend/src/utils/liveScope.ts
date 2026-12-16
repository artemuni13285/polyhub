import type { BotData, ContourEnv, DashboardSnapshot, MtmHistoryPoint } from '../types';

export function isMicroLiveBot(bot: Pick<BotData, 'execution_mode'> | null | undefined): boolean {
  const mode = String(bot?.execution_mode || '').trim().toUpperCase();
  return mode === 'MICRO_LIVE' || mode === 'LIVE';
}

export interface LiveScopeInfo {
  isLive: boolean;
  hasMixedLive: boolean;
  realBots: BotData[];
  dryBots: BotData[];
  scopedBots: BotData[];
  scopedBotIds: Set<string>;
  dryBotIds: Set<string>;
}

/**
 * Resolves portfolio scope in Live mode:
 * - When at least one bot runs MICRO_LIVE and at least one runs DRY-RUN (hybrid Live),
 *   capital/KPIs/charts strictly aggregate MICRO_LIVE bots only.
 * - When ALL Live bots are DRY-RUN (or ALL are MICRO_LIVE, or in Paper mode),
 *   all bots in the contour are included automatically without any code changes.
 */
export function getLiveScope(activeEnv: ContourEnv | undefined, bots: BotData[]): LiveScopeInfo {
  const isLive = activeEnv === 'live';
  const realBots = bots.filter(isMicroLiveBot);
  const dryBots = bots.filter((b) => !isMicroLiveBot(b));
  const hasMixedLive = isLive && realBots.length > 0 && dryBots.length > 0;
  const scopedBots = hasMixedLive ? realBots : bots;
  return {
    isLive,
    hasMixedLive,
    realBots,
    dryBots,
    scopedBots,
    scopedBotIds: new Set(scopedBots.map((b) => b.id)),
    dryBotIds: new Set(dryBots.map((b) => b.id)),
  };
}

function aggregateBotsMtmHistory(bots: BotData[]): MtmHistoryPoint[] {
  const byTs = new Map<string, { realized: number; unrealized: number }>();
  for (const bot of bots) {
    for (const pt of bot.analytics?.mtm_history || []) {
      if (!pt?.ts_utc) continue;
      const cur = byTs.get(pt.ts_utc) ?? { realized: 0, unrealized: 0 };
      cur.realized += Number(pt.realized_pnl || 0);
      cur.unrealized += Number(pt.unrealized_mtm || 0);
      byTs.set(pt.ts_utc, cur);
    }
  }
  return Array.from(byTs.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([ts_utc, agg]) => {
      const realized_pnl = Number(agg.realized.toFixed(2));
      const unrealized_mtm = Number(agg.unrealized.toFixed(2));
      return {
        ts_utc,
        realized_pnl,
        unrealized_mtm,
        total_mtm_pnl: Number((realized_pnl + unrealized_mtm).toFixed(2)),
      };
    });
}

/**
 * Produces a chart-safe shallow snapshot scoped strictly to MICRO_LIVE bots in hybrid Live mode.
 */
export function buildScopedChartSnapshot(
  snapshot: DashboardSnapshot,
  activeEnv: ContourEnv | undefined
): DashboardSnapshot {
  const scope = getLiveScope(activeEnv, snapshot.bots || []);
  if (!scope.hasMixedLive) return snapshot;

  const alreadyScoped = snapshot.summary?.scope === 'micro_live_only';
  const scopedMtmHistory = alreadyScoped
    ? snapshot.analytics?.mtm_history
    : aggregateBotsMtmHistory(scope.scopedBots);

  const scopedSummary = alreadyScoped
    ? snapshot.summary
    : {
        ...snapshot.summary,
        initial_balance_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.initial_balance_usd ?? 0), 0).toFixed(2)
        ),
        cash_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.cash_usd ?? 0), 0).toFixed(2)
        ),
        open_cost_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.open_cost_usd ?? 0), 0).toFixed(2)
        ),
        realized_pnl_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.realized_pnl_usd ?? 0), 0).toFixed(2)
        ),
        unrealized_pnl_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.unrealized_pnl_usd ?? 0), 0).toFixed(2)
        ),
        mtm_equity_usd: Number(
          scope.scopedBots.reduce((s, b) => s + (b.metrics?.mtm_equity_usd ?? 0), 0).toFixed(2)
        ),
        scope: 'micro_live_only' as const,
      };

  return {
    ...snapshot,
    summary: scopedSummary,
    analytics: {
      ...(snapshot.analytics || { pnl_series: [], daily_activity: [] }),
      mtm_history: scopedMtmHistory,
    },
    bots: scope.scopedBots,
    open_positions: (snapshot.open_positions || []).filter((p) => scope.scopedBotIds.has(p.bot_id)),
    events: (snapshot.events || []).filter((ev) => scope.scopedBotIds.has(ev.bot_id)),
  };
}
