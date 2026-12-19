import React, { useMemo, useState } from 'react';
import {
  Activity,
  ArrowUpRight,
  Clock,
  Globe,
  Pause,
  Play,
  ShieldCheck,
  TrendingUp,
  Trophy,
  Wallet,
} from 'lucide-react';
import { useI18n } from '../i18n';
import type { BotData, ContourEnv, DashboardSnapshot, WalletStatusData } from '../types';
import {
  buildBotSparklineSeries,
  buildPeriodActivitySeries,
  buildPortfolioProfitWindow,
  type ChartPeriod,
} from '../utils/charts';
import {
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  pnlBadgeClass,
  pnlColorClass,
} from '../utils/format';
import {
  collectRecentClosedPositions,
  computeSettlementFeedSummary,
  fmtBotNextSettlement,
  getLivePhase,
  RECENT_CLOSED_FEED_LIMIT,
} from '../utils/settlement';
import {
  buildScopedChartSnapshot,
  getLiveScope,
  isMicroLiveBot,
} from '../utils/liveScope';
import { BotIcon } from './BotIcon';
import { GlassTooltip } from './GlassTooltip';
import { OpenPositionsTable } from './OpenPositionsTable';
import {
  DynamicsChartCard,
  StrategySparkline,
} from './PortfolioCharts';
import { UpcomingSettlementsFeed } from './UpcomingSettlementsFeed';

interface OverviewScreenProps {
  snapshot: DashboardSnapshot;
  theme: 'dark' | 'light';
  activeEnv?: ContourEnv;
  walletStatus?: WalletStatusData | null;
  countdownNowMs: number;
  onSelectBot: (botId: string) => void;
  onRequestToggleBot: (bot: BotData) => void;
  onOpenWallet?: () => void;
}

export const OverviewScreen: React.FC<OverviewScreenProps> = ({
  snapshot,
  theme,
  activeEnv = 'paper',
  walletStatus,
  countdownNowMs,
  onSelectBot,
  onRequestToggleBot,
  onOpenWallet,
}) => {
  const { t, locale, timezone, formatDeals, botName, botTag } = useI18n();
  const [chartPeriod, setChartPeriod] = useState<ChartPeriod>('24h');
  const [includeDryRunDeals, setIncludeDryRunDeals] = useState<boolean>(false);
  const { summary, bots, open_positions } = snapshot;

  const liveScope = useMemo(() => getLiveScope(activeEnv, bots), [activeEnv, bots]);
  const { isLive: isLiveContour, hasMixedLive, scopedBots, scopedBotIds } = liveScope;

  const realOpenPositions = useMemo(
    () =>
      hasMixedLive
        ? open_positions.filter((p) => scopedBotIds.has(p.bot_id))
        : open_positions,
    [hasMixedLive, open_positions, scopedBotIds]
  );
  const dryOpenPositionsCount = hasMixedLive
    ? Math.max(0, open_positions.length - realOpenPositions.length)
    : 0;
  const visibleOpenPositions =
    hasMixedLive && !includeDryRunDeals ? realOpenPositions : open_positions;

  const recentClosedRows = useMemo(
    () =>
      collectRecentClosedPositions(
        snapshot,
        hasMixedLive && !includeDryRunDeals ? scopedBotIds : null,
        RECENT_CLOSED_FEED_LIMIT
      ),
    [snapshot, hasMixedLive, includeDryRunDeals, scopedBotIds]
  );

  const strategyGridClass =
    bots.length <= 1
      ? 'grid grid-cols-1 max-w-[520px] gap-5'
      : bots.length === 2
        ? 'grid grid-cols-1 md:grid-cols-2 gap-5'
        : bots.length === 3
          ? 'grid grid-cols-1 md:grid-cols-3 gap-5'
          : bots.length === 4
            ? 'grid grid-cols-1 md:grid-cols-2 min-[1720px]:grid-cols-4 gap-5'
            : 'grid grid-cols-1 md:grid-cols-2 min-[1720px]:grid-cols-3 gap-5';

  // Strictly separated financial metrics (Fact vs Floating vs Max Potential) — scoped to MICRO_LIVE when hybrid
  const scopedInitialBalanceUsd = useMemo(() => {
    if (hasMixedLive) {
      return Number(
        scopedBots.reduce((sum, b) => sum + (b.metrics?.initial_balance_usd ?? 0), 0).toFixed(2)
      );
    }
    return summary.initial_balance_usd;
  }, [hasMixedLive, scopedBots, summary.initial_balance_usd]);

  const scopedCashUsd = useMemo(() => {
    if (hasMixedLive) {
      return Number(scopedBots.reduce((sum, b) => sum + (b.metrics?.cash_usd ?? 0), 0).toFixed(2));
    }
    return summary.cash_usd;
  }, [hasMixedLive, scopedBots, summary.cash_usd]);

  const scopedOpenCostUsd = useMemo(() => {
    if (hasMixedLive) {
      return Number(
        scopedBots.reduce((sum, b) => sum + (b.metrics?.open_cost_usd ?? 0), 0).toFixed(2)
      );
    }
    return summary.open_cost_usd;
  }, [hasMixedLive, scopedBots, summary.open_cost_usd]);

  const scopedRealizedPnlUsd = useMemo(() => {
    if (hasMixedLive) {
      return Number(
        scopedBots.reduce((sum, b) => sum + (b.metrics?.realized_pnl_usd ?? 0), 0).toFixed(2)
      );
    }
    return summary.realized_pnl_usd;
  }, [hasMixedLive, scopedBots, summary.realized_pnl_usd]);

  const scopedRealizedEquityUsd = Number((scopedCashUsd + scopedOpenCostUsd).toFixed(2));

  const scopedAllocation = useMemo(() => {
    if (!hasMixedLive) return summary.allocation;
    return scopedBots.map((b) => {
      const deployed = Number((b.metrics?.open_cost_usd ?? 0).toFixed(2));
      return {
        id: b.id,
        label: b.name,
        color: b.accent_color,
        amount_usd: deployed,
        cash_usd: Number((b.metrics?.cash_usd ?? 0).toFixed(2)),
        equity_usd: Number((b.metrics?.realized_equity_usd ?? 0).toFixed(2)),
        pct_of_portfolio:
          scopedRealizedEquityUsd > 0
            ? Number(((deployed / scopedRealizedEquityUsd) * 100).toFixed(1))
            : 0,
      };
    });
  }, [hasMixedLive, scopedBots, scopedRealizedEquityUsd, summary.allocation]);

  const winPot = useMemo(() => {
    if (!hasMixedLive) return summary.win_potential;
    const payout = Number(
      scopedBots
        .reduce((sum, b) => sum + (b.metrics?.win_potential?.payout_usd ?? 0), 0)
        .toFixed(2)
    );
    const net = Number((payout - scopedOpenCostUsd).toFixed(2));
    const roi = scopedOpenCostUsd > 0 ? Number(((net / scopedOpenCostUsd) * 100).toFixed(1)) : 0;
    return { payout_usd: payout, net_profit_usd: net, roi_pct: roi };
  }, [hasMixedLive, scopedBots, scopedOpenCostUsd, summary.win_potential]);

  const scopedOpenPositionsCount = hasMixedLive
    ? realOpenPositions.length
    : summary.open_positions_count;

  const closedDealsCount = useMemo(
    () => scopedBots.reduce((sum, b) => sum + (b.closed_positions?.length || 0), 0),
    [scopedBots]
  );
  const realizedCapitalUsd = Number((scopedInitialBalanceUsd + scopedRealizedPnlUsd).toFixed(2));
  const realizedPctOfDeposit =
    scopedInitialBalanceUsd > 0
      ? (scopedRealizedPnlUsd / scopedInitialBalanceUsd) * 100
      : 0;
  // Exact-cent reconciliation: Current Capital (MTM) matches the sum of scoped strategy cards
  const strategiesMtmSumUsd = useMemo(
    () =>
      scopedBots.length > 0
        ? Number(scopedBots.reduce((sum, b) => sum + (b.metrics?.mtm_equity_usd ?? 0), 0).toFixed(2))
        : null,
    [scopedBots]
  );
  const rawFloatingPnlUsd = useMemo(
    () =>
      realOpenPositions.length > 0
        ? computeSettlementFeedSummary(realOpenPositions, 'open', countdownNowMs).mtmPnlUsd
        : Number(
            (
              hasMixedLive
                ? scopedBots.reduce((sum, b) => sum + (b.metrics?.unrealized_pnl_usd ?? 0), 0)
                : summary.unrealized_pnl_usd ?? 0
            ).toFixed(2)
          ),
    [realOpenPositions, countdownNowMs, hasMixedLive, scopedBots, summary.unrealized_pnl_usd]
  );
  const currentMtmEquityUsd =
    strategiesMtmSumUsd !== null
      ? strategiesMtmSumUsd
      : Number((realizedCapitalUsd + rawFloatingPnlUsd).toFixed(2));
  const floatingPnlUsd = Number((currentMtmEquityUsd - realizedCapitalUsd).toFixed(2));
  const openMtmValueUsd = Number(Math.max(0, currentMtmEquityUsd - scopedCashUsd).toFixed(2));
  const floatingPctOfOpen =
    scopedOpenCostUsd > 0
      ? (floatingPnlUsd / scopedOpenCostUsd) * 100
      : 0;
  const totalProfitUsd = Number((currentMtmEquityUsd - scopedInitialBalanceUsd).toFixed(2));
  const totalProfitPct =
    scopedInitialBalanceUsd > 0
      ? (totalProfitUsd / scopedInitialBalanceUsd) * 100
      : 0;

  const scopedChartSnapshot = useMemo(
    () => buildScopedChartSnapshot(snapshot, activeEnv),
    [snapshot, activeEnv]
  );

  const profitWindow = useMemo(
    () =>
      buildPortfolioProfitWindow(
        scopedChartSnapshot,
        { start: t.overview.chartStart, now: t.overview.chartNow },
        locale,
        timezone,
        chartPeriod
      ),
    [scopedChartSnapshot, t.overview.chartStart, t.overview.chartNow, locale, timezone, chartPeriod]
  );

  const periodActivity = useMemo(
    () => buildPeriodActivitySeries(scopedChartSnapshot, locale, timezone, chartPeriod),
    [scopedChartSnapshot, locale, timezone, chartPeriod]
  );

  const freeCashPct =
    scopedRealizedEquityUsd > 0
      ? Math.max(0, (scopedCashUsd / scopedRealizedEquityUsd) * 100)
      : 100;

  const liveModeTag =
    snapshot.live_execution_mode === 'MICRO_LIVE' ? 'LIVE · MICRO-LIVE' : 'LIVE · DRY-RUN';
  const geo = snapshot.system?.geoblock;
  const onchain = walletStatus?.onchain;
  const onchainPusd = onchain?.pusd_balance ?? onchain?.usdc_e_balance ?? 0;
  const onchainHasUnwrappedUsdcE =
    onchain?.pusd_balance !== undefined && (onchain?.usdc_e_balance ?? 0) > 0.004;

  return (
    <div className="space-y-6">
      {isLiveContour && (
        <section
          data-testid="live-contour-banner"
          className={`glass-card px-4 sm:px-5 py-3.5 border flex flex-col md:flex-row md:items-center md:justify-between gap-3 ${
            snapshot.live_execution_mode === 'MICRO_LIVE'
              ? 'border-emerald-400/35 bg-emerald-500/[0.06]'
              : 'border-amber-400/35 bg-amber-500/[0.06]'
          }`}
        >
          <div className="flex flex-wrap items-center gap-2.5 text-xs">
            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full font-bold tracking-wide ${
                snapshot.live_execution_mode === 'MICRO_LIVE'
                  ? 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-200 border border-emerald-400/40'
                  : 'bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-400/40'
              }`}
            >
              <ShieldCheck size={13} />
              <span>{liveModeTag}</span>
            </span>
            {bots.map((b) => {
              const mode = b.execution_mode || 'LIVE_DRY_RUN';
              const isBotReal = mode === 'MICRO_LIVE' || mode === 'LIVE';
              return (
                <span
                  key={`live-mode-${b.id}`}
                  className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-full font-semibold border ${
                    isBotReal
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/35'
                      : 'bg-amber-500/15 text-amber-800 dark:text-amber-200 border-amber-400/35'
                  }`}
                >
                  <span>{botName(b.module_type, b.name)}:</span>
                  <span>{isBotReal ? mode : 'DRY-RUN'}</span>
                </span>
              );
            })}
            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-white/60 dark:bg-white/[0.06] border border-slate-200/80 dark:border-white/10 text-slate-700 dark:text-slate-200 font-medium">
              <Globe size={12} className={geo?.blocked === false ? 'text-emerald-500' : 'text-amber-500'} />
              <span>
                Прокси: {geo?.country || 'LV'} · {geo?.blocked === false ? 'ALLOWED' : 'проверка'}
              </span>
            </span>
            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-white/60 dark:bg-white/[0.06] border border-slate-200/80 dark:border-white/10 text-slate-700 dark:text-slate-200 font-medium tabular-nums">
              <Wallet size={12} className="text-sky-500" />
              {walletStatus?.wallet_address ? (
                <span>
                  On-chain: <b>{fmtUsd(onchainPusd)}</b> pUSD
                  {onchainHasUnwrappedUsdcE ? ` (+${fmtUsd(onchain?.usdc_e_balance ?? 0)} USDC.e)` : ''} ·{' '}
                  {(onchain?.pol_balance ?? 0).toFixed(2)} POL
                </span>
              ) : (
                <span>Кошелёк Polygon не подключён (режим Dry-Run)</span>
              )}
            </span>
          </div>

          {onOpenWallet && (
            <button
              type="button"
              onClick={onOpenWallet}
              className="glass-control self-start md:self-auto px-3 py-1.5 rounded-xl text-xs font-semibold text-slate-800 dark:text-white inline-flex items-center gap-1.5 shrink-0 focus:outline-none"
            >
              <Wallet size={13} className="text-amber-500" />
              <span>Кошелёк и запуск Live</span>
            </button>
          )}
        </section>
      )}
      {/* UPPER 2-COLUMN WORKSPACE */}
      <div className="xl:flex xl:items-stretch xl:gap-6">
        <div className="flex-1 min-w-0 space-y-6">
          {/* 1. STRICTLY SEPARATED 4-CARD KPI STRIP (Actual Capital | Realized Profit | Floating Result | Max Potential) */}
          <section className="grid grid-cols-1 sm:grid-cols-2 2xl:grid-cols-4 gap-5">
            {/* KPI 1: Current Capital (Mark-to-Market Equity — exact match to sum of 4 strategy cards) */}
            <div className="glass-card glass-card-hover p-6 flex flex-col justify-between">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300/85 flex-wrap min-w-0">
                  <span>{t.overview.actualCapital}</span>
                  {hasMixedLive && (
                    <span
                      data-testid="kpi-micro-live-scope-badge"
                      className="px-1.5 py-0.5 rounded-md text-[9.5px] font-bold tracking-wide bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 shrink-0"
                    >
                      {t.overview.onlyMicroLiveBadge}
                    </span>
                  )}
                  <GlassTooltip
                    text={`${t.overview.actualCapitalTip} ${t.overview.deposit}: ${fmtUsd(
                      scopedInitialBalanceUsd,
                      0
                    )}.${hasMixedLive ? ` ${t.overview.exclDryRunBadge}.` : ''}`}
                  />
                </div>
                <div className="h-9 w-9 rounded-xl bg-blue-500/15 border border-blue-500/25 text-blue-600 dark:text-blue-400 flex items-center justify-center shrink-0">
                  <Wallet size={17} />
                </div>
              </div>

              <div className="mt-4 tabular-nums">
                <div className="flex items-baseline gap-2.5 flex-wrap">
                  <span
                    data-testid="kpi-current-capital"
                    className="text-[28px] font-bold tracking-tight text-slate-900 dark:text-white leading-none"
                  >
                    {fmtUsd(currentMtmEquityUsd)}
                  </span>
                  <span
                    className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${pnlBadgeClass(
                      totalProfitUsd
                    )}`}
                  >
                    {fmtSignedPct(totalProfitPct)}
                  </span>
                </div>
                <div className="mt-2 text-xs text-slate-500 dark:text-slate-300/80 leading-relaxed">
                  {t.overview.freeLabel}{' '}
                  <strong className="text-slate-800 dark:text-slate-100 font-semibold">
                    {fmtUsd(scopedCashUsd, 0)}
                  </strong>{' '}
                  · {t.overview.inDeals}{' '}
                  <strong className="text-slate-800 dark:text-slate-100 font-semibold">
                    {fmtUsd(openMtmValueUsd, 0)}
                  </strong>{' '}
                  <span className="text-slate-400 dark:text-slate-400">
                    ({t.overview.entryShort} {fmtUsd(scopedOpenCostUsd, 0)})
                  </span>
                </div>
              </div>

              <div className="mt-3.5 space-y-2">
                <div className="h-1.5 w-full rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden flex gap-0.5 p-[1px]">
                  {scopedAllocation.map((seg) =>
                    seg.pct_of_portfolio > 0 ? (
                      <div
                        key={seg.id}
                        title={`${botName(seg.id, seg.label)}: ${fmtUsd(seg.amount_usd, 0)}`}
                        className="h-full rounded-full transition-all duration-500"
                        style={{
                          width: `${Math.max(3, seg.pct_of_portfolio)}%`,
                          backgroundColor: seg.color,
                        }}
                      />
                    ) : null
                  )}
                  {freeCashPct > 0 && (
                    <div
                      title={`${t.overview.freeLabel}: ${fmtUsd(scopedCashUsd, 0)}`}
                      className="h-full rounded-full bg-slate-400/35 dark:bg-white/20"
                      style={{ width: `${freeCashPct}%` }}
                    />
                  )}
                </div>

                <div className="flex items-center justify-between gap-2 text-[11px] text-slate-500 dark:text-slate-300/80 tabular-nums">
                  <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                    {scopedAllocation.map((seg) => (
                      <span key={seg.id} className="inline-flex items-center gap-1 shrink-0">
                        <span
                          className="h-1.5 w-1.5 rounded-full"
                          style={{ backgroundColor: seg.color }}
                        />
                        <span>{botName(seg.id, seg.label).split(' ')[0]}</span>
                      </span>
                    ))}
                  </div>
                  {hasMixedLive && (
                    <span className="text-[10px] text-slate-400 dark:text-slate-400 shrink-0">
                      {t.overview.exclDryRunBadge}
                    </span>
                  )}
                </div>
              </div>
            </div>

            {/* KPI 2: Closed Profit (Strictly settled cash PnL + ALL TIME badge) */}
            <div className="glass-card glass-card-hover p-6 flex flex-col justify-between">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300/85 min-w-0">
                  <span className="truncate">{t.overview.realizedProfit}</span>
                  <span className="px-1.5 py-0.5 rounded-md text-[9.5px] font-bold tracking-wider uppercase bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 shrink-0">
                    {t.overview.allTimeBadge}
                  </span>
                  <GlassTooltip text={t.overview.realizedProfitTip} />
                </div>
                <div className="h-9 w-9 rounded-xl bg-emerald-500/15 border border-emerald-500/25 text-emerald-600 dark:text-emerald-400 flex items-center justify-center shrink-0">
                  <TrendingUp size={17} />
                </div>
              </div>

              <div className="mt-4 flex items-baseline gap-2.5 flex-wrap tabular-nums">
                <span
                  className={`text-[28px] font-bold tracking-tight leading-none ${pnlColorClass(
                    scopedRealizedPnlUsd
                  )}`}
                >
                  {fmtSignedUsd(scopedRealizedPnlUsd)}
                </span>
                <span
                  className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${pnlBadgeClass(
                    scopedRealizedPnlUsd
                  )}`}
                >
                  {fmtSignedPct(realizedPctOfDeposit)}
                </span>
              </div>

              <div className="mt-4 space-y-1 tabular-nums">
                <div className="text-xs text-slate-500 dark:text-slate-300/80">
                  {t.overview.inCashClosedPrefix} {formatDeals(closedDealsCount)}
                </div>
                <div className="text-[11px] text-slate-400 dark:text-slate-400">
                  {t.overview.balanceExclOpenLabel}:{' '}
                  <span className="font-semibold text-slate-600 dark:text-slate-300">
                    {fmtUsd(realizedCapitalUsd)}
                  </span>
                </div>
              </div>
            </div>

            {/* KPI 3: In Open Deals (Strictly unrealized MTM on open deals + IN PLAY badge) */}
            <div className="glass-card glass-card-hover p-6 flex flex-col justify-between">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300/85 min-w-0">
                  <span className="truncate">{t.overview.floatingResult}</span>
                  <span className="px-1.5 py-0.5 rounded-md text-[9.5px] font-bold tracking-wider uppercase bg-sky-500/15 text-sky-700 dark:text-sky-300 border border-sky-500/25 shrink-0">
                    {t.overview.inPlayBadge}
                  </span>
                  <GlassTooltip text={t.overview.floatingResultTip} />
                </div>
                <div className="h-9 w-9 rounded-xl bg-sky-500/15 border border-sky-500/25 text-sky-600 dark:text-sky-400 flex items-center justify-center shrink-0">
                  <Activity size={17} />
                </div>
              </div>

              <div className="mt-4 flex items-baseline gap-2.5 flex-wrap tabular-nums">
                <span
                  data-testid="kpi-floating-mtm"
                  className={`text-[28px] font-bold tracking-tight leading-none ${
                    floatingPnlUsd > 0.004
                      ? 'text-sky-600 dark:text-sky-300'
                      : floatingPnlUsd < -0.004
                        ? 'text-rose-600 dark:text-rose-400'
                        : 'text-slate-700 dark:text-slate-200'
                  }`}
                >
                  {fmtSignedUsd(floatingPnlUsd)}
                </span>
                <span
                  className={`px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                    floatingPnlUsd > 0.004
                      ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/25'
                      : floatingPnlUsd < -0.004
                        ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/25'
                        : 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border-slate-500/20'
                  }`}
                >
                  {fmtSignedPct(floatingPctOfOpen)}
                </span>
              </div>

              <div className="mt-4 text-xs text-slate-500 dark:text-slate-300/75 tabular-nums">
                {t.overview.totalAllTimeLabel}:{' '}
                <strong className={`font-semibold ${pnlColorClass(totalProfitUsd)}`}>
                  {fmtSignedUsd(totalProfitUsd)}
                </strong>{' '}
                ({fmtSignedPct(totalProfitPct)})
              </div>
            </div>

            {/* KPI 4: Max Potential (Muted Violet ceiling if 100% of open deals win) */}
            <div className="glass-card glass-card-hover p-6 flex flex-col justify-between">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300/85 min-w-0">
                  <span className="truncate">{t.overview.maxPotential}</span>
                  <GlassTooltip
                    text={`${t.overview.maxPotentialTip} (${fmtSignedUsd(
                      winPot.net_profit_usd
                    )} / ${fmtUsd(winPot.payout_usd)}).`}
                  />
                </div>
                <div className="h-9 w-9 rounded-xl bg-violet-500/15 border border-violet-500/25 text-violet-600 dark:text-violet-400 flex items-center justify-center shrink-0">
                  <Trophy size={17} />
                </div>
              </div>

              <div className="mt-4 flex items-baseline gap-2 flex-wrap tabular-nums">
                <span className="text-[26px] font-bold tracking-tight text-violet-700 dark:text-violet-300 leading-none">
                  <span className="text-sm font-semibold opacity-80 mr-1">
                    {t.overview.upToPrefix}
                  </span>
                  {fmtSignedUsd(winPot.net_profit_usd, 0)}
                </span>
                <span className="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-violet-500/15 text-violet-700 dark:text-violet-300 border border-violet-500/25">
                  {formatDeals(scopedOpenPositionsCount)}
                </span>
              </div>

              <div className="mt-4 text-xs text-slate-500 dark:text-slate-300/75 tabular-nums truncate">
                {t.overview.revenueUpTo} {fmtUsd(winPot.payout_usd, 0)} · {t.overview.ceilingOn100Win}
              </div>
            </div>
          </section>

          {/* INLINE TRADE FEED ON NARROW SCREENS (< xl) */}
          <div className="xl:hidden">
            <UpcomingSettlementsFeed
              positions={visibleOpenPositions}
              closedPositions={recentClosedRows}
              nowMs={countdownNowMs}
              onSelectBot={onSelectBot}
              variant="inline"
              dryRunToggle={
                hasMixedLive && dryOpenPositionsCount > 0
                  ? {
                      included: includeDryRunDeals,
                      dryCount: dryOpenPositionsCount,
                      onToggle: () => setIncludeDryRunDeals((v) => !v),
                    }
                  : undefined
              }
            />
          </div>

          {/* 2. ADAPTIVE STRATEGY GRID (1 / 2 / 3 / 4 cards cleanly without empty slots) */}
          <section className="space-y-3.5">
            <div className="flex items-center justify-between">
              <h2 className="text-base font-bold text-slate-900 dark:text-white">
                {t.overview.strategiesTitle}
              </h2>
              <span
                data-testid="strategies-active-counter"
                className="text-xs text-slate-500 dark:text-slate-300/80 tabular-nums"
              >
                {t.overview.activeOf} {summary.active_bots} / {summary.total_bots}
              </span>
            </div>

            <div className={strategyGridClass}>
              {bots.map((bot) => {
                const m = bot.metrics;
                const isActive = bot.state?.is_active;
                const totalDelta = m.mtm_equity_usd - m.initial_balance_usd;
                const totalDeltaPct =
                  m.initial_balance_usd > 0 ? (totalDelta / m.initial_balance_usd) * 100 : 0;
                const nextLine = fmtBotNextSettlement(
                  bot.next_settlement,
                  countdownNowMs,
                  t,
                  locale,
                  timezone
                );
                const nextPhase = bot.next_settlement
                  ? getLivePhase(bot.next_settlement, countdownNowMs)
                  : null;

                const isExcludedDryRun = hasMixedLive && !isMicroLiveBot(bot);

                return (
                  <div
                    key={bot.id}
                    data-testid={`strategy-card-${bot.id}`}
                    onClick={() => onSelectBot(bot.id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') onSelectBot(bot.id);
                    }}
                    className={`glass-card glass-card-hover p-5 cursor-pointer flex flex-col justify-between group text-left min-w-0 focus:outline-none ${
                      isExcludedDryRun
                        ? 'opacity-80 hover:opacity-100 border-amber-400/30 dark:border-amber-400/20'
                        : ''
                    }`}
                  >
                    <div>
                      {/* Row 1: Glowing Icon + Status Toggle Pill */}
                      <div className="flex items-center justify-between gap-2">
                        <BotIcon icon={bot.icon} color={bot.accent_color} size="md" />

                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onRequestToggleBot(bot);
                          }}
                          title={isActive ? t.status.pauseTooltip : t.status.resumeTooltip}
                          className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-semibold border transition-all shrink-0 focus:outline-none ${
                            isActive
                              ? 'bg-emerald-500/15 border-emerald-400/30 text-emerald-700 dark:text-emerald-300 hover:bg-amber-500/15 hover:border-amber-400/30 hover:text-amber-600 dark:hover:text-amber-300'
                              : 'bg-amber-500/15 border-amber-400/30 text-amber-700 dark:text-amber-300 hover:bg-emerald-500/15 hover:border-emerald-400/30 hover:text-emerald-600 dark:hover:text-emerald-300'
                          }`}
                        >
                          {isActive ? <Pause size={10} /> : <Play size={10} />}
                          <span>{isActive ? t.status.active : t.status.paused}</span>
                        </button>
                      </div>

                      {/* Row 2: Full-width Localized Title & Tag */}
                      <div className="mt-3.5 min-w-0">
                        <div className="flex items-center gap-1">
                          <h3 className="text-[15px] font-bold text-slate-900 dark:text-white leading-tight truncate">
                            {botName(bot.module_type, bot.name)}
                          </h3>
                          <ArrowUpRight
                            size={14}
                            className="text-slate-400 group-hover:text-sky-400 transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5 shrink-0"
                          />
                        </div>
                        <div className="flex items-center gap-1.5 mt-0.5 min-w-0">
                          <span className="text-xs text-slate-500 dark:text-slate-300/75 truncate">
                            {botTag(bot.module_type, bot.strategy_type)}
                          </span>
                          {isLiveContour && bot.execution_mode && (
                            <span
                              className={`px-1.5 py-0.5 rounded-md text-[9.5px] font-bold tracking-wide uppercase border shrink-0 ${
                                bot.execution_mode === 'MICRO_LIVE' || bot.execution_mode === 'LIVE'
                                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/35'
                                  : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-400/35'
                              }`}
                            >
                              {bot.execution_mode === 'LIVE_DRY_RUN' ? 'DRY-RUN' : bot.execution_mode}
                            </span>
                          )}
                        </div>
                        {isExcludedDryRun && (
                          <div
                            data-testid={`strategy-not-in-capital-${bot.id}`}
                            className="mt-1 text-[10.5px] font-medium text-amber-700/90 dark:text-amber-300/85"
                          >
                            {t.overview.notInCapitalCaption}
                          </div>
                        )}
                      </div>

                      {/* Row 3: Balance + Return % + Fact vs In-Play 1-line breakdown */}
                      <div className="mt-4 space-y-1.5 tabular-nums">
                        <div className="flex items-baseline justify-between gap-2 flex-wrap">
                          <span className="text-[22px] font-bold tracking-tight text-slate-900 dark:text-white leading-none">
                            {fmtUsd(m.mtm_equity_usd)}
                          </span>
                          <span
                            className={`px-2 py-0.5 rounded-full text-[11px] font-semibold shrink-0 ${pnlBadgeClass(
                              totalDelta
                            )}`}
                          >
                            {fmtSignedPct(totalDeltaPct)}
                          </span>
                        </div>
                        <div className="text-[10.5px] tracking-[-0.01em] text-slate-500 dark:text-slate-400 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 leading-snug">
                          <span className="whitespace-nowrap">
                            {t.overview.factShort}:{' '}
                            <strong className={`font-semibold ${pnlColorClass(m.realized_pnl_usd)}`}>
                              {fmtSignedUsd(m.realized_pnl_usd)}
                            </strong>
                          </span>
                          <span className="opacity-50">·</span>
                          <span className="whitespace-nowrap">
                            {t.overview.inPlayShort}:{' '}
                            <strong
                              className={`font-semibold ${
                                m.unrealized_pnl_usd > 0.004
                                  ? 'text-sky-600 dark:text-sky-300'
                                  : m.unrealized_pnl_usd < -0.004
                                    ? 'text-rose-600 dark:text-rose-400'
                                    : 'text-slate-600 dark:text-slate-300'
                              }`}
                            >
                              {fmtSignedUsd(m.unrealized_pnl_usd)}
                            </strong>
                          </span>
                        </div>
                      </div>
                    </div>

                    {/* Crisp 2-layer Strategy Sparkline built from real bot events */}
                    <StrategySparkline
                      bot={bot}
                      series={buildBotSparklineSeries(
                        bot,
                        {
                          start: t.overview.chartStart,
                          now: t.overview.chartNow,
                        },
                        snapshot.events
                      )}
                      theme={theme}
                      balanceLabel={t.overview.balanceTooltip}
                    />

                    {/* 1-Line Status Footer (single clean line — no duplicate text when idle) */}
                    <div className="mt-3 pt-2.5 border-t border-slate-200/60 dark:border-white/10 flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-300/80 tabular-nums min-w-0">
                      {m.open_positions_count > 0 ? (
                        <>
                          {nextPhase === 'awaiting_oracle' ? (
                            <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse shrink-0" />
                          ) : (
                            <Clock size={11} className="text-sky-500 dark:text-sky-400 shrink-0" />
                          )}
                          <span className="truncate">
                            <strong className="text-slate-800 dark:text-white font-semibold">
                              {formatDeals(m.open_positions_count)}
                            </strong>
                            {nextLine ? ` · ${nextLine}` : ''}
                          </span>
                        </>
                      ) : (
                        <>
                          <span className="h-1.5 w-1.5 rounded-full bg-violet-400/80 shrink-0" />
                          <span className="truncate">{t.overview.awaitingFirstSignal}</span>
                        </>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>

          {/* 3. PORTFOLIO ANALYTICS CHART (reusable full-size card with 5 periods incl. Today) */}
          <DynamicsChartCard
            title={t.overview.portfolioDynamics}
            theme={theme}
            period={chartPeriod}
            onPeriodChange={setChartPeriod}
            profitWindow={profitWindow}
            activitySeries={periodActivity}
            testId="portfolio-dynamics-chart"
          />
        </div>

        {/* RIGHT STICKY SIDEBAR FEED */}
        <div className="hidden xl:block w-[340px] 2xl:w-[366px] shrink-0">
          <div className="sticky top-[80px]">
            <UpcomingSettlementsFeed
              positions={visibleOpenPositions}
              closedPositions={recentClosedRows}
              nowMs={countdownNowMs}
              onSelectBot={onSelectBot}
              variant="sticky"
              dryRunToggle={
                hasMixedLive && dryOpenPositionsCount > 0
                  ? {
                      included: includeDryRunDeals,
                      dryCount: dryOpenPositionsCount,
                      onToggle: () => setIncludeDryRunDeals((v) => !v),
                    }
                  : undefined
              }
            />
          </div>
        </div>
      </div>

      {/* 4. FULL-WIDTH OPEN DEALS TABLE */}
      <OpenPositionsTable
        positions={visibleOpenPositions}
        bots={hasMixedLive && !includeDryRunDeals ? scopedBots : bots}
        nowMs={countdownNowMs}
        showBotFilter={true}
        onSelectBot={onSelectBot}
        dryRunToggle={
          hasMixedLive && dryOpenPositionsCount > 0
            ? {
                included: includeDryRunDeals,
                dryCount: dryOpenPositionsCount,
                onToggle: () => setIncludeDryRunDeals((v) => !v),
              }
            : undefined
        }
      />
    </div>
  );
};
