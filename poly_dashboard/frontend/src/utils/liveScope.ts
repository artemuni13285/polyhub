import type { BotData, ContourEnv, DashboardSnapshot } from '../types';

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

/**
 * Produces a chart-safe shallow snapshot scoped strictly to MICRO_LIVE bots in hybrid Live mode.
 */
export function buildScopedChartSnapshot(
  snapshot: DashboardSnapshot,
  activeEnv: ContourEnv | undefined
): DashboardSnapshot {
  const scope = getLiveScope(activeEnv, snapshot.bots || []);
  if (!scope.hasMixedLive) return snapshot;

  return {
    ...snapshot,
    bots: scope.scopedBots,
    open_positions: (snapshot.open_positions || []).filter((p) => scope.scopedBotIds.has(p.bot_id)),
    events: (snapshot.events || []).filter((ev) => scope.scopedBotIds.has(ev.bot_id)),
  };
}
