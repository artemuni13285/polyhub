import React, { useEffect, useMemo, useState } from 'react';
import {
  Activity,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  BarChart3,
  Check,
  ChevronDown,
  ChevronUp,
  Code2,
  Copy,
  ExternalLink,
  Layers,
  Pause,
  Play,
  Rss,
  Search,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Trophy,
} from 'lucide-react';
import { useI18n } from '../i18n';
import type {
  ArbPairItem,
  ArbPairsStats,
  BondVerificationItem,
  BondVerificationsStats,
  BotData,
  ContourEnv,
  CryptoAssetExposure,
  DashboardSnapshot,
  MakerDailyRewardItem,
  MakerMarketSlot,
  MakerSummaryMetrics,
  NewsSignalItem,
  PositionItem,
  RssFeedItem,
  SkipSummaryItem,
  StationBiasPayload,
  TrackerSnapshotItem,
  UnifiedEvent,
  VertexAISummary,
  WalletStat,
} from '../types';
import {
  buildBotActivitySeries,
  buildBotProfitWindow,
  type ChartPeriod,
} from '../utils/charts';
import {
  actionBadgeClass,
  fmtBytes,
  fmtInt,
  fmtPrice,
  fmtProb,
  fmtSignedPct,
  fmtSignedUsd,
  fmtTimestamp,
  fmtUsd,
  outcomeBadgeClass,
  pnlColorClass,
  shortAddress,
} from '../utils/format';
import { comparePositionsBySettlement } from '../utils/settlement';
import {
  computeStrategyFinancialMetrics,
  resolveClosedPositions,
  type ClosedOutcomeKind,
} from '../utils/closedPositions';
import {
  humanActionLabel,
  humanSkipDescription,
  humanizeEventNote,
} from '../utils/humanLabels';
import { isMicroLiveBot } from '../utils/liveScope';
import { BotIcon } from './BotIcon';
import { BotSettingsPanel } from './BotSettingsPanel';
import { GlassTooltip } from './GlassTooltip';
import { OpenPositionsTable, SettlementCell } from './OpenPositionsTable';
import { DynamicsChartCard } from './PortfolioCharts';
import { TopWhalesPreviewCard, WhaleRatingSection } from './WhaleRatingSection';

const ClosedStatusBadge: React.FC<{ kind: ClosedOutcomeKind }> = ({ kind }) => {
  const { t } = useI18n();
  if (kind === 'win') {
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30">
        {t.botDetail.closedWin}
      </span>
    );
  }
  if (kind === 'sold_profit') {
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-teal-500/15 text-teal-700 dark:text-teal-300 border border-teal-500/30">
        {t.botDetail.closedSoldProfit}
      </span>
    );
  }
  if (kind === 'loss') {
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30">
        {t.botDetail.closedLoss}
      </span>
    );
  }
  if (kind === 'sold_loss') {
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-orange-500/15 text-orange-700 dark:text-orange-300 border border-orange-500/30">
        {t.botDetail.closedSoldLoss}
      </span>
    );
  }
  if (kind === 'manual') {
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/30">
        {t.botDetail.closedManual}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-slate-500/15 text-slate-600 dark:text-slate-300 border border-slate-500/25">
      {t.botDetail.closedNeutral}
    </span>
  );
};

const StrategyFinancialsCard: React.FC<{ bot: BotData }> = ({ bot }) => {
  const { t } = useI18n();
  const fin = useMemo(() => computeStrategyFinancialMetrics(bot), [bot]);
  const f = t.financials;

  return (
    <section className="glass-card p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2.5">
          <div className="h-8 w-8 rounded-xl bg-indigo-500/15 border border-indigo-400/30 text-indigo-600 dark:text-indigo-300 flex items-center justify-center shrink-0">
            <BarChart3 size={16} />
          </div>
          <div>
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">{f.title}</h3>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">{f.subtitle}</p>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-5 gap-3 tabular-nums">
        {/* 1. Turnover & Bankroll Velocity */}
        <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
          <div className="flex items-center justify-between gap-1 text-[11px] text-slate-500 dark:text-slate-400">
            <span className="inline-flex items-center gap-1 font-medium">
              {f.turnover}
              <GlassTooltip text={f.turnoverTip} />
            </span>
            <span className="px-1.5 py-0.5 rounded-md text-[10px] font-bold bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border border-indigo-400/25">
              {fin.bankrollMultiplier.toFixed(2)}x
            </span>
          </div>
          <div className="text-lg font-bold text-slate-900 dark:text-white mt-1.5">
            {fmtUsd(fin.totalTurnoverUsd, fin.totalTurnoverUsd >= 100 ? 0 : 2)}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
            {f.cycledPrefix} · {fin.totalDealsCount} {f.dealsCountWord} ({fin.bankrollMultiplier.toFixed(2)}x{' '}
            {f.ofDeposit})
          </div>
        </div>

        {/* 2. Yield ROI on Closed Turnover */}
        <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
          <div className="flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 font-medium">
            <span>{f.yieldLabel}</span>
            <GlassTooltip text={f.yieldTip} />
          </div>
          <div
            className={`text-lg font-bold mt-1.5 ${
              fin.turnoverYieldPct !== null
                ? pnlColorClass(fin.turnoverYieldPct)
                : 'text-slate-400 dark:text-slate-500'
            }`}
          >
            {fin.turnoverYieldPct !== null ? fmtSignedPct(fin.turnoverYieldPct) : '—'}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
            {f.closedVolumePrefix}: {fmtUsd(fin.closedTurnoverUsd, fin.closedTurnoverUsd >= 100 ? 0 : 2)}
          </div>
        </div>

        {/* 3. Win Rate */}
        <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
          <div className="flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 font-medium">
            <span>{f.winRateLabel}</span>
            <GlassTooltip text={f.winRateTip} />
          </div>
          <div className="text-lg font-bold text-slate-900 dark:text-white mt-1.5">
            {fin.winRatePct !== null ? `${fin.winRatePct.toFixed(0)}%` : '—'}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
            {fin.winsCount + fin.lossesCount > 0 ? (
              <>
                <span className="text-emerald-600 dark:text-emerald-400 font-semibold">
                  {fin.winsCount} {f.winsShort}
                </span>{' '}
                /{' '}
                <span className="text-rose-600 dark:text-rose-400 font-semibold">
                  {fin.lossesCount} {f.lossesShort}
                </span>
              </>
            ) : (
              f.noClosedYet
            )}
          </div>
        </div>

        {/* 4. Avg Stake / Avg Profit / Avg Loss */}
        <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
          <div className="text-[11px] text-slate-500 dark:text-slate-400 font-medium">
            {f.avgStakeLabel}
          </div>
          <div className="text-lg font-bold text-slate-900 dark:text-white mt-1.5">
            {fin.avgStakeUsd !== null ? fmtUsd(fin.avgStakeUsd) : '—'}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 flex flex-wrap items-center gap-x-2">
            <span>
              {f.avgWinLabel}:{' '}
              <strong className={fin.avgWinUsd !== null ? 'text-emerald-600 dark:text-emerald-400' : ''}>
                {fin.avgWinUsd !== null ? fmtSignedUsd(fin.avgWinUsd) : '—'}
              </strong>
            </span>
            <span>·</span>
            <span>
              {f.avgLossLabel}:{' '}
              <strong className={fin.avgLossUsd !== null ? 'text-rose-600 dark:text-rose-400' : ''}>
                {fin.avgLossUsd !== null ? fmtSignedUsd(fin.avgLossUsd) : '—'}
              </strong>
            </span>
          </div>
        </div>

        {/* 5. Max Drawdown */}
        <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
          <div className="flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 font-medium">
            <span>{f.maxDrawdownLabel}</span>
            <GlassTooltip text={f.maxDrawdownTip} />
          </div>
          <div
            className={`text-lg font-bold mt-1.5 ${
              fin.maxDrawdownUsd > 0
                ? 'text-rose-600 dark:text-rose-400'
                : 'text-emerald-600 dark:text-emerald-400'
            }`}
          >
            {fin.maxDrawdownUsd > 0 ? `-${fmtUsd(fin.maxDrawdownUsd)}` : '$0.00'}
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
            {fin.maxDrawdownUsd > 0 ? `-${fin.maxDrawdownPct.toFixed(1)}%` : f.noDrawdown}
          </div>
        </div>
      </div>
    </section>
  );
};

interface BotDetailScreenProps {
  bot: BotData;
  theme: 'dark' | 'light';
  activeEnv?: ContourEnv;
  collectedAt?: string;
  snapshotEvents?: UnifiedEvent[];
  countdownNowMs: number;
  initialTab?: 'overview' | 'whales' | 'settings';
  onBack: () => void;
  onRequestToggleBot: (bot: BotData) => void;
  onSnapshotRefresh?: () => void;
  onSnapshotUpdated?: (snapshot: DashboardSnapshot) => void;
}

export const BotDetailScreen: React.FC<BotDetailScreenProps> = ({
  bot,
  theme,
  activeEnv = 'paper',
  collectedAt,
  snapshotEvents,
  countdownNowMs,
  initialTab = 'overview',
  onBack,
  onRequestToggleBot,
  onSnapshotRefresh,
  onSnapshotUpdated,
}) => {
  const { t, locale, timezone, botName, botSubtitle } = useI18n();
  const m = bot.metrics;
  const isActive = bot.state?.is_active;
  const [activeTab, setActiveTab] = useState<'overview' | 'whales' | 'settings'>(initialTab);
  const [chartPeriod, setChartPeriod] = useState<ChartPeriod>('24h');

  useEffect(() => {
    setActiveTab(initialTab);
  }, [bot.id, initialTab]);

  // Strict env isolation: only pass fallback events belonging to this bot and matching env
  const isolatedFallbackEvents = useMemo(() => {
    if (!snapshotEvents) return undefined;
    if (bot.env && bot.env !== activeEnv) return undefined;
    return snapshotEvents.filter((ev) => ev.bot_id === bot.id);
  }, [snapshotEvents, bot.id, bot.env, activeEnv]);

  const strategyProfitWindow = useMemo(
    () =>
      buildBotProfitWindow(
        bot,
        collectedAt,
        { start: t.overview.chartStart, now: t.overview.chartNow },
        locale,
        timezone,
        chartPeriod,
        isolatedFallbackEvents
      ),
    [
      bot,
      collectedAt,
      t.overview.chartStart,
      t.overview.chartNow,
      locale,
      timezone,
      chartPeriod,
      isolatedFallbackEvents,
    ]
  );

  const strategyActivitySeries = useMemo(
    () =>
      buildBotActivitySeries(
        bot,
        collectedAt,
        locale,
        timezone,
        chartPeriod,
        isolatedFallbackEvents
      ),
    [bot, collectedAt, locale, timezone, chartPeriod, isolatedFallbackEvents]
  );

  const supportsSettings = ['poly_weather', 'poly_copy', 'poly_crypto', 'poly_sport', 'poly_news'].includes(
    bot.module_type
  );
  const supportsWhaleRating = bot.module_type === 'poly_copy';
  const isLiveDryRunBot = activeEnv === 'live' && !isMicroLiveBot(bot);
  const isLiveRealBot = activeEnv === 'live' && isMicroLiveBot(bot);

  return (
    <div className="space-y-6">
      {isLiveDryRunBot && (
        <div
          data-testid="bot-detail-dryrun-banner"
          className="glass-card px-5 py-3.5 border border-amber-400/40 bg-amber-500/[0.08] flex flex-wrap items-center justify-between gap-2 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="px-2.5 py-0.5 rounded-full font-bold tracking-wide bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-400/40">
              {t.overview.dryRunTestBalanceBanner}
            </span>
            <span className="text-amber-900/90 dark:text-amber-100/85">
              {t.overview.dryRunTestBalanceDesc}
            </span>
          </div>
        </div>
      )}
      {/* Shared Strategy Header Banner */}
      <section className="glass-card p-6">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
          <div className="flex items-start gap-3.5">
            <button
              type="button"
              onClick={onBack}
              className="glass-control mt-0.5 p-2 rounded-xl text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white focus:outline-none"
              title={t.botDetail.backToOverview}
            >
              <ArrowLeft size={16} />
            </button>
            <BotIcon icon={bot.icon} color={bot.accent_color} size="lg" />
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg sm:text-xl font-bold text-slate-900 dark:text-white">
                  {botName(bot.module_type, bot.name)}
                </h2>
                <span
                  className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-semibold border ${
                    isActive
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/30'
                      : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-400/30'
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      isActive ? 'bg-emerald-400 animate-pulse' : 'bg-amber-400'
                    }`}
                  />
                  {isActive ? t.status.active : t.status.paused}
                </span>
                {isLiveRealBot && (
                  <span className="px-2 py-0.5 rounded-full text-[11px] font-bold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-400/35">
                    {bot.execution_mode || 'MICRO_LIVE'}
                  </span>
                )}
                {isLiveDryRunBot && (
                  <span className="px-2 py-0.5 rounded-full text-[11px] font-bold bg-amber-500/15 text-amber-800 dark:text-amber-200 border border-amber-400/35">
                    DRY-RUN
                  </span>
                )}
                {bot.state?.pause_reason && !isActive && (
                  <span className="text-xs text-amber-600 dark:text-amber-400">
                    ({bot.state.pause_reason})
                  </span>
                )}
              </div>
              <p className="text-xs text-slate-500 dark:text-slate-300/80 mt-1">
                {botSubtitle(bot.module_type, bot.subtitle)}
              </p>
              <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                <span>
                  Docker:{' '}
                  <strong className="text-slate-700 dark:text-slate-200">{bot.container_name}</strong>{' '}
                  ({bot.container?.status || '—'})
                </span>
                {bot.container?.mem_used_mb !== undefined && (
                  <span>
                    RAM:{' '}
                    <strong className="text-slate-700 dark:text-slate-200">
                      {bot.container.mem_used_mb.toFixed(1)} MB
                    </strong>{' '}
                    · CPU {bot.container.cpu_pct?.toFixed(2)}%
                  </span>
                )}
                <span>DB: {fmtBytes(bot.db_size_bytes)}</span>
                {bot.state?.updated_at && <span>{fmtTimestamp(bot.state.updated_at)}</span>}
              </div>
            </div>
          </div>

          <div className="self-start lg:self-center flex flex-wrap items-center gap-2.5">
            {supportsSettings && (
              <div className="inline-flex items-center p-1 rounded-xl bg-slate-200/65 dark:bg-white/[0.06] border border-slate-300/60 dark:border-white/10 text-xs">
                <button
                  type="button"
                  onClick={() => setActiveTab('overview')}
                  className={`px-3 py-1.5 rounded-lg font-semibold transition-all focus:outline-none ${
                    activeTab === 'overview'
                      ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  {t.botSettings.tabOverview}
                </button>
                {supportsWhaleRating && (
                  <button
                    type="button"
                    onClick={() => setActiveTab('whales')}
                    data-testid="tab-whale-rating"
                    className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-semibold transition-all focus:outline-none ${
                      activeTab === 'whales'
                        ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                        : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                    }`}
                  >
                    <Trophy size={13} />
                    <span>{t.whaleRating.tabLabel}</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setActiveTab('settings')}
                  className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-semibold transition-all focus:outline-none ${
                    activeTab === 'settings'
                      ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  <SlidersHorizontal size={13} />
                  <span>{t.botSettings.tabSettings}</span>
                </button>
              </div>
            )}

            <button
              type="button"
              onClick={() => onRequestToggleBot(bot)}
              className={`flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold border transition-all focus:outline-none ${
                isActive
                  ? 'bg-amber-500/15 hover:bg-amber-500/25 text-amber-700 dark:text-amber-300 border-amber-400/30'
                  : 'bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-700 dark:text-emerald-300 border-emerald-400/30'
              }`}
            >
              {isActive ? <Pause size={15} /> : <Play size={15} />}
              <span>{isActive ? t.botDetail.pauseBtn : t.botDetail.resumeBtn}</span>
            </button>
          </div>
        </div>

        {/* 4 Strategy KPIs */}
        <div className="mt-5 grid grid-cols-2 lg:grid-cols-4 gap-3.5 pt-4 border-t border-slate-200/60 dark:border-white/10 tabular-nums">
          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.strategyBalance}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-0.5">
              {fmtUsd(m.mtm_equity_usd)}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.overview.deposit}: {fmtUsd(m.initial_balance_usd, 0)}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.funds}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-0.5">
              {fmtUsd(m.cash_usd)}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.overview.inDeals}: {fmtUsd(m.open_cost_usd)} ({m.open_positions_count})
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.profit}
            </div>
            <div
              className={`text-lg font-bold mt-0.5 ${pnlColorClass(
                m.unrealized_pnl_usd + m.realized_pnl_usd
              )}`}
            >
              {fmtSignedUsd(m.unrealized_pnl_usd + m.realized_pnl_usd)}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.realizedShort}:{' '}
              <span className={pnlColorClass(m.realized_pnl_usd)}>
                {fmtSignedUsd(m.realized_pnl_usd)}
              </span>{' '}
              · {t.botDetail.openShort} {fmtSignedPct(m.unrealized_pnl_pct)}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-emerald-500/15 border border-emerald-400/25">
            <div className="text-[11px] text-emerald-700 dark:text-emerald-300 flex items-center gap-1">
              <Trophy size={12} /> {t.botDetail.forecast}
            </div>
            <div className="text-lg font-bold text-emerald-600 dark:text-emerald-400 mt-0.5">
              {fmtSignedUsd(m.win_potential.net_profit_usd)}
            </div>
            <div className="text-[11px] text-slate-600 dark:text-slate-300">
              {t.table.revenuePrefix} {fmtUsd(m.win_potential.payout_usd)} (
              {fmtSignedPct(m.win_potential.roi_pct)})
            </div>
          </div>
        </div>
      </section>

      {activeTab === 'settings' && supportsSettings ? (
        <BotSettingsPanel
          bot={bot}
          onRequestToggleBot={onRequestToggleBot}
          onSettingsApplied={onSnapshotRefresh}
        />
      ) : activeTab === 'whales' && supportsWhaleRating ? (
        <WhaleRatingSection
          botId={bot.id}
          wallets={bot.details?.wallets || []}
          onSnapshotUpdated={onSnapshotUpdated}
          onSnapshotRefresh={onSnapshotRefresh}
        />
      ) : (
        <>
          <DynamicsChartCard
            key={bot.id}
            title={t.overview.strategyDynamics}
            theme={theme}
            period={chartPeriod}
            onPeriodChange={setChartPeriod}
            profitWindow={strategyProfitWindow}
            activitySeries={strategyActivitySeries}
            showTradeSummaryPill={true}
            testId="strategy-dynamics-chart"
          />
          <StrategyFinancialsCard bot={bot} />
          {bot.module_type === 'poly_copy' && (
            <PolyCopyModule
              bot={bot}
              nowMs={countdownNowMs}
              onOpenWhalesTab={() => setActiveTab('whales')}
            />
          )}
          {bot.module_type === 'poly_weather' && (
            <PolyWeatherModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_crypto' && (
            <PolyCryptoModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_sport' && (
            <PolySportModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_arb' && (
            <PolyArbModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_bonds' && (
            <PolyBondsModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_trackers' && (
            <PolyTrackersModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_maker' && (
            <PolyMakerModule bot={bot} nowMs={countdownNowMs} />
          )}
          {bot.module_type === 'poly_news' && <PolyNewsModule bot={bot} nowMs={countdownNowMs} />}
          {!['poly_copy', 'poly_weather', 'poly_crypto', 'poly_sport', 'poly_arb', 'poly_bonds', 'poly_trackers', 'poly_maker', 'poly_news'].includes(
            bot.module_type
          ) && <GenericBotModule bot={bot} nowMs={countdownNowMs} />}
        </>
      )}
    </div>
  );
};

/* 1. POLY_COPY MODULE */

const PolyCopyModule: React.FC<{
  bot: BotData;
  nowMs: number;
  onOpenWhalesTab: () => void;
}> = ({ bot, nowMs, onOpenWhalesTab }) => {
  const { t } = useI18n();
  const wallets: WalletStat[] = bot.details?.wallets || [];
  const tradesLog: Array<Record<string, any>> = bot.details?.trades_log || [];
  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [actionFilter, setActionFilter] = useState<string>('all');
  const [expandedCopyTech, setExpandedCopyTech] = useState<Record<string, boolean>>({});

  const skipsCount = useMemo(
    () =>
      tradesLog.filter((row) => String(row.action || '').toUpperCase().startsWith('SKIP_')).length,
    [tradesLog]
  );

  const filteredLogs = useMemo(
    () =>
      tradesLog.filter((row) => {
        const act = String(row.action || '').toUpperCase();
        if (actionFilter === 'all') return true;
        if (actionFilter === 'SKIPS') return act.startsWith('SKIP_');
        return act === actionFilter;
      }),
    [tradesLog, actionFilter]
  );

  return (
    <div className="space-y-6">
      <TopWhalesPreviewCard wallets={wallets} onOpenFullRating={onOpenWhalesTab} />

      <PositionsSwitcher
        openPositions={bot.open_positions}
        closedPositions={bot.closed_positions}
        tradesLog={tradesLog as unknown as Array<Record<string, unknown>>}
        nowMs={nowMs}
        tab={posTab}
        onTabChange={setPosTab}
      />

      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.tradesLogTitle} ({filteredLogs.length})
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.tradesLogSubtitle}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            {(['all', 'BUY', 'SELL', 'RESOLVE'] as const).map((act) => (
              <button
                key={act}
                type="button"
                onClick={() => setActionFilter(act)}
                className={`px-2.5 py-1 rounded-lg font-medium transition-all focus:outline-none ${
                  actionFilter === act
                    ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {act === 'all' ? t.table.all : humanActionLabel(act, t)}
              </button>
            ))}

            <span
              className="hidden sm:inline-block h-4 w-px bg-slate-300/80 dark:bg-white/15 mx-1"
              aria-hidden="true"
            />

            <button
              type="button"
              onClick={() => setActionFilter('SKIPS')}
              className={`px-2.5 py-1 rounded-lg font-medium inline-flex items-center gap-1.5 transition-all focus:outline-none ${
                actionFilter === 'SKIPS'
                  ? 'bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-400/35 shadow-sm'
                  : 'text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200'
              }`}
            >
              <span>{t.dealsScreen.skipsTab}</span>
              {skipsCount > 0 && (
                <span className="tabular-nums text-[10px] px-1.5 py-0.5 rounded-full bg-slate-300/60 dark:bg-white/10 text-slate-600 dark:text-slate-300">
                  {skipsCount}
                </span>
              )}
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                <th className="py-3 px-4">{t.botDetail.colTime}</th>
                <th className="py-3 px-3">{t.botDetail.colEventType}</th>
                <th className="py-3 px-3">{t.table.traderPrefix}</th>
                <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                <th className="py-3 px-3 text-right">{t.botDetail.colWhaleToSim}</th>
                <th className="py-3 px-3 text-right">Slip %</th>
                <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                <th className="py-3 px-4 text-right">{t.botDetail.colNote}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
              {filteredLogs.length === 0 ? (
                <tr>
                  <td colSpan={8} className="py-10 text-center text-slate-500">
                    {t.botDetail.noRecords}
                  </td>
                </tr>
              ) : (
                filteredLogs.map((row) => {
                  const rowKey = String(row.id);
                  const { summary, techDetails } = humanizeEventNote(
                    row.action,
                    row.note,
                    row.pnl_usd,
                    t
                  );
                  const techOpen = Boolean(expandedCopyTech[rowKey]);
                  return (
                    <tr key={row.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-2.5 px-4 whitespace-nowrap text-slate-500 dark:text-slate-400">
                        {fmtTimestamp(row.timestamp)}
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[10px] font-semibold ${actionBadgeClass(
                            row.action
                          )}`}
                        >
                          {humanActionLabel(row.action, t)}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap font-medium text-slate-700 dark:text-slate-200">
                        {row.source_wallet_label || shortAddress(row.source_wallet)}
                      </td>
                      <td className="py-2.5 px-4">
                        <div className="font-medium text-slate-900 dark:text-slate-100">
                          {row.market_question || '—'}
                        </div>
                        <div className="text-[11px] text-slate-500">{row.outcome}</div>
                      </td>
                      <td className="py-2.5 px-3 text-right whitespace-nowrap text-slate-700 dark:text-slate-200">
                        {fmtPrice(row.wallet_price)} → {fmtPrice(row.sim_price)}
                      </td>
                      <td className="py-2.5 px-3 text-right whitespace-nowrap text-slate-600 dark:text-slate-300">
                        {row.slippage_pct != null ? `${Number(row.slippage_pct).toFixed(2)}%` : '—'}
                      </td>
                      <td className="py-2.5 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {row.size_usd ? fmtUsd(row.size_usd) : '—'}
                      </td>
                      <td className="py-2.5 px-4 text-right">
                        {row.pnl_usd != null && Number(row.pnl_usd) !== 0 && (
                          <div className={`font-semibold ${pnlColorClass(row.pnl_usd)}`}>
                            {fmtSignedUsd(row.pnl_usd)}
                          </div>
                        )}
                        <div className="flex flex-col items-end gap-1">
                          {summary && (
                            <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate max-w-[240px]">
                              {summary}
                            </div>
                          )}
                          {techDetails && (
                            <button
                              type="button"
                              onClick={() =>
                                setExpandedCopyTech((prev) => ({
                                  ...prev,
                                  [rowKey]: !prev[rowKey],
                                }))
                              }
                              className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-200/70 dark:bg-white/[0.06] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200"
                            >
                              <Code2 size={10} />
                              <span>
                                {techOpen
                                  ? t.dealsScreen.hideTechDetails
                                  : t.dealsScreen.techDetails}
                              </span>
                            </button>
                          )}
                          {techDetails && techOpen && (
                            <div className="text-[10px] font-mono text-slate-500 dark:text-slate-400 break-all max-w-[260px] text-left bg-slate-900/[0.05] dark:bg-black/30 px-2 py-1 rounded">
                              {techDetails}
                            </div>
                          )}
                          {!summary && !techDetails && (
                            <span className="text-[11px] text-slate-400">—</span>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
};

/* 2. POLY_WEATHER MODULE */

const PolyWeatherModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const horizons: Array<{ horizon: string; count: number; cost_usd: number }> =
    bot.details?.horizon_summary || [];
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const stationBias: StationBiasPayload = bot.details?.station_bias || {
    updated_at: null,
    lookback_days: 0,
    calibrated_count: 0,
    total_count: 0,
    stations: [],
  };

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [stationSearch, setStationSearch] = useState('');
  const [unitFilter, setUnitFilter] = useState<'all' | 'C' | 'F'>('all');
  const [skipsExpanded, setSkipsExpanded] = useState(false);

  const filteredStations = useMemo(() => {
    const q = stationSearch.trim().toLowerCase();
    return (stationBias.stations || []).filter((s) => {
      if (unitFilter !== 'all' && s.unit !== unitFilter) return false;
      if (!q) return true;
      return s.city.toLowerCase().includes(q) || s.icao.toLowerCase().includes(q);
    });
  }, [stationBias.stations, stationSearch, unitFilter]);

  const weatherTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, weatherTradesLog),
    [bot.closed_positions, weatherTradesLog]
  );

  return (
    <div className="space-y-6">
      {/* Horizons + Collapsible Capital Protection Accordion */}
      <div className="space-y-4">
        <div className="glass-card p-5">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">
              {t.botDetail.horizonsTitle}
            </h3>
            {meta.last_scan_at && (
              <span className="text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
              </span>
            )}
          </div>
          <div className="grid grid-cols-3 gap-3 tabular-nums">
            {['+0d', '+1d', '+2d'].map((tag) => {
              const found = horizons.find((h) => h.horizon === tag);
              return (
                <div
                  key={tag}
                  className="p-3 rounded-xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10 text-center"
                >
                  <div className="text-xs font-bold text-emerald-600 dark:text-emerald-400">
                    {tag}
                  </div>
                  <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
                    {found?.count ?? 0}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">
                    {fmtUsd(found?.cost_usd ?? 0, 0)}
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        <section className="glass-card overflow-hidden">
          <button
            type="button"
            onClick={() => setSkipsExpanded((v) => !v)}
            className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="h-8 w-8 rounded-xl bg-emerald-500/15 border border-emerald-400/30 text-emerald-600 dark:text-emerald-400 flex items-center justify-center shrink-0">
                <ShieldCheck size={16} />
              </div>
              <div className="min-w-0">
                <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                  <span>{t.financials.capitalProtectionTitle}</span>
                  <span className="text-slate-400 font-normal">·</span>
                  <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                    {t.financials.filteredOutPrefix}{' '}
                    <strong className="text-slate-900 dark:text-white">
                      {fmtInt(totalSkips)}
                    </strong>{' '}
                    {t.financials.riskyMarketsSuffix}
                  </span>
                </div>
              </div>
            </div>

            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
              <span>
                {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
              </span>
              {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
            </span>
          </button>

          {skipsExpanded && (
            <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
              {skipSummary.length === 0 ? (
                <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                  {skipSummary.map((item) => (
                    <div
                      key={item.action}
                      className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                    >
                      <div className="flex items-center justify-between gap-2 text-xs">
                        <span
                          className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                            item.action
                          )}`}
                        >
                          {humanActionLabel(item.action, t)}
                        </span>
                        <span className="text-slate-700 dark:text-slate-200 font-semibold">
                          {fmtInt(item.count)}{' '}
                          <span className="text-slate-400 font-normal">
                            ({item.pct.toFixed(1)}%)
                          </span>
                        </span>
                      </div>
                      <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                        <div
                          className="h-full rounded-full bg-gradient-to-r from-emerald-400 to-cyan-400"
                          style={{ width: `${Math.max(2, item.pct)}%` }}
                        />
                      </div>
                      <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                        {humanSkipDescription(item.action, t)}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.weatherPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.weatherPosSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {(posTab === 'open' ? openSortedPositions.length : closedResolved.rows.length) === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {posTab === 'open' ? t.table.emptyNoDeals : t.botDetail.noClosed}
          </div>
        ) : posTab === 'open' ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colCity}</th>
                  <th className="py-3 px-3">{t.botDetail.colDateHorizon}</th>
                  <th className="py-3 px-3">{t.botDetail.colBucket}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">
                    <button
                      type="button"
                      onClick={() =>
                        setSettlementSort((prev) => (prev === 'asc' ? 'desc' : 'asc'))
                      }
                      className="inline-flex items-center gap-1 uppercase tracking-wider font-semibold text-blue-600 dark:text-sky-300 hover:text-blue-500 focus:outline-none"
                      title={t.time.sortTooltip}
                    >
                      <span>
                        {t.time.settlementColumn} ({tzShort})
                      </span>
                      {settlementSort === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
                    </button>
                  </th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colModelVsPrice}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                  <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {openSortedPositions.map((p) => (
                  <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                    <td className="py-3 px-4">
                      <div className="font-semibold text-slate-900 dark:text-white">
                        {p.city || p.market_label}
                      </div>
                      <div className="text-[11px] font-mono text-slate-400">{p.station_icao}</div>
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap">
                      <div className="text-slate-800 dark:text-slate-200 font-medium">
                        {p.target_date}
                      </div>
                      <span className="inline-flex px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 text-[10px] font-semibold mt-0.5">
                        {p.horizon_tag}
                      </span>
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap font-semibold text-slate-800 dark:text-slate-100">
                      {p.bucket_label}
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap">
                      <span
                        className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                          p.outcome
                        )}`}
                      >
                        {p.outcome}
                      </span>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <SettlementCell pos={p} nowMs={nowMs} />
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <span className="font-semibold text-blue-600 dark:text-sky-300">
                        {fmtProb(p.model_prob)}
                      </span>
                      <span className="text-slate-400 mx-1">vs</span>
                      <span className="text-slate-700 dark:text-slate-200">
                        {fmtProb(p.entry_vwap)}
                      </span>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-emerald-600 dark:text-emerald-400">
                      {p.edge_at_entry !== undefined
                        ? `+${(p.edge_at_entry * 100).toFixed(1)}%`
                        : '—'}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                      {fmtUsd(p.cost_usd)}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="font-semibold text-slate-900 dark:text-white">
                        {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                      </div>
                      <div className={`text-[11px] ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                        {fmtSignedUsd(p.unrealized_pnl_usd ?? 0)}
                      </div>
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="font-semibold text-emerald-700 dark:text-emerald-300">
                        {fmtSignedUsd(p.win_potential.net_profit_usd)}
                      </div>
                      <div className="text-[10px] text-slate-500 dark:text-slate-400">
                        {t.table.revenuePrefix} {fmtUsd(p.win_potential.payout_usd)}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colCity}</th>
                  <th className="py-3 px-3">{t.botDetail.colDateHorizon}</th>
                  <th className="py-3 px-3">{t.botDetail.colBucket}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colModelVsPrice}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {p.city || p.market_label}
                        </div>
                        <div className="text-[11px] font-mono text-slate-400">{p.station_icao}</div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <div className="text-slate-800 dark:text-slate-200 font-medium">
                          {p.target_date}
                        </div>
                        <span className="inline-flex px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 text-[10px] font-semibold mt-0.5">
                          {p.horizon_tag}
                        </span>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap font-semibold text-slate-800 dark:text-slate-100">
                        {p.bucket_label}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                            p.outcome
                          )}`}
                        >
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <span className="font-semibold text-blue-600 dark:text-sky-300">
                          {fmtProb(p.model_prob)}
                        </span>
                        <span className="text-slate-400 mx-1">vs</span>
                        <span className="text-slate-700 dark:text-slate-200">
                          {fmtProb(p.entry_vwap)}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-600 dark:text-slate-300">
                        {p.edge_at_entry !== undefined
                          ? `+${(p.edge_at_entry * 100).toFixed(1)}%`
                          : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(row.costUsd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="flex flex-col items-end gap-0.5">
                          <ClosedStatusBadge kind={row.kind} />
                          {p.closed_at && (
                            <span className="text-[10px] text-slate-400">
                              {fmtTimestamp(p.closed_at)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              <tfoot className="tabular-nums">
                <tr className="border-t border-slate-300/60 dark:border-white/15 bg-white/40 dark:bg-white/[0.04] font-semibold">
                  <td colSpan={6} className="py-3 px-4 text-slate-700 dark:text-slate-200">
                    {t.table.totalRow} ({closedResolved.rows.length})
                  </td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalCostUsd)}
                  </td>
                  <td className="py-3 px-3 text-right text-slate-400">—</td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalPayoutUsd)}
                  </td>
                  <td className="py-3 px-4 text-right whitespace-nowrap">
                    <div
                      className={`font-bold ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      {fmtSignedUsd(closedResolved.totals.totalRealizedPnlUsd)}
                    </div>
                    <div
                      className={`text-[10px] ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      ({fmtSignedPct(closedResolved.totals.totalRoiPct)})
                    </div>
                  </td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>

      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-col md:flex-row md:items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.airportsTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 tabular-nums">
              {stationBias.calibrated_count} / {stationBias.total_count} {t.botDetail.airportsMeta}{' '}
              {stationBias.lookback_days}d
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
              {(['all', 'C', 'F'] as const).map((u) => (
                <button
                  key={u}
                  type="button"
                  onClick={() => setUnitFilter(u)}
                  className={`px-2.5 py-1 rounded-lg font-medium focus:outline-none ${
                    unitFilter === u
                      ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300'
                  }`}
                >
                  {u === 'all' ? t.table.all : `°${u}`}
                </button>
              ))}
            </div>

            <div className="relative">
              <Search
                size={14}
                className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400"
              />
              <input
                type="text"
                value={stationSearch}
                onChange={(e) => setStationSearch(e.target.value)}
                placeholder={t.botDetail.airportsSearch}
                className="glass-input w-48 sm:w-56 pl-8 pr-3 py-1.5 rounded-xl text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500"
              />
            </div>
          </div>
        </div>

        <div className="overflow-x-auto max-h-[420px] overflow-y-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead className="sticky top-0 bg-white/85 dark:bg-[#0b1228]/95 backdrop-blur-md z-10">
              <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400">
                <th className="py-2.5 px-4">ICAO</th>
                <th className="py-2.5 px-3">{t.botDetail.colCityName}</th>
                <th className="py-2.5 px-3">{t.botDetail.colUnit}</th>
                <th className="py-2.5 px-3 text-right">Bias</th>
                <th className="py-2.5 px-3 text-right">RMSE</th>
                <th className="py-2.5 px-3 text-right">Raw RMSE</th>
                <th className="py-2.5 px-3 text-right">{t.botDetail.colImprove}</th>
                <th className="py-2.5 px-4 text-right">{t.botDetail.colSamples}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
              {filteredStations.map((st) => (
                <tr key={st.icao} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                  <td className="py-2.5 px-4 font-mono font-semibold text-blue-600 dark:text-sky-300">
                    {st.icao}
                  </td>
                  <td className="py-2.5 px-3 font-medium text-slate-900 dark:text-slate-100">
                    {st.city}
                  </td>
                  <td className="py-2.5 px-3 text-slate-500">°{st.unit}</td>
                  <td
                    className={`py-2.5 px-3 text-right font-semibold ${
                      st.bias > 0
                        ? 'text-amber-600 dark:text-amber-400'
                        : st.bias < 0
                          ? 'text-sky-600 dark:text-sky-400'
                          : 'text-slate-500'
                    }`}
                  >
                    {st.bias > 0 ? `+${st.bias.toFixed(3)}` : st.bias.toFixed(3)}
                  </td>
                  <td className="py-2.5 px-3 text-right font-semibold text-slate-900 dark:text-white">
                    {st.rmse.toFixed(3)}
                  </td>
                  <td className="py-2.5 px-3 text-right text-slate-500">
                    {st.raw_rmse.toFixed(3)}
                  </td>
                  <td className="py-2.5 px-3 text-right">
                    <span
                      className={
                        st.improvement > 0
                          ? 'text-emerald-600 dark:text-emerald-400 font-medium'
                          : 'text-slate-400'
                      }
                    >
                      {st.improvement > 0 ? `-${st.improvement.toFixed(3)}` : '0.000'}
                    </span>
                  </td>
                  <td className="py-2.5 px-4 text-right text-slate-600 dark:text-slate-300">
                    {st.samples}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
};

/* 2B. POLY_CRYPTO MODULE */

function formatCryptoSpot(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  if (val >= 1000) return `$${val.toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
  return `$${val.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function cryptoMarketTypeLabel(
  marketType: string | undefined,
  bd: {
    cryptoTypeAbove: string;
    cryptoTypeBelow: string;
    cryptoTypeRange: string;
    cryptoTypeTouchUp: string;
    cryptoTypeTouchDown: string;
  }
): string {
  const mt = (marketType || '').toUpperCase();
  if (mt === 'EXPIRY_ABOVE') return bd.cryptoTypeAbove;
  if (mt === 'EXPIRY_BELOW') return bd.cryptoTypeBelow;
  if (mt === 'EXPIRY_RANGE') return bd.cryptoTypeRange;
  if (mt === 'ONE_TOUCH_UP') return bd.cryptoTypeTouchUp;
  if (mt === 'ONE_TOUCH_DOWN') return bd.cryptoTypeTouchDown;
  return mt || '—';
}

const PolyCryptoModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const assetExposure: CryptoAssetExposure[] = bot.details?.asset_exposure || [];
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const cryptoTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [skipsExpanded, setSkipsExpanded] = useState(false);

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, cryptoTradesLog),
    [bot.closed_positions, cryptoTradesLog]
  );

  return (
    <div className="space-y-6">
      {/* Per-Asset Exposure & Live Deribit IV Strip + Collapsible Capital Protection Accordion */}
      <div className="space-y-4">
        <div className="glass-card p-5">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3.5">
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">
              {t.botDetail.cryptoMarketsTitle}
            </h3>
            <div className="flex items-center gap-3 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
              {bot.details?.accounting_ok !== false && (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 font-semibold text-[10px]">
                  accounting_ok
                </span>
              )}
              {meta.last_scan_at && (
                <span>
                  {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
                </span>
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5 tabular-nums">
            {assetExposure.map((ae) => {
              const pct = Math.min(100, Math.max(0, ae.utilization_pct || 0));
              const ivStr =
                ae.atm_iv_7d !== null && ae.atm_iv_7d !== undefined
                  ? `${(ae.atm_iv_7d * 100).toFixed(1)}%`
                  : '—';
              return (
                <div
                  key={ae.asset}
                  className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10 space-y-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-bold text-violet-600 dark:text-violet-300">
                      {ae.asset}
                    </span>
                    <span className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">
                      {formatCryptoSpot(ae.deribit_spot)}
                      <span className="text-slate-400 font-normal ml-1.5">IV {ivStr}</span>
                    </span>
                  </div>

                  <div className="flex items-baseline justify-between gap-2">
                    <span className="text-base font-bold text-slate-900 dark:text-white">
                      {fmtUsd(ae.cost_usd, 0)}{' '}
                      <span className="text-xs font-normal text-slate-400">
                        / {fmtUsd(ae.cap_usd, 0)}
                      </span>
                    </span>
                    <span className="text-[11px] text-slate-500 dark:text-slate-400">
                      {ae.open_count} {t.botDetail.colOpen.toLowerCase()} · {pct.toFixed(0)}%
                    </span>
                  </div>

                  <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                    <div
                      className="h-full rounded-full bg-gradient-to-r from-indigo-500 via-violet-500 to-fuchsia-500 transition-all duration-500"
                      style={{ width: `${Math.max(ae.cost_usd > 0 ? 4 : 0, pct)}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Collapsible Capital Protection Card */}
        <section className="glass-card overflow-hidden">
          <button
            type="button"
            onClick={() => setSkipsExpanded((v) => !v)}
            className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="h-8 w-8 rounded-xl bg-violet-500/15 border border-violet-400/30 text-violet-600 dark:text-violet-300 flex items-center justify-center shrink-0">
                <ShieldCheck size={16} />
              </div>
              <div className="min-w-0">
                <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                  <span>{t.financials.capitalProtectionTitle}</span>
                  <span className="text-slate-400 font-normal">·</span>
                  <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                    {t.financials.filteredOutPrefix}{' '}
                    <strong className="text-slate-900 dark:text-white">
                      {fmtInt(totalSkips)}
                    </strong>{' '}
                    {t.financials.riskyMarketsSuffix}
                  </span>
                </div>
              </div>
            </div>

            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
              <span>
                {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
              </span>
              {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
            </span>
          </button>

          {skipsExpanded && (
            <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
              {skipSummary.length === 0 ? (
                <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                  {skipSummary.map((item) => (
                    <div
                      key={item.action}
                      className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                    >
                      <div className="flex items-center justify-between gap-2 text-xs">
                        <span
                          className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                            item.action
                          )}`}
                        >
                          {humanActionLabel(item.action, t)}
                        </span>
                        <span className="text-slate-700 dark:text-slate-200 font-semibold">
                          {fmtInt(item.count)}{' '}
                          <span className="text-slate-400 font-normal">
                            ({item.pct.toFixed(1)}%)
                          </span>
                        </span>
                      </div>
                      <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                        <div
                          className="h-full rounded-full bg-gradient-to-r from-indigo-500 to-violet-400"
                          style={{ width: `${Math.max(2, item.pct)}%` }}
                        />
                      </div>
                      <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                        {humanSkipDescription(item.action, t)}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Crypto Positions Table (Open / Closed) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.cryptoPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.cryptoPosSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {(posTab === 'open' ? openSortedPositions.length : closedResolved.rows.length) === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {posTab === 'open' ? t.table.emptyNoDeals : t.botDetail.noClosed}
          </div>
        ) : posTab === 'open' ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colAssetType}</th>
                  <th className="py-3 px-3">{t.botDetail.colConditionStrike}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">
                    <button
                      type="button"
                      onClick={() =>
                        setSettlementSort((prev) => (prev === 'asc' ? 'desc' : 'asc'))
                      }
                      className="inline-flex items-center gap-1 uppercase tracking-wider font-semibold text-blue-600 dark:text-sky-300 hover:text-blue-500 focus:outline-none"
                      title={t.time.sortTooltip}
                    >
                      <span>
                        {t.time.settlementColumn} ({tzShort})
                      </span>
                      {settlementSort === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
                    </button>
                  </th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colIvModelVsMarket}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                  <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {openSortedPositions.map((p) => (
                  <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                    <td className="py-3 px-4 whitespace-nowrap">
                      <div className="flex items-center gap-1.5">
                        <span className="font-bold text-slate-900 dark:text-white">
                          {p.asset || '—'}
                        </span>
                        <span className="px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-700 dark:text-violet-300 border border-violet-400/25 text-[10px] font-semibold">
                          {cryptoMarketTypeLabel(p.market_type, t.botDetail)}
                        </span>
                      </div>
                    </td>
                    <td className="py-3 px-3">
                      <div className="font-semibold text-slate-900 dark:text-white whitespace-nowrap">
                        {p.strike_label || p.market_label}
                      </div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                        {t.botDetail.spotShort}:{' '}
                        <span className="font-mono text-slate-700 dark:text-slate-200">
                          {formatCryptoSpot(p.current_spot ?? p.spot_at_entry)}
                        </span>
                      </div>
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap">
                      <span
                        className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                          p.outcome
                        )}`}
                      >
                        {p.outcome}
                      </span>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <SettlementCell pos={p} nowMs={nowMs} />
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="text-[11px] font-semibold text-violet-600 dark:text-violet-300">
                        IV {p.iv_at_entry !== undefined ? `${(p.iv_at_entry * 100).toFixed(1)}%` : '—'}
                      </div>
                      <div>
                        <span className="font-semibold text-blue-600 dark:text-sky-300">
                          {fmtProb(p.model_prob)}
                        </span>
                        <span className="text-slate-400 mx-1">vs</span>
                        <span className="text-slate-700 dark:text-slate-200">
                          {fmtProb(p.entry_vwap)}
                        </span>
                      </div>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-emerald-600 dark:text-emerald-400">
                      {p.edge_at_entry !== undefined
                        ? `+${(p.edge_at_entry * 100).toFixed(1)}%`
                        : '—'}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                      {fmtUsd(p.cost_usd)}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="font-semibold text-slate-900 dark:text-white">
                        {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                      </div>
                      <div className={`text-[11px] ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                        {fmtSignedUsd(p.unrealized_pnl_usd ?? 0)}
                      </div>
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="font-semibold text-emerald-700 dark:text-emerald-300">
                        {fmtSignedUsd(p.win_potential.net_profit_usd)}
                      </div>
                      <div className="text-[10px] text-slate-500 dark:text-slate-400">
                        {t.table.revenuePrefix} {fmtUsd(p.win_potential.payout_usd)}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colAssetType}</th>
                  <th className="py-3 px-3">{t.botDetail.colConditionStrike}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colIvModelVsMarket}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 whitespace-nowrap">
                        <div className="flex items-center gap-1.5">
                          <span className="font-bold text-slate-900 dark:text-white">
                            {p.asset || '—'}
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-700 dark:text-violet-300 border border-violet-400/25 text-[10px] font-semibold">
                            {cryptoMarketTypeLabel(p.market_type, t.botDetail)}
                          </span>
                        </div>
                      </td>
                      <td className="py-3 px-3">
                        <div className="font-semibold text-slate-900 dark:text-white whitespace-nowrap">
                          {p.strike_label || p.market_label}
                        </div>
                        <div className="text-[11px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                          {t.botDetail.spotShort}:{' '}
                          <span className="font-mono">{formatCryptoSpot(p.spot_at_entry)}</span>
                        </div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                            p.outcome
                          )}`}
                        >
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="text-[11px] font-semibold text-violet-600 dark:text-violet-300">
                          IV {p.iv_at_entry !== undefined ? `${(p.iv_at_entry * 100).toFixed(1)}%` : '—'}
                        </div>
                        <div>
                          <span className="font-semibold text-blue-600 dark:text-sky-300">
                            {fmtProb(p.model_prob)}
                          </span>
                          <span className="text-slate-400 mx-1">vs</span>
                          <span className="text-slate-700 dark:text-slate-200">
                            {fmtProb(p.entry_vwap)}
                          </span>
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-600 dark:text-slate-300">
                        {p.edge_at_entry !== undefined
                          ? `+${(p.edge_at_entry * 100).toFixed(1)}%`
                          : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(row.costUsd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="flex flex-col items-end gap-0.5">
                          <ClosedStatusBadge kind={row.kind} />
                          {p.closed_at && (
                            <span className="text-[10px] text-slate-400">
                              {fmtTimestamp(p.closed_at)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              <tfoot className="tabular-nums">
                <tr className="border-t border-slate-300/60 dark:border-white/15 bg-white/40 dark:bg-white/[0.04] font-semibold">
                  <td colSpan={5} className="py-3 px-4 text-slate-700 dark:text-slate-200">
                    {t.table.totalRow} ({closedResolved.rows.length})
                  </td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalCostUsd)}
                  </td>
                  <td className="py-3 px-3 text-right text-slate-400">—</td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalPayoutUsd)}
                  </td>
                  <td className="py-3 px-4 text-right whitespace-nowrap">
                    <div
                      className={`font-bold ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      {fmtSignedUsd(closedResolved.totals.totalRealizedPnlUsd)}
                    </div>
                    <div
                      className={`text-[10px] ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      ({fmtSignedPct(closedResolved.totals.totalRoiPct)})
                    </div>
                  </td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

/* 2C. POLY_SPORT MODULE (Sports Value — Sharp Lines vs Polymarket) */

const PolySportModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const scanSummary: Record<string, any> = bot.details?.last_scan_summary || {};
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const sportTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [skipsExpanded, setSkipsExpanded] = useState(false);

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, sportTradesLog),
    [bot.closed_positions, sportTradesLog]
  );

  const isStandby =
    scanSummary.mode === 'standby_awaiting_sharp_odds' ||
    String(scanSummary.provider_status || '').includes('blocked_403') ||
    String(scanSummary.provider_status || '').includes('missing_odds_api_key');

  const polyBySport: Record<string, number> =
    scanSummary.poly_by_sport && typeof scanSummary.poly_by_sport === 'object'
      ? scanSummary.poly_by_sport
      : {};

  return (
    <div className="space-y-6">
      <div className="space-y-4">
        {/* Sharp Odds Provider Telemetry & Discovered Matches Card */}
        <div className="glass-card p-5 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">
              {t.botDetail.sportFeedTitle}
            </h3>
            <div className="flex items-center gap-2.5 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
              {bot.details?.accounting_ok !== false && (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 font-semibold text-[10px]">
                  accounting_ok
                </span>
              )}
              {meta.last_scan_at && (
                <span>
                  {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
                </span>
              )}
            </div>
          </div>

          {isStandby && (
            <div className="p-3.5 rounded-2xl bg-amber-500/15 border border-amber-400/35 text-xs text-amber-800 dark:text-amber-200 flex items-start gap-2.5">
              <ShieldAlert size={16} className="shrink-0 mt-0.5 text-amber-500" />
              <div className="space-y-0.5">
                <div className="font-bold">{t.botDetail.sportStandbyTitle}</div>
                <p className="opacity-90 leading-relaxed">{t.botDetail.sportStandbyDesc}</p>
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5 tabular-nums">
            <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
              <div className="text-[11px] text-slate-500 dark:text-slate-400">
                {t.botDetail.sportDiscovered}
              </div>
              <div className="text-lg font-bold text-amber-600 dark:text-amber-300 mt-1">
                {fmtInt(Number(scanSummary.poly_matches_parsed || 0))}
              </div>
              <div className="mt-1.5 flex flex-wrap gap-1.5 text-[10px]">
                {Object.entries(polyBySport).map(([sp, cnt]) => (
                  <span
                    key={sp}
                    className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/25 font-semibold uppercase"
                  >
                    {sp}: {cnt}
                  </span>
                ))}
              </div>
            </div>

            <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
              <div className="text-[11px] text-slate-500 dark:text-slate-400">
                {t.botDetail.sportSharpLines}
              </div>
              <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
                {fmtInt(Number(scanSummary.sharp_events_count || 0))}
              </div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 font-mono truncate">
                {String(scanSummary.provider_used || 'pinnacle_guest')}
              </div>
            </div>

            <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
              <div className="text-[11px] text-slate-500 dark:text-slate-400">
                {t.botDetail.sportMatched}
              </div>
              <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
                {fmtInt(Number(scanSummary.matched_events_count || 0))}
              </div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                SKIP_CROSS_BOT_OPPOSITE:{' '}
                <strong>{fmtInt(Number(bot.action_counts?.SKIP_CROSS_BOT_OPPOSITE || 0))}</strong>
              </div>
            </div>
          </div>
        </div>

        {/* Collapsible Capital Protection Card */}
        <section className="glass-card overflow-hidden">
          <button
            type="button"
            onClick={() => setSkipsExpanded((v) => !v)}
            className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="h-8 w-8 rounded-xl bg-amber-500/15 border border-amber-400/30 text-amber-600 dark:text-amber-300 flex items-center justify-center shrink-0">
                <ShieldCheck size={16} />
              </div>
              <div className="min-w-0">
                <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                  <span>{t.financials.capitalProtectionTitle}</span>
                  <span className="text-slate-400 font-normal">·</span>
                  <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                    {t.financials.filteredOutPrefix}{' '}
                    <strong className="text-slate-900 dark:text-white">
                      {fmtInt(totalSkips)}
                    </strong>{' '}
                    {t.financials.riskyMarketsSuffix}
                  </span>
                </div>
              </div>
            </div>

            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
              <span>
                {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
              </span>
              {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
            </span>
          </button>

          {skipsExpanded && (
            <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
              {skipSummary.length === 0 ? (
                <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                  {skipSummary.map((item) => (
                    <div
                      key={item.action}
                      className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                    >
                      <div className="flex items-center justify-between gap-2 text-xs">
                        <span
                          className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                            item.action
                          )}`}
                        >
                          {humanActionLabel(item.action, t)}
                        </span>
                        <span className="text-slate-700 dark:text-slate-200 font-semibold">
                          {fmtInt(item.count)}{' '}
                          <span className="text-slate-400 font-normal">
                            ({item.pct.toFixed(1)}%)
                          </span>
                        </span>
                      </div>
                      <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                        <div
                          className="h-full rounded-full bg-gradient-to-r from-amber-500 to-orange-400"
                          style={{ width: `${Math.max(2, item.pct)}%` }}
                        />
                      </div>
                      <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                        {humanSkipDescription(item.action, t)}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Sports Positions Table (Open / Closed) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.sportPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.sportPosSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {(posTab === 'open' ? openSortedPositions.length : closedResolved.rows.length) === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {posTab === 'open' ? t.table.emptyNoDeals : t.botDetail.noClosed}
          </div>
        ) : posTab === 'open' ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colSportMatch}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">
                    <button
                      type="button"
                      onClick={() =>
                        setSettlementSort((prev) => (prev === 'asc' ? 'desc' : 'asc'))
                      }
                      className="inline-flex items-center gap-1 uppercase tracking-wider font-semibold text-blue-600 dark:text-sky-300 hover:text-blue-500 focus:outline-none"
                      title={t.time.sortTooltip}
                    >
                      <span>
                        {t.time.settlementColumn} ({tzShort})
                      </span>
                      {settlementSort === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
                    </button>
                  </th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colSharpFairVsMarket}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                  <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {openSortedPositions.map((p) => (
                  <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                    <td className="py-3 px-4">
                      <div className="flex items-center gap-1.5">
                        <span className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/25 text-[10px] font-bold uppercase">
                          {p.sport || 'SPORT'}
                        </span>
                        <span className="font-semibold text-slate-900 dark:text-white">
                          {p.match_title || p.market_label}
                        </span>
                      </div>
                      {p.league && (
                        <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                          {p.league}
                        </div>
                      )}
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap">
                      <span
                        className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                          p.outcome
                        )}`}
                      >
                        {p.outcome}
                      </span>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <SettlementCell pos={p} nowMs={nowMs} />
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="text-[11px] font-semibold text-amber-600 dark:text-amber-300">
                        {p.sharp_book || 'sharp'}{' '}
                        {p.sharp_decimal_odds ? p.sharp_decimal_odds.toFixed(2) : '—'}
                      </div>
                      <div>
                        <span className="font-semibold text-blue-600 dark:text-sky-300">
                          {fmtProb(p.fair_prob ?? p.model_prob)}
                        </span>
                        <span className="text-slate-400 mx-1">vs</span>
                        <span className="text-slate-700 dark:text-slate-200">
                          {fmtProb(p.entry_vwap)}
                        </span>
                      </div>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-emerald-600 dark:text-emerald-400">
                      {p.edge_at_entry !== undefined ? `+${(p.edge_at_entry * 100).toFixed(1)}%` : '—'}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                      {fmtUsd(p.cost_usd)}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                      </div>
                      <div className={`text-[11px] font-semibold ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                        {fmtSignedUsd(p.unrealized_pnl_usd)}
                      </div>
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="font-bold text-emerald-600 dark:text-emerald-400">
                        {fmtSignedUsd(p.win_potential?.net_profit_usd)}
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {t.table.revenuePrefix} {fmtUsd(p.win_potential?.payout_usd)}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colSportMatch}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colSharpFairVsMarket}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-semibold text-slate-900 dark:text-white">
                        {p.match_title || p.market_label}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                            p.outcome
                          )}`}
                        >
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <span className="font-semibold text-blue-600 dark:text-sky-300">
                          {fmtProb(p.fair_prob ?? p.model_prob)}
                        </span>
                        <span className="text-slate-400 mx-1">vs</span>
                        <span>{fmtProb(p.entry_vwap)}</span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        {p.edge_at_entry !== undefined ? `+${(p.edge_at_entry * 100).toFixed(1)}%` : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(row.costUsd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="flex flex-col items-end gap-0.5">
                          <ClosedStatusBadge kind={row.kind} />
                          {p.closed_at && (
                            <span className="text-[10px] text-slate-400">
                              {fmtTimestamp(p.closed_at)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              <tfoot className="tabular-nums">
                <tr className="border-t border-slate-300/60 dark:border-white/15 bg-white/40 dark:bg-white/[0.04] font-semibold">
                  <td colSpan={4} className="py-3 px-4 text-slate-700 dark:text-slate-200">
                    {t.table.totalRow} ({closedResolved.rows.length})
                  </td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalCostUsd)}
                  </td>
                  <td className="py-3 px-3 text-right text-slate-400">—</td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalPayoutUsd)}
                  </td>
                  <td className="py-3 px-4 text-right whitespace-nowrap">
                    <div className={`font-bold ${pnlColorClass(closedResolved.totals.totalRealizedPnlUsd)}`}>
                      {fmtSignedUsd(closedResolved.totals.totalRealizedPnlUsd)}
                    </div>
                    <div className={`text-[10px] ${pnlColorClass(closedResolved.totals.totalRealizedPnlUsd)}`}>
                      ({fmtSignedPct(closedResolved.totals.totalRoiPct)})
                    </div>
                  </td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

/* 2D. POLY_ARB MODULE (Cross-Market Implication Pairs + NegRisk Baskets) */

const PolyArbModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const scanSummary: Record<string, any> = bot.details?.last_scan_summary || {};
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const pairsStats: ArbPairsStats = bot.details?.arb_pairs_stats || {
    total: 0,
    confirmed_active: 0,
    confirmed_total: 0,
    rejected_total: 0,
  };
  const arbPairs: ArbPairItem[] = bot.details?.arb_pairs || [];
  const arbTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [skipsExpanded, setSkipsExpanded] = useState(true);
  const [pairFilter, setPairFilter] = useState<'all' | 'confirmed' | 'rejected'>('all');

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, arbTradesLog),
    [bot.closed_positions, arbTradesLog]
  );

  const filteredPairs = useMemo(() => {
    return arbPairs.filter((p) => {
      const ok = p.strict_entailment && p.same_oracle && p.confidence >= 0.95;
      if (pairFilter === 'confirmed') return ok;
      if (pairFilter === 'rejected') return !ok;
      return true;
    });
  }, [arbPairs, pairFilter]);

  const relLabel = (rel: string): string => {
    if (rel === 'IMPLICATION_A_TO_B') return 'A ⇒ B';
    if (rel === 'IMPLICATION_B_TO_A') return 'B ⇒ A';
    if (rel === 'MUTEX') return 'MUTEX (A ⊥ B)';
    return 'NONE';
  };

  const stratBadge = (kind?: string): string => {
    const k = String(kind || '').toUpperCase();
    if (k === 'IMPLICATION_PAIR') return 'A ⇒ B';
    if (k === 'MUTEX_PAIR') return 'MUTEX';
    return 'NEGRISK';
  };

  const windowClosedCount = Number(bot.action_counts?.SKIP_WINDOW_CLOSED || 0);

  return (
    <div data-testid="poly-arb-module" className="space-y-6">
      {/* 1. Arbitrage Detectors & Vertex AI Telemetry Card */}
      <div className="glass-card p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-bold text-slate-900 dark:text-white">
            {t.botDetail.arbScanTitle}
          </h3>
          <div className="flex items-center gap-2.5 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
            {bot.details?.accounting_ok !== false && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 font-semibold text-[10px]">
                accounting_ok
              </span>
            )}
            {meta.last_scan_at && (
              <span>
                {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
              </span>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5 tabular-nums">
          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.arbNegRiskBaskets}
            </div>
            <div className="text-lg font-bold text-teal-600 dark:text-teal-300 mt-1">
              {fmtInt(Number(scanSummary.negrisk_valid_complete || 0))}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              Events: {fmtInt(Number(scanSummary.events_scanned || 0))} · NegRisk:{' '}
              {fmtInt(Number(scanSummary.negrisk_events || 0))}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.arbConfirmedPairs}
            </div>
            <div className="text-lg font-bold text-emerald-600 dark:text-emerald-400 mt-1">
              {fmtInt(pairsStats.confirmed_active)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(pairsStats.total)}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.arbPairRejected}: {fmtInt(pairsStats.rejected_total)}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.arbWindowClosed}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
              {fmtInt(windowClosedCount)}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              SKIP_WINDOW_CLOSED · 3.0s
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.arbVertexBudget}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
              {fmtInt(Number(scanSummary.vertex_calls_today ?? meta.vertex_calls_today ?? 0))}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(Number(scanSummary.vertex_daily_limit || 180))}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 font-mono truncate">
              {String(scanSummary.vertex_model || 'gemini-3-flash-preview')}
            </div>
          </div>
        </div>
      </div>

      {/* 2. Skip Funnel (SKIP_WINDOW_CLOSED, SKIP_EDGE, SKIP_LIQUIDITY, SKIP_VERTEX_REJECTED) */}
      <section className="glass-card overflow-hidden">
        <button
          type="button"
          onClick={() => setSkipsExpanded((v) => !v)}
          className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
        >
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-xl bg-teal-500/15 border border-teal-400/30 text-teal-600 dark:text-teal-300 flex items-center justify-center shrink-0">
              <ShieldCheck size={16} />
            </div>
            <div className="min-w-0">
              <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                <span>{t.financials.capitalProtectionTitle}</span>
                <span className="text-slate-400 font-normal">·</span>
                <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  {t.financials.filteredOutPrefix}{' '}
                  <strong className="text-slate-900 dark:text-white">{fmtInt(totalSkips)}</strong>{' '}
                  {t.financials.riskyMarketsSuffix}
                </span>
              </div>
            </div>
          </div>

          <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
            <span>
              {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
            </span>
            {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
          </span>
        </button>

        {skipsExpanded && (
          <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
            {skipSummary.length === 0 ? (
              <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                {skipSummary.map((item) => (
                  <div
                    key={item.action}
                    className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span
                        className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                          item.action
                        )}`}
                      >
                        {humanActionLabel(item.action, t)}
                      </span>
                      <span className="text-slate-700 dark:text-slate-200 font-semibold">
                        {fmtInt(item.count)}{' '}
                        <span className="text-slate-400 font-normal">
                          ({item.pct.toFixed(1)}%)
                        </span>
                      </span>
                    </div>
                    <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                      <div
                        className="h-full rounded-full bg-gradient-to-r from-teal-500 to-cyan-400"
                        style={{ width: `${Math.max(2, item.pct)}%` }}
                      />
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                      {humanSkipDescription(item.action, t)}
                    </p>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      {/* 3. Verified Logical Pairs Table (`arb_pairs`) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.arbPairsTitle} ({pairsStats.total})
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.arbPairsSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            {(
              [
                { key: 'all', label: `${t.table.all} (${arbPairs.length})` },
                { key: 'confirmed', label: `${t.botDetail.arbPairConfirmed} (${pairsStats.confirmed_total})` },
                { key: 'rejected', label: `${t.botDetail.arbPairRejected} (${pairsStats.rejected_total})` },
              ] as const
            ).map((opt) => (
              <button
                key={opt.key}
                type="button"
                onClick={() => setPairFilter(opt.key)}
                className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                  pairFilter === opt.key
                    ? 'bg-white dark:bg-teal-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        {filteredPairs.length === 0 ? (
          <div className="py-8 px-5 text-center text-xs text-slate-500 dark:text-slate-400">
            {t.botDetail.arbNoPairs}
          </div>
        ) : (
          <div className="overflow-x-auto max-h-[380px] overflow-y-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.arbColPair}</th>
                  <th className="py-3 px-3 whitespace-nowrap">{t.botDetail.arbColRelation}</th>
                  <th className="py-3 px-3 text-right whitespace-nowrap">{t.botDetail.arbColConfidence}</th>
                  <th className="py-3 px-4 text-right whitespace-nowrap">{t.botDetail.arbColStatus}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {filteredPairs.map((pair) => {
                  const isOk = pair.strict_entailment && pair.same_oracle && pair.confidence >= 0.95;
                  return (
                    <tr key={pair.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 max-w-[460px]">
                        <div className="font-medium text-slate-900 dark:text-slate-100 leading-snug">
                          <span className="text-[10px] font-bold text-teal-600 dark:text-teal-300 mr-1.5">A</span>
                          {pair.question_a}
                        </div>
                        <div className="text-slate-700 dark:text-slate-300 leading-snug mt-0.5">
                          <span className="text-[10px] font-bold text-sky-600 dark:text-sky-300 mr-1.5">B</span>
                          {pair.question_b}
                        </div>
                        {pair.reason && (
                          <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 line-clamp-2">
                            {pair.reason}
                          </div>
                        )}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className="inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold bg-teal-500/15 text-teal-700 dark:text-teal-300 border border-teal-400/25">
                          {relLabel(pair.relation_type)}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-800 dark:text-slate-100">
                        {(pair.confidence * 100).toFixed(0)}%
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                            isOk
                              ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                              : 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border-slate-500/25'
                          }`}
                        >
                          {isOk ? t.botDetail.arbPairConfirmed : t.botDetail.arbPairRejected}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 4. Arbitrage Positions / Legs Table (Open / Closed) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.arbPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.arbPosSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-teal-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-teal-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {(posTab === 'open' ? openSortedPositions.length : closedResolved.rows.length) === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {posTab === 'open' ? t.table.emptyNoDeals : t.botDetail.noClosed}
          </div>
        ) : posTab === 'open' ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.arbColStrategyGroup}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">
                    <button
                      type="button"
                      onClick={() =>
                        setSettlementSort((prev) => (prev === 'asc' ? 'desc' : 'asc'))
                      }
                      className="inline-flex items-center gap-1 uppercase tracking-wider font-semibold text-blue-600 dark:text-sky-300 hover:text-blue-500 focus:outline-none"
                    >
                      <span>
                        {t.time.settlementColumn} ({tzShort})
                      </span>
                      {settlementSort === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
                    </button>
                  </th>
                  <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                  <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {openSortedPositions.map((p) => (
                  <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                    <td className="py-3 px-4">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="px-1.5 py-0.5 rounded bg-teal-500/15 text-teal-700 dark:text-teal-300 border border-teal-400/25 text-[10px] font-bold">
                          {stratBadge(p.strategy_kind)}
                        </span>
                        {p.legs_total && (
                          <span className="text-[10px] font-mono text-slate-400">
                            #{(p.leg_index ?? 0) + 1}/{p.legs_total}
                          </span>
                        )}
                        <span className="font-semibold text-slate-900 dark:text-white">
                          {p.question || p.market_label}
                        </span>
                      </div>
                      {p.arb_group_id && (
                        <div className="text-[10px] font-mono text-slate-400 mt-0.5">
                          {p.arb_group_id}
                        </div>
                      )}
                    </td>
                    <td className="py-3 px-3 whitespace-nowrap">
                      <span
                        className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                          p.outcome
                        )}`}
                      >
                        {p.outcome}
                      </span>
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <SettlementCell pos={p} nowMs={nowMs} />
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div>{fmtPrice(p.entry_vwap)}</div>
                      {p.mtm_price !== undefined && (
                        <div className="text-[10px] text-slate-400">
                          → {fmtPrice(p.mtm_price)}
                        </div>
                      )}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-emerald-600 dark:text-emerald-400">
                      {p.edge_at_entry !== undefined ? `+${(p.edge_at_entry * 100).toFixed(2)}%` : '—'}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                      {fmtUsd(p.cost_usd)}
                    </td>
                    <td className="py-3 px-3 text-right whitespace-nowrap">
                      <div className="font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                      </div>
                      <div className={`text-[11px] font-semibold ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                        {fmtSignedUsd(p.unrealized_pnl_usd)}
                      </div>
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="font-bold text-emerald-600 dark:text-emerald-400">
                        {fmtSignedUsd(p.win_potential?.net_profit_usd)}
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {t.table.revenuePrefix} {fmtUsd(p.win_potential?.payout_usd)}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.arbColStrategyGroup}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colEdge}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-semibold text-slate-900 dark:text-white">
                        <span className="px-1.5 py-0.5 rounded bg-teal-500/15 text-teal-700 dark:text-teal-300 border border-teal-400/25 text-[10px] font-bold mr-1.5">
                          {stratBadge(p.strategy_kind)}
                        </span>
                        {p.question || p.market_label}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                            p.outcome
                          )}`}
                        >
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        {p.edge_at_entry !== undefined ? `+${(p.edge_at_entry * 100).toFixed(2)}%` : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(row.costUsd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="flex flex-col items-end gap-0.5">
                          <ClosedStatusBadge kind={row.kind} />
                          {p.closed_at && (
                            <span className="text-[10px] text-slate-400">
                              {fmtTimestamp(p.closed_at)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

/* 2.9 POLY_BONDS MODULE (Settlement Bonds: UMA Lag + Vertex AI Grounding) */

const PolyBondsModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const scanSummary: Record<string, any> = bot.details?.last_scan_summary || {};
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const verifStats: BondVerificationsStats = bot.details?.bond_verifications_stats || {
    total: 0,
    approved: 0,
    high_risk: 0,
    not_confirmed: 0,
  };
  const verifications: BondVerificationItem[] = bot.details?.bond_verifications || [];
  const bondsTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [skipsExpanded, setSkipsExpanded] = useState(true);
  const [verifFilter, setVerifFilter] = useState<'all' | 'confirmed' | 'dispute' | 'unconfirmed'>('all');

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, bondsTradesLog),
    [bot.closed_positions, bondsTradesLog]
  );

  const filteredVerifs = useMemo(() => {
    return verifications.filter((v) => {
      const risk = String(v.dispute_risk || '').toUpperCase();
      if (verifFilter === 'confirmed') return v.fact_confirmed && risk === 'LOW' && v.confidence >= 0.98;
      if (verifFilter === 'dispute') return risk === 'HIGH' || risk === 'MEDIUM';
      if (verifFilter === 'unconfirmed') return !v.fact_confirmed;
      return true;
    });
  }, [verifications, verifFilter]);

  const disputeSkippedCount = Number(bot.action_counts?.SKIP_DISPUTE_RISK || 0);
  const disputeStopCount = Number(bot.action_counts?.BOND_DISPUTE_STOP || 0);

  const riskBadgeClass = (risk: string): string => {
    const r = (risk || '').toUpperCase();
    if (r === 'LOW') return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30';
    if (r === 'MEDIUM') return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30';
    return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30';
  };

  const formatSourceHost = (url: string): string => {
    if (!url) return '—';
    try {
      const parsed = new URL(url);
      const host = parsed.hostname.replace(/^www\./, '');
      return host.includes('vertexaisearch') ? 'Google Grounding' : host;
    } catch {
      return 'Source';
    }
  };

  return (
    <div data-testid="poly-bonds-module" className="space-y-6">
      {/* 1. Verifier & UMA Scanner Telemetry */}
      <div className="glass-card p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-bold text-slate-900 dark:text-white">
            {t.botDetail.bondsScanTitle}
          </h3>
          <div className="flex items-center gap-2.5 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
            {bot.details?.accounting_ok !== false && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 font-semibold text-[10px]">
                accounting_ok
              </span>
            )}
            {meta.last_scan_at && (
              <span>
                {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
              </span>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5 tabular-nums">
          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.bondsPrefilterLabel}
            </div>
            <div className="text-lg font-bold text-lime-600 dark:text-lime-400 mt-1">
              {fmtInt(Number(scanSummary.prefilter_candidates || 0))}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              Markets: {fmtInt(Number(scanSummary.markets_scanned || 0))} · Book OK:{' '}
              {fmtInt(Number(scanSummary.book_passed_candidates || 0))}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.bondsVerifiedApproved}
            </div>
            <div className="text-lg font-bold text-emerald-600 dark:text-emerald-400 mt-1">
              {fmtInt(verifStats.approved)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(verifStats.total)}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.bondsFilterUnconfirmed}: {fmtInt(verifStats.not_confirmed)}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.bondsDisputeShield}
            </div>
            <div className="text-lg font-bold text-rose-600 dark:text-rose-400 mt-1">
              {fmtInt(disputeSkippedCount)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(disputeStopCount)}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              HIGH risk: {fmtInt(verifStats.high_risk)} · RECHECK_3S: {fmtInt(Number(bot.action_counts?.SKIP_WINDOW_CLOSED || 0))}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.bondsVertexBudget}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
              {fmtInt(Number(scanSummary.vertex_verifications_today ?? meta.vertex_verifications_today ?? 0))}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(Number(scanSummary.vertex_daily_limit || 150))}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 font-mono truncate">
              {String(scanSummary.vertex_model || 'gemini-3-flash-preview')} + Grounding
            </div>
          </div>
        </div>
      </div>

      {/* 2. Skip Funnel (SKIP_DISPUTE_RISK, SKIP_NOT_CONFIRMED, SKIP_NET_ROI, SKIP_WINDOW_CLOSED) */}
      <section className="glass-card overflow-hidden">
        <button
          type="button"
          onClick={() => setSkipsExpanded((v) => !v)}
          className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
        >
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-xl bg-lime-500/15 border border-lime-400/30 text-lime-600 dark:text-lime-400 flex items-center justify-center shrink-0">
              <ShieldCheck size={16} />
            </div>
            <div className="min-w-0">
              <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                <span>{t.financials.capitalProtectionTitle}</span>
                <span className="text-slate-400 font-normal">·</span>
                <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  {t.financials.filteredOutPrefix}{' '}
                  <strong className="text-slate-900 dark:text-white">{fmtInt(totalSkips)}</strong>{' '}
                  {t.financials.riskyMarketsSuffix}
                </span>
              </div>
            </div>
          </div>

          <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
            <span>
              {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
            </span>
            {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
          </span>
        </button>

        {skipsExpanded && (
          <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
            {skipSummary.length === 0 ? (
              <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                {skipSummary.map((item) => (
                  <div
                    key={item.action}
                    className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span
                        className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                          item.action
                        )}`}
                      >
                        {humanActionLabel(item.action, t)}
                      </span>
                      <span className="text-slate-700 dark:text-slate-200 font-semibold">
                        {fmtInt(item.count)}{' '}
                        <span className="text-slate-400 font-normal">
                          ({item.pct.toFixed(1)}%)
                        </span>
                      </span>
                    </div>
                    <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                      <div
                        className="h-full rounded-full bg-gradient-to-r from-lime-500 to-emerald-400"
                        style={{ width: `${Math.max(2, item.pct)}%` }}
                      />
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                      {humanSkipDescription(item.action, t)}
                    </p>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      {/* 3. Recent Vertex AI + Grounding Verifications Table (`bond_verifications`) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.bondsVerifTitle} ({verifStats.total})
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.bondsVerifSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs flex-wrap gap-0.5">
            {(
              [
                { key: 'all', label: `${t.botDetail.bondsFilterAll} (${verifications.length})` },
                { key: 'confirmed', label: `${t.botDetail.bondsFilterConfirmed} (${verifStats.approved})` },
                { key: 'dispute', label: `${t.botDetail.bondsFilterDispute} (${verifStats.high_risk})` },
                { key: 'unconfirmed', label: `${t.botDetail.bondsFilterUnconfirmed} (${verifStats.not_confirmed})` },
              ] as const
            ).map((opt) => (
              <button
                key={opt.key}
                type="button"
                onClick={() => setVerifFilter(opt.key)}
                className={`px-2.5 py-1 rounded-lg font-medium focus:outline-none ${
                  verifFilter === opt.key
                    ? 'bg-white dark:bg-lime-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        {filteredVerifs.length === 0 ? (
          <div className="py-8 px-5 text-center text-xs text-slate-500 dark:text-slate-400">
            {t.botDetail.bondsNoVerifs}
          </div>
        ) : (
          <div className="overflow-x-auto max-h-[400px] overflow-y-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.bondsColMarketOutcome}</th>
                  <th className="py-3 px-3 whitespace-nowrap">{t.botDetail.bondsColFact}</th>
                  <th className="py-3 px-3 whitespace-nowrap">{t.botDetail.bondsColDisputeRisk}</th>
                  <th className="py-3 px-3 text-right whitespace-nowrap">{t.botDetail.bondsColConfidence}</th>
                  <th className="py-3 px-4 text-right whitespace-nowrap">{t.botDetail.bondsColSource}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                {filteredVerifs.map((v) => {
                  const approved = v.fact_confirmed && String(v.dispute_risk).toUpperCase() === 'LOW' && v.confidence >= 0.98;
                  return (
                    <tr key={v.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 max-w-[440px]">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className={`inline-flex px-1.5 py-0.5 rounded text-[10px] font-bold ${outcomeBadgeClass(v.outcome)}`}>
                            {v.outcome}
                          </span>
                          {v.target_price > 0 && (
                            <span className="text-[10.5px] font-mono text-slate-500 dark:text-slate-400">
                              {fmtPrice(v.target_price)}
                            </span>
                          )}
                          <span className="font-semibold text-slate-900 dark:text-white leading-snug">
                            {v.question}
                          </span>
                        </div>
                        {v.reason && (
                          <div className="text-[10.5px] text-slate-500 dark:text-slate-400 mt-1 line-clamp-2">
                            {v.reason}
                          </div>
                        )}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                            approved
                              ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30'
                              : v.fact_confirmed
                                ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border border-sky-500/30'
                                : 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border border-slate-500/25'
                          }`}
                        >
                          {v.fact_confirmed ? `${t.botDetail.bondsFactYes} (${v.confirmed_outcome})` : t.botDetail.bondsFactNo}
                        </span>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${riskBadgeClass(v.dispute_risk)}`}>
                          {v.dispute_risk}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap tabular-nums font-semibold text-slate-800 dark:text-slate-100">
                        {(v.confidence * 100).toFixed(0)}%
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {v.source_url && v.source_url.startsWith('http') ? (
                          <a
                            href={v.source_url}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-white/50 dark:bg-white/[0.06] border border-slate-200/70 dark:border-white/10 text-blue-600 dark:text-sky-300 hover:underline text-[11px]"
                          >
                            <span>{formatSourceHost(v.source_url)}</span>
                            <ExternalLink size={10} />
                          </a>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 4. Open / Closed Bond Positions */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.bondsPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.bondsPosSubtitle}
            </p>
          </div>
          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-lime-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-lime-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {posTab === 'open' ? (
          openSortedPositions.length === 0 ? (
            <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              {t.table.emptyNoDeals}
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs tabular-nums">
                <thead>
                  <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                    <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                    <th className="py-3 px-3">{t.table.colOutcome}</th>
                    <th className="py-3 px-3 text-right">
                      <button
                        type="button"
                        onClick={() => setSettlementSort((d) => (d === 'asc' ? 'desc' : 'asc'))}
                        className="inline-flex items-center gap-1 uppercase tracking-wider hover:text-slate-800 dark:hover:text-white focus:outline-none"
                      >
                        <span>
                          {t.time.settlementColumn} ({tzShort})
                        </span>
                        {settlementSort === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
                      </button>
                    </th>
                    <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                    <th className="py-3 px-3 text-right">{t.botDetail.bondsColNetRoi}</th>
                    <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                    <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                    <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                  {openSortedPositions.map((p) => (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 max-w-[340px]">
                        <div className="font-semibold text-slate-900 dark:text-white line-clamp-2">
                          {p.market_label}
                        </div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(p.outcome)}`}>
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <SettlementCell pos={p} nowMs={nowMs} />
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">
                        {fmtPrice(p.entry_vwap)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-lime-600 dark:text-lime-400">
                        {(p as any).expected_net_roi !== undefined
                          ? `+${(Number((p as any).expected_net_roi) * 100).toFixed(2)}%`
                          : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">
                        {fmtUsd(p.cost_usd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                        </div>
                        <div className={`text-[11px] ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                          {fmtSignedUsd(p.unrealized_pnl_usd ?? 0)}
                        </div>
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        <div className="font-semibold text-emerald-700 dark:text-emerald-300">
                          {fmtSignedUsd(p.win_potential.net_profit_usd)}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400">
                          {t.table.revenuePrefix} {fmtUsd(p.win_potential.payout_usd)}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        ) : closedResolved.rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {t.botDetail.noClosed}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-medium text-slate-900 dark:text-slate-100 max-w-[340px]">
                        <div className="line-clamp-2">{p.market_label}</div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(p.outcome)}`}>
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">{fmtPrice(p.entry_vwap)}</td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">{fmtUsd(row.costUsd)}</td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <ClosedStatusBadge kind={row.kind} />
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

/* 2.10 POLY_TRACKERS MODULE (XTracker Counters + Negative Binomial Diurnal Model) */

const PolyTrackersModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t, tzShort } = useI18n();
  const meta: Record<string, string> = bot.details?.meta || {};
  const scanSummary: Record<string, any> = bot.details?.last_scan_summary || {};
  const skipSummary: SkipSummaryItem[] = bot.details?.skip_summary || [];
  const totalSkips: number = bot.details?.total_skips || 0;
  const snapshots: TrackerSnapshotItem[] = bot.details?.tracker_snapshots || [];
  const trackersTradesLog = (bot.details?.trades_log || []) as Array<Record<string, unknown>>;

  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  const [settlementSort, setSettlementSort] = useState<'asc' | 'desc'>('asc');
  const [skipsExpanded, setSkipsExpanded] = useState(true);

  const openSortedPositions = useMemo(
    () =>
      [...bot.open_positions].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      ),
    [bot.open_positions, nowMs, settlementSort]
  );

  const closedResolved = useMemo(
    () => resolveClosedPositions(bot.closed_positions, trackersTradesLog),
    [bot.closed_positions, trackersTradesLog]
  );

  const staleCount = Number(bot.action_counts?.SKIP_STALE_TRACKER || 0);
  const windowEdgeCount = Number(bot.action_counts?.SKIP_WINDOW_EDGE || 0);
  const recheckClosedCount = Number(bot.action_counts?.SKIP_WINDOW_CLOSED || 0);
  const tpCount = Number(bot.action_counts?.TRACKER_TP || 0);

  const fmtHoursRem = (h: number): string => {
    if (!Number.isFinite(h) || h < 0) return '—';
    if (h >= 48) return `${(h / 24).toFixed(1)}d`;
    return `${h.toFixed(1)}h`;
  };

  return (
    <div data-testid="poly-trackers-module" className="space-y-6">
      {/* 1. XTracker & Negative Binomial Scanner Telemetry */}
      <div className="glass-card p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-bold text-slate-900 dark:text-white">
            {t.botDetail.trackersScanTitle}
          </h3>
          <div className="flex items-center gap-2.5 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
            {bot.details?.accounting_ok !== false && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 font-semibold text-[10px]">
                accounting_ok
              </span>
            )}
            {meta.last_scan_at && (
              <span>
                {t.botDetail.lastScan}: {fmtTimestamp(meta.last_scan_at)}
              </span>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5 tabular-nums">
          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.trackersLiveEventsLabel}
            </div>
            <div className="text-lg font-bold text-pink-600 dark:text-pink-400 mt-1">
              {fmtInt(snapshots.length)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(Number(scanSummary.active_trackings || snapshots.length))}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              XTracker · HTTP 429: {fmtInt(Number(scanSummary.http_429_count ?? meta.http_429_count ?? 0))}
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.trackersStaleSkippedLabel}
            </div>
            <div className="text-lg font-bold text-amber-600 dark:text-amber-400 mt-1">
              {fmtInt(staleCount)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(windowEdgeCount)}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              Stale &gt;20m · Edge &lt;6h / &lt;30m
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.trackersRecheckTpLabel}
            </div>
            <div className="text-lg font-bold text-sky-600 dark:text-sky-400 mt-1">
              {fmtInt(recheckClosedCount)}{' '}
              <span className="text-xs font-normal text-slate-400">
                / {fmtInt(tpCount)}
              </span>
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              Event cap: {fmtInt(Number(bot.action_counts?.SKIP_EVENT_CAP || 0))} · Kelly 0.15x
            </div>
          </div>

          <div className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.botDetail.trackersModelLabel}
            </div>
            <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
              NegBin + ET
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              24h profile · Bayesian shrinkage
            </div>
          </div>
        </div>
      </div>

      {/* 2. Skip Funnel (SKIP_STALE_TRACKER, SKIP_EDGE, SKIP_WINDOW_EDGE, SKIP_EVENT_CAP, SKIP_WINDOW_CLOSED) */}
      <section className="glass-card overflow-hidden">
        <button
          type="button"
          onClick={() => setSkipsExpanded((v) => !v)}
          className="w-full px-5 py-3.5 flex items-center justify-between gap-3 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors text-left focus:outline-none"
        >
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-xl bg-pink-500/15 border border-pink-400/30 text-pink-600 dark:text-pink-400 flex items-center justify-center shrink-0">
              <Activity size={16} />
            </div>
            <div className="min-w-0">
              <div className="text-sm font-bold text-slate-900 dark:text-white flex flex-wrap items-center gap-x-1.5 tabular-nums">
                <span>{t.financials.capitalProtectionTitle}</span>
                <span className="text-slate-400 font-normal">·</span>
                <span className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  {t.financials.filteredOutPrefix}{' '}
                  <strong className="text-slate-900 dark:text-white">{fmtInt(totalSkips)}</strong>{' '}
                  {t.financials.riskyMarketsSuffix}
                </span>
              </div>
            </div>
          </div>

          <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-sky-300 shrink-0">
            <span>
              {skipsExpanded ? t.financials.collapseDetails : t.financials.expandDetails}
            </span>
            {skipsExpanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
          </span>
        </button>

        {skipsExpanded && (
          <div className="px-5 pb-5 pt-2 border-t border-slate-200/60 dark:border-white/10">
            {skipSummary.length === 0 ? (
              <p className="text-xs text-slate-500 py-3">{t.botDetail.noSkips}</p>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2 tabular-nums">
                {skipSummary.map((item) => (
                  <div
                    key={item.action}
                    className="p-3.5 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-white/75 dark:border-white/10 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span
                        className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                          item.action
                        )}`}
                      >
                        {humanActionLabel(item.action, t)}
                      </span>
                      <span className="text-slate-700 dark:text-slate-200 font-semibold">
                        {fmtInt(item.count)}{' '}
                        <span className="text-slate-400 font-normal">
                          ({item.pct.toFixed(1)}%)
                        </span>
                      </span>
                    </div>
                    <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                      <div
                        className="h-full rounded-full bg-gradient-to-r from-pink-500 to-rose-400"
                        style={{ width: `${Math.max(2, item.pct)}%` }}
                      />
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
                      {humanSkipDescription(item.action, t)}
                    </p>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      {/* 3. Compact Live Trackers Table (`tracker_snapshots`) */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.trackersTableTitle} ({snapshots.length})
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.trackersTableSubtitle}
            </p>
          </div>
        </div>

        {snapshots.length === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {t.botDetail.trackersNoSnapshots}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.trackersColEvent}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.trackersColCount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.trackersColRemaining}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.trackersColForecast}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.trackersColBestEdge}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                {snapshots.map((sn) => {
                  const edgePct = sn.best_edge !== null && sn.best_edge !== undefined ? sn.best_edge * 100 : null;
                  return (
                    <tr
                      key={sn.event_slug}
                      className="hover:bg-white/45 dark:hover:bg-white/[0.04]"
                    >
                      <td className="py-3 px-4 max-w-[360px]">
                        <div className="font-semibold text-slate-900 dark:text-slate-100 line-clamp-1">
                          {sn.event_title || sn.event_slug}
                        </div>
                        <div className="text-[10.5px] text-slate-500 dark:text-slate-400 mt-0.5 flex items-center gap-1.5">
                          <span className="px-1.5 py-0.2 rounded bg-pink-500/15 text-pink-700 dark:text-pink-300 font-semibold">
                            @{sn.tracker_key}
                          </span>
                          <span>{sn.platform}</span>
                          <span>·</span>
                          <span>k={sn.dispersion_k.toFixed(1)}</span>
                          <span>·</span>
                          <span>pace {sn.pace_multiplier.toFixed(2)}x</span>
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-bold text-slate-900 dark:text-white">
                        {fmtInt(sn.current_count)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap text-slate-700 dark:text-slate-200">
                        <div>{fmtHoursRem(sn.hours_remaining)}</div>
                        <div className="text-[10px] text-slate-400">
                          +{fmtHoursRem(sn.hours_elapsed)}
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {sn.proj_mean.toFixed(1)}{' '}
                          <span className="text-slate-400 font-normal">± {sn.proj_std.toFixed(1)}</span>
                        </div>
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {edgePct !== null ? (
                          <div>
                            <span
                              className={`font-bold ${
                                edgePct >= 6
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : edgePct > 0
                                    ? 'text-pink-600 dark:text-pink-400'
                                    : 'text-slate-500 dark:text-slate-400'
                              }`}
                            >
                              {edgePct >= 0 ? `+${edgePct.toFixed(1)}%` : `${edgePct.toFixed(1)}%`}
                            </span>
                            {sn.best_bucket_label && (
                              <div className="text-[10px] text-slate-500 dark:text-slate-400">
                                {sn.best_bucket_label} · {sn.best_side || '—'}
                              </div>
                            )}
                          </div>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 4. Open & Closed Positions */}
      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.trackersPosTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.trackersPosSubtitle}
            </p>
          </div>

          <div className="flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setPosTab('open')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'open'
                  ? 'bg-white dark:bg-pink-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.openTab} ({bot.open_positions.length})
            </button>
            <button
              type="button"
              onClick={() => setPosTab('closed')}
              className={`px-3 py-1 rounded-lg font-medium focus:outline-none ${
                posTab === 'closed'
                  ? 'bg-white dark:bg-pink-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300'
              }`}
            >
              {t.botDetail.closedTab} ({bot.closed_positions.length})
            </button>
          </div>
        </div>

        {posTab === 'open' ? (
          openSortedPositions.length === 0 ? (
            <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              {t.table.emptyNoDeals}
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs tabular-nums">
                <thead>
                  <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                    <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                    <th className="py-3 px-3">{t.table.colOutcome}</th>
                    <th className="py-3 px-3 text-right">
                      <button
                        type="button"
                        onClick={() => setSettlementSort((s) => (s === 'asc' ? 'desc' : 'asc'))}
                        className="inline-flex items-center gap-1 hover:text-slate-900 dark:hover:text-white focus:outline-none"
                      >
                        <span>
                          {t.time.settlementColumn} ({tzShort})
                        </span>
                        {settlementSort === 'asc' ? <ArrowUp size={11} /> : <ArrowDown size={11} />}
                      </button>
                    </th>
                    <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                    <th className="py-3 px-3 text-right">{t.botDetail.trackersColBucketEdge}</th>
                    <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                    <th className="py-3 px-3 text-right">{t.table.colValuation}</th>
                    <th className="py-3 px-4 text-right">{t.table.colForecast}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                  {openSortedPositions.map((p) => (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-medium text-slate-900 dark:text-slate-100 max-w-[320px]">
                        <div className="line-clamp-2">{p.market_label}</div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(p.outcome)}`}>
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <SettlementCell pos={p} nowMs={nowMs} />
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">
                        {fmtPrice(p.entry_vwap)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="font-semibold text-pink-600 dark:text-pink-400">
                          {p.bucket_label || '—'}
                        </div>
                        {p.edge_at_entry !== undefined && (
                          <div className="text-[10.5px] text-emerald-600 dark:text-emerald-400">
                            {`+${(Number(p.edge_at_entry) * 100).toFixed(1)}%`}
                          </div>
                        )}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">
                        {fmtUsd(p.cost_usd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {fmtUsd(p.mtm_value_usd ?? p.cost_usd)}
                        </div>
                        <div className={`text-[11px] ${pnlColorClass(p.unrealized_pnl_usd)}`}>
                          {fmtSignedUsd(p.unrealized_pnl_usd ?? 0)}
                        </div>
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        <div className="font-semibold text-emerald-700 dark:text-emerald-300">
                          {fmtSignedUsd(p.win_potential.net_profit_usd)}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400">
                          {t.table.revenuePrefix} {fmtUsd(p.win_potential.payout_usd)}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        ) : closedResolved.rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {t.botDetail.noClosed}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colFactPnl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-medium text-slate-900 dark:text-slate-100 max-w-[340px]">
                        <div className="line-clamp-2">{p.market_label}</div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(p.outcome)}`}>
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">{fmtPrice(p.entry_vwap)}</td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium">{fmtUsd(row.costUsd)}</td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <ClosedStatusBadge kind={row.kind} />
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

/* 2.11 POLY_MAKER MODULE (Polymarket Liquidity Rewards Shadow/Paper Simulator) */

const PolyMakerModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t } = useI18n();
  const msum = (bot.details?.maker_summary || {}) as Partial<MakerSummaryMetrics>;
  const markets: MakerMarketSlot[] = bot.details?.maker_markets || [];
  const dailyRewards: MakerDailyRewardItem[] = bot.details?.maker_daily_rewards || [];
  const openPos = bot.open_positions || [];

  const accruedToday = Number(msum.accrued_today_usd ?? 0);
  const minThreshold = Number(msum.daily_min_payout_usd ?? 1.0);
  const thresholdPct = Math.min(100, Math.round((accruedToday / Math.max(0.01, minThreshold)) * 100));
  const totalPaid = Number(msum.total_paid_rewards_usd ?? 0);
  const totalBurned = Number(msum.total_burned_rewards_usd ?? 0);
  const adversePnl = Number(msum.total_adverse_pnl_usd ?? 0);
  const mergePnl = Number(msum.total_merge_pnl_usd ?? 0);
  const cbHits = Number(msum.circuit_breaker_hits ?? 0);
  const estDaily = Number(msum.est_daily_usd ?? 0);
  const estMonthlyPct = Number(msum.est_monthly_pct ?? 0);
  const wsConnected = Boolean(msum.ws_connected);

  const statusBadge = (st: string) => {
    const u = (st || '').toUpperCase();
    if (u === 'QUOTING') {
      return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30';
    }
    if (u === 'UNLOADING') {
      return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30';
    }
    if (u === 'COOLDOWN') {
      return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30';
    }
    return 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border border-slate-500/30';
  };

  return (
    <div data-testid="poly-maker-module" className="space-y-6">
      {/* 1. Maker Rewards KPI Cards */}
      <section className="glass-card p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-xl bg-cyan-500/15 text-cyan-500 border border-cyan-500/25 flex items-center justify-center">
              <Layers className="w-4 h-4" />
            </div>
            <div>
              <h3 className="text-sm font-bold text-slate-900 dark:text-white">{t.botDetail.makerTitle}</h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">{t.botDetail.makerSubtitle}</p>
            </div>
          </div>
          <div className="flex items-center gap-2 text-xs">
            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full font-semibold ${
                wsConnected
                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30'
                  : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30'
              }`}
            >
              <span className={`w-1.5 h-1.5 rounded-full ${wsConnected ? 'bg-emerald-500 animate-pulse' : 'bg-amber-500'}`} />
              WS L2 {wsConnected ? 'LIVE' : 'REST'}
            </span>
            <span className="px-2.5 py-1 rounded-full font-semibold bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30">
              {fmtInt(msum.quoting_slots ?? 0)}/{fmtInt(msum.active_slots ?? markets.length)} QUOTING
            </span>
          </div>
        </div>

        <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3 tabular-nums">
          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerAccruedTodayLabel}</div>
            <div className="text-base font-bold mt-1 text-cyan-600 dark:text-cyan-400">
              ${accruedToday.toFixed(4)}
            </div>
            <div className="mt-1.5 h-1.5 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
              <div
                className={`h-full rounded-full ${accruedToday >= minThreshold ? 'bg-emerald-500' : 'bg-cyan-500'}`}
                style={{ width: `${thresholdPct}%` }}
              />
            </div>
            <div className="text-[10px] text-slate-500 mt-1">
              {thresholdPct}% / ${minThreshold.toFixed(2)}
            </div>
          </div>

          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerTotalPaidLabel}</div>
            <div className="text-base font-bold mt-1 text-emerald-600 dark:text-emerald-400">
              {fmtUsd(totalPaid)}
            </div>
            {totalBurned > 0 && (
              <div className="text-[10px] text-amber-600 dark:text-amber-400 mt-1">
                burned: ${totalBurned.toFixed(2)}
              </div>
            )}
          </div>

          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerAdversePnlLabel}</div>
            <div className={`text-base font-bold mt-1 ${pnlColorClass(adversePnl)}`}>
              {fmtSignedUsd(adversePnl)}
            </div>
          </div>

          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerMergePnlLabel}</div>
            <div className={`text-base font-bold mt-1 ${pnlColorClass(mergePnl)}`}>
              {fmtSignedUsd(mergePnl)}
            </div>
          </div>

          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerCircuitBreakerLabel}</div>
            <div className={`text-base font-bold mt-1 ${cbHits > 0 ? 'text-rose-500' : 'text-slate-800 dark:text-slate-200'}`}>
              {fmtInt(cbHits)}
            </div>
          </div>

          <div className="rounded-xl p-3.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">{t.botDetail.makerEstYieldLabel}</div>
            <div className="text-base font-bold mt-1 text-cyan-600 dark:text-cyan-400">
              {fmtUsd(estDaily)}/d
            </div>
            <div className="text-[10px] text-slate-500 mt-1">~{estMonthlyPct.toFixed(2)}%/mo</div>
          </div>
        </div>
      </section>

      {/* 2. Compact 5 Active Markets Table */}
      <section className="glass-card overflow-hidden">
        <div className="px-5 py-4 border-b border-slate-200/80 dark:border-slate-800">
          <h3 className="text-sm font-bold text-slate-900 dark:text-white">{t.botDetail.makerMarketsTitle}</h3>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{t.botDetail.makerMarketsSubtitle}</p>
        </div>

        {markets.length === 0 ? (
          <div className="p-6 text-center text-xs text-slate-500 dark:text-slate-400">{t.botDetail.makerNoMarkets}</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/80 dark:border-slate-800 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-slate-50/70 dark:bg-slate-900/40">
                  <th className="py-2.5 px-4 text-left">{t.botDetail.makerColMarket}</th>
                  <th className="py-2.5 px-3 text-left">{t.botDetail.makerColTier}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColMid}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColQuotes}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColInventory}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColEstDay}</th>
                  <th className="py-2.5 px-4 text-right">{t.botDetail.makerColStatus}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/60 dark:divide-slate-800/70">
                {markets.map((m) => {
                  const invTotalCost = (m.inv_yes_cost_usd || 0) + (m.inv_no_cost_usd || 0);
                  const yesAskEquiv = m.our_no_bid > 0 ? Math.max(0, 1 - m.our_no_bid) : 0;
                  return (
                    <tr key={m.condition_id} className="hover:bg-slate-50/70 dark:hover:bg-slate-800/30">
                      <td className="py-3 px-4 max-w-[300px]">
                        <div className="font-semibold text-slate-900 dark:text-white line-clamp-1">{m.question}</div>
                        <div className="text-[10.5px] text-slate-500 dark:text-slate-400 mt-0.5">
                          v={(m.rewards_max_spread * 100).toFixed(1)}c · pool {fmtUsd(m.daily_pool_usd)}/d · comp {fmtUsd(m.comp_usd_in_zone)} · 72h max {(m.max_1h_jump_72h * 100).toFixed(1)}c
                        </div>
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`px-2 py-0.5 rounded-md text-[10.5px] font-bold ${
                            m.tier === 'TIER_A'
                              ? 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30'
                              : 'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border border-indigo-500/30'
                          }`}
                        >
                          {m.tier === 'TIER_A' ? 'Tier-A' : 'Tier-B'}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold">
                        {fmtPrice(m.midpoint)}
                        <div className="text-[10px] text-slate-500 font-normal">
                          spr {(m.spread_usd * 100).toFixed(1)}c
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {m.our_yes_bid > 0 ? fmtPrice(m.our_yes_bid) : '—'} / {yesAskEquiv > 0 ? fmtPrice(yesAskEquiv) : '—'}
                        </div>
                        <div className="text-[10px] text-slate-500">
                          {fmtInt(m.our_yes_shares)}/{fmtInt(m.our_no_shares)} sh (min {fmtInt(m.rewards_min_size)})
                        </div>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        {invTotalCost > 0.01 ? (
                          <div>
                            <div className="font-semibold text-amber-600 dark:text-amber-400">{fmtUsd(invTotalCost)}</div>
                            <div className="text-[10px] text-slate-500">
                              Y:{m.inv_yes_shares.toFixed(0)} · N:{m.inv_no_shares.toFixed(0)}
                            </div>
                          </div>
                        ) : (
                          <span className="text-slate-400">$0.00</span>
                        )}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-bold text-cyan-600 dark:text-cyan-400">
                        {fmtUsd(m.est_daily_reward_usd)}/d
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap">
                        <span className={`px-2 py-0.5 rounded-md text-[10.5px] font-bold ${statusBadge(m.status)}`}>
                          {m.status}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 3. Daily Reward Settlement Log (`maker_daily_rewards`) */}
      <section className="glass-card overflow-hidden">
        <div className="px-5 py-4 border-b border-slate-200/80 dark:border-slate-800">
          <h3 className="text-sm font-bold text-slate-900 dark:text-white">{t.botDetail.makerDailyTitle}</h3>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{t.botDetail.makerDailySubtitle}</p>
        </div>

        {dailyRewards.length === 0 ? (
          <div className="p-6 text-center text-xs text-slate-500 dark:text-slate-400">{t.botDetail.makerNoDaily}</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/80 dark:border-slate-800 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-slate-50/70 dark:bg-slate-900/40">
                  <th className="py-2.5 px-4 text-left">{t.botDetail.makerColDate}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColAccrued}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColPaidBurned}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColAdverseMerge}</th>
                  <th className="py-2.5 px-3 text-right">{t.botDetail.makerColCbHits}</th>
                  <th className="py-2.5 px-4 text-right">{t.botDetail.makerColStatus}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/60 dark:divide-slate-800/70">
                {dailyRewards.slice(0, 14).map((dr) => (
                  <tr key={dr.utc_date} className="hover:bg-slate-50/70 dark:hover:bg-slate-800/30">
                    <td className="py-2.5 px-4 font-semibold text-slate-900 dark:text-white">
                      {dr.utc_date}
                      <span className="ml-2 text-[10px] font-normal text-slate-500">
                        ({fmtInt(dr.ticks_quoting)}/{fmtInt(dr.ticks_total)} ticks)
                      </span>
                    </td>
                    <td className="py-2.5 px-3 text-right font-semibold text-cyan-600 dark:text-cyan-400">
                      ${dr.accrued_usd.toFixed(4)}
                    </td>
                    <td className="py-2.5 px-3 text-right">
                      {dr.status === 'PAID' ? (
                        <span className="font-bold text-emerald-600 dark:text-emerald-400">{fmtUsd(dr.paid_usd)}</span>
                      ) : dr.status === 'BURNED' ? (
                        <span className="font-semibold text-amber-600 dark:text-amber-400">
                          -$0 ({dr.burned_usd.toFixed(2)} burned)
                        </span>
                      ) : (
                        <span className="text-slate-400">—</span>
                      )}
                    </td>
                    <td className="py-2.5 px-3 text-right">
                      <span className={pnlColorClass(dr.adverse_pnl_usd)}>{fmtSignedUsd(dr.adverse_pnl_usd)}</span>
                      <span className="mx-1 text-slate-400">/</span>
                      <span className={pnlColorClass(dr.merge_pnl_usd)}>{fmtSignedUsd(dr.merge_pnl_usd)}</span>
                    </td>
                    <td className="py-2.5 px-3 text-right font-semibold">{fmtInt(dr.circuit_breaker_hits)}</td>
                    <td className="py-2.5 px-4 text-right">
                      <span
                        className={`px-2 py-0.5 rounded-md text-[10.5px] font-bold ${
                          dr.status === 'PAID'
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30'
                            : dr.status === 'BURNED'
                              ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30'
                              : 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30'
                        }`}
                      >
                        {dr.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {openPos.length > 0 && (
        <section className="glass-card p-5 space-y-3">
          <div className="text-sm font-bold text-slate-900 dark:text-white">
            {t.botDetail.makerColInventory} ({fmtInt(openPos.length)})
          </div>
          <div className="space-y-2 text-xs">
            {openPos.map((p) => (
              <div
                key={`${p.id}-${nowMs > 0 ? 'open' : 'o'}`}
                className="flex items-center justify-between gap-3 rounded-xl px-3.5 py-2.5 bg-slate-50 dark:bg-slate-900/50 border border-slate-200/70 dark:border-slate-800"
              >
                <div className="min-w-0">
                  <div className="font-semibold text-slate-900 dark:text-white truncate">{p.market_label}</div>
                  <div className="text-[11px] text-slate-500">
                    {p.outcome} · {p.shares.toFixed(1)} sh @ {fmtPrice(p.entry_vwap)}
                  </div>
                </div>
                <div className="text-right font-semibold whitespace-nowrap">{fmtUsd(p.cost_usd)}</div>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
};

/* 3. POLY_NEWS MODULE */

const PolyNewsModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const { t } = useI18n();
  const vertex: VertexAISummary | undefined = bot.details?.vertex_ai;
  const feeds: RssFeedItem[] = bot.details?.rss_feeds || [];
  const signals: NewsSignalItem[] = bot.details?.signals_log || [];

  const [actionFilter, setActionFilter] = useState<string>('all');
  const [search, setSearch] = useState('');
  const [showAllFeeds, setShowAllFeeds] = useState(false);
  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');

  const filteredSignals = useMemo(() => {
    const q = search.trim().toLowerCase();
    return signals.filter((s) => {
      if (actionFilter === 'SKEPTIC') {
        if (!s.skeptic_note_ru) return false;
      } else if (actionFilter !== 'all' && s.action !== actionFilter) {
        return false;
      }
      if (!q) return true;
      return (
        (s.news_title || '').toLowerCase().includes(q) ||
        (s.question || '').toLowerCase().includes(q) ||
        (s.news_source || '').toLowerCase().includes(q) ||
        (s.summary_ru || '').toLowerCase().includes(q) ||
        (s.skeptic_note_ru || '').toLowerCase().includes(q)
      );
    });
  }, [signals, actionFilter, search]);

  const activeFeeds = feeds.filter((f) => f.articles_count > 0);
  const visibleFeeds = showAllFeeds ? feeds : feeds.slice(0, 10);

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5">
        <div className="xl:col-span-6 glass-card p-5">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center gap-2">
              <div className="h-8 w-8 rounded-lg bg-fuchsia-500/15 border border-fuchsia-400/30 text-fuchsia-600 dark:text-fuchsia-300 flex items-center justify-center">
                <Sparkles size={16} />
              </div>
              <div>
                <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                  {t.botDetail.vertexTitle}
                </h3>
                <p className="text-[11px] font-mono text-slate-500 dark:text-slate-400">
                  {vertex?.stage1_model || 'gemini-3-flash-preview'}
                </p>
              </div>
            </div>
            <span className="tabular-nums text-xs font-semibold px-2.5 py-1 rounded-lg bg-fuchsia-500/15 text-fuchsia-700 dark:text-fuchsia-300 border border-fuchsia-400/30">
              {vertex?.today.calls ?? 0} / {vertex?.daily_limit ?? 200}
            </span>
          </div>

          <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden mb-4">
            <div
              className="h-full rounded-full bg-[#3b82f6]"
              style={{ width: `${Math.max(2, Math.min(100, vertex?.today.quota_pct ?? 0))}%` }}
            />
          </div>

          <div className="grid grid-cols-2 gap-3 text-xs tabular-nums">
            <div className="p-3 rounded-xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-fuchsia-600 dark:text-fuchsia-300">
                {t.botDetail.todayLabel} ({vertex?.today.day_key})
              </div>
              <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
                ${(vertex?.today.cost_usd ?? 0).toFixed(4)}
              </div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 space-y-0.5">
                <div>
                  {t.botDetail.callsLabel}: <strong>{fmtInt(vertex?.today.calls)}</strong>
                </div>
                <div>
                  {t.botDetail.tokensLabel}: {fmtInt(vertex?.today.tokens_in)} /{' '}
                  {fmtInt(vertex?.today.tokens_out)}
                </div>
                <div>
                  {t.botDetail.articlesScanned}:{' '}
                  <strong>{fmtInt(vertex?.today.articles_scanned)}</strong>
                </div>
              </div>
            </div>

            <div className="p-3 rounded-xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                {t.botDetail.allTimeLabel}
              </div>
              <div className="text-lg font-bold text-slate-900 dark:text-white mt-1">
                ${(vertex?.all_time.cost_usd ?? 0).toFixed(4)}
              </div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 space-y-0.5">
                <div>
                  {t.botDetail.signalsLabel}:{' '}
                  <strong>{fmtInt(vertex?.all_time.signals_total)}</strong> ({t.botDetail.skepticShort}:{' '}
                  {vertex?.all_time.skeptic_checks ?? 0})
                </div>
                <div>
                  {t.botDetail.tokensLabel}: {fmtInt(vertex?.all_time.tokens_in)} /{' '}
                  {fmtInt(vertex?.all_time.tokens_out)}
                </div>
                <div>
                  {t.botDetail.articlesTotal}:{' '}
                  <strong>{fmtInt(vertex?.all_time.articles_seen_total)}</strong>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div className="xl:col-span-6 glass-card p-5 flex flex-col justify-between">
          <div>
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-2">
                <div className="h-8 w-8 rounded-lg bg-sky-500/15 border border-sky-400/30 text-sky-600 dark:text-sky-400 flex items-center justify-center">
                  <Rss size={16} />
                </div>
                <div>
                  <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                    {t.botDetail.rssTitle} ({activeFeeds.length} / {feeds.length})
                  </h3>
                  <p className="text-[11px] text-slate-500 dark:text-slate-400">
                    {t.botDetail.rssSubtitle}
                  </p>
                </div>
              </div>
              {feeds.length > 10 && (
                <button
                  type="button"
                  onClick={() => setShowAllFeeds((v) => !v)}
                  className="text-xs font-medium text-blue-600 dark:text-sky-400 hover:underline"
                >
                  {showAllFeeds ? t.botDetail.collapse : `${t.botDetail.showAll} (${feeds.length})`}
                </button>
              )}
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-[220px] overflow-y-auto pr-1">
              {visibleFeeds.map((f) => (
                <div
                  key={f.id}
                  className="px-3 py-2 rounded-xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10 flex items-center justify-between gap-2 text-xs"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span
                        className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                          f.articles_count > 0 ? 'bg-emerald-400' : 'bg-slate-400'
                        }`}
                      />
                      <span className="font-medium text-slate-800 dark:text-slate-100 truncate">
                        {f.name}
                      </span>
                      <span className="text-[10px] px-1 rounded bg-slate-200/70 dark:bg-white/10 text-slate-500 dark:text-slate-300">
                        T{f.tier}
                      </span>
                    </div>
                    <div className="text-[10px] text-slate-400 mt-0.5 truncate">
                      {f.last_seen
                        ? `${t.botDetail.lastSeen}: ${fmtTimestamp(f.last_seen)}`
                        : t.botDetail.noArticles}
                    </div>
                  </div>
                  <span className="tabular-nums text-xs font-semibold text-slate-700 dark:text-slate-200 shrink-0">
                    {f.articles_count}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10 flex flex-col lg:flex-row lg:items-center justify-between gap-3">
          <div>
            <h3 className="text-base font-bold text-slate-900 dark:text-white">
              {t.botDetail.newsFeedTitle} ({filteredSignals.length})
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {t.botDetail.newsFeedSubtitle}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
              {[
                { key: 'all', label: t.table.all },
                { key: 'BUY', label: t.actions.buy },
                { key: 'SKEPTIC', label: t.botDetail.filterWithSkeptic },
                { key: 'SKIP_HORIZON', label: t.actions.skipHorizon },
                { key: 'SKIP_SKEPTIC', label: t.actions.skipSkeptic },
                { key: 'SKIP_EDGE', label: t.actions.skipEdge },
                { key: 'SKIP_LLM_FILTER', label: t.actions.skipLlm },
              ].map((opt) => (
                <button
                  key={opt.key}
                  type="button"
                  onClick={() => setActionFilter(opt.key)}
                  className={`px-2.5 py-1 rounded-lg font-medium transition-all focus:outline-none ${
                    actionFilter === opt.key
                      ? 'bg-white dark:bg-fuchsia-600 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="relative">
              <Search
                size={14}
                className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400"
              />
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t.botDetail.newsSearch}
                className="glass-input w-52 pl-8 pr-3 py-1.5 rounded-xl text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500"
              />
            </div>
          </div>
        </div>

        <div className="divide-y divide-slate-200/50 dark:divide-white/[0.08]">
          {filteredSignals.length === 0 ? (
            <div className="py-12 text-center text-sm text-slate-500 dark:text-slate-400">
              {t.botDetail.noSignals}
            </div>
          ) : (
            filteredSignals.slice(0, 60).map((sig) => (
              <article
                key={sig.id}
                className="p-5 hover:bg-white/40 dark:hover:bg-white/[0.03] transition-colors space-y-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                        sig.action
                      )}`}
                    >
                      {humanActionLabel(sig.action, t)}
                    </span>
                    {sig.event_type && (
                      <span className="px-2 py-0.5 rounded-md text-[11px] font-medium bg-slate-100/80 dark:bg-white/10 text-slate-600 dark:text-slate-300 border border-slate-200/80 dark:border-white/10">
                        {sig.event_type}
                      </span>
                    )}
                    {sig.side && sig.side !== 'NONE' && (
                      <span
                        className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                          sig.side
                        )}`}
                      >
                        {sig.side}
                      </span>
                    )}
                    <span className="text-slate-500 dark:text-slate-400 font-medium">
                      {sig.news_source || 'RSS'}
                    </span>
                  </div>

                  <div className="tabular-nums text-[11px] text-slate-400 flex items-center gap-3">
                    <span>{fmtTimestamp(sig.timestamp)}</span>
                    <span>
                      {fmtInt(sig.tokens_in + sig.tokens_out)} tok · $
                      {(sig.est_cost_usd || 0).toFixed(4)}
                    </span>
                    {sig.latency_ms > 0 && <span>{(sig.latency_ms / 1000).toFixed(1)}s</span>}
                  </div>
                </div>

                <div>
                  {sig.news_url ? (
                    <a
                      href={sig.news_url}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1.5 text-sm font-semibold text-slate-900 dark:text-white hover:text-blue-600 dark:hover:text-sky-400 transition-colors"
                    >
                      <span>{sig.news_title || '—'}</span>
                      <ExternalLink size={13} className="shrink-0 opacity-70" />
                    </a>
                  ) : (
                    <div className="text-sm font-semibold text-slate-900 dark:text-white">
                      {sig.news_title || '—'}
                    </div>
                  )}
                  <div className="text-xs text-blue-600 dark:text-sky-300 font-medium mt-0.5">
                    {t.botDetail.marketPrefix}: {sig.question}
                  </div>
                </div>

                <div className="p-3 rounded-xl bg-white/50 dark:bg-white/[0.045] border border-white/75 dark:border-white/10 text-xs space-y-1.5">
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                    <span className="font-semibold text-slate-700 dark:text-slate-200">
                      Stage 1:
                    </span>
                    <span>
                      {t.botDetail.stage1Prob}: <strong>{fmtProb(sig.stage1_prob)}</strong>
                    </span>
                    <span>
                      {t.botDetail.stage1Conf}: <strong>{fmtProb(sig.stage1_confidence)}</strong>
                    </span>
                    <span>
                      {t.botDetail.marketPrice}: <strong>{fmtProb(sig.market_vwap)}</strong>
                    </span>
                    {sig.net_edge !== null && (
                      <span className={pnlColorClass(sig.net_edge)}>
                        Edge: <strong>{fmtSignedPct(sig.net_edge * 100)}</strong>
                      </span>
                    )}
                  </div>
                  {sig.summary_ru && (
                    <p className="text-slate-700 dark:text-slate-200 leading-relaxed">
                      {sig.summary_ru}
                    </p>
                  )}
                </div>

                {sig.skeptic_note_ru && (
                  <div className="p-3.5 rounded-xl bg-fuchsia-500/10 border border-fuchsia-400/30 text-xs space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-1.5 font-semibold text-fuchsia-700 dark:text-fuchsia-300">
                        <ShieldAlert size={14} /> {t.botDetail.skepticTitle}
                      </span>
                      {sig.adjusted_prob !== null && (
                        <span className="tabular-nums text-[11px] font-semibold px-2 py-0.5 rounded-md bg-fuchsia-500/15 text-fuchsia-700 dark:text-fuchsia-200">
                          {t.botDetail.adjustedProb}: {fmtProb(sig.adjusted_prob)}
                        </span>
                      )}
                    </div>

                    <p className="text-slate-700 dark:text-slate-200 leading-relaxed">
                      {sig.skeptic_note_ru}
                    </p>

                    {sig.risk_flags?.length > 0 && (
                      <div className="flex flex-wrap gap-1.5">
                        {sig.risk_flags.map((flag) => (
                          <span
                            key={flag}
                            className="px-2 py-0.5 rounded-md text-[10px] font-mono bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/30"
                          >
                            {flag}
                          </span>
                        ))}
                      </div>
                    )}

                    {sig.grounding_urls?.length > 0 && (
                      <div className="pt-1 flex flex-wrap items-center gap-2 text-[11px]">
                        <span className="text-slate-500 dark:text-slate-400">
                          {t.botDetail.sourcesLabel}:
                        </span>
                        {sig.grounding_urls.slice(0, 5).map((u, idx) => {
                          let host = `#${idx + 1}`;
                          try {
                            const parsed = new URL(u);
                            host = parsed.hostname.replace(/^www\./, '');
                            if (host.includes('vertexaisearch')) host = `Grounding #${idx + 1}`;
                          } catch {
                            // keep default
                          }
                          return (
                            <a
                              key={`${sig.id}-g-${idx}`}
                              href={u}
                              target="_blank"
                              rel="noreferrer"
                              className="glass-control inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-blue-600 dark:text-sky-300 hover:underline"
                            >
                              {host} <ExternalLink size={10} />
                            </a>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}
              </article>
            ))
          )}
        </div>
      </section>

      <PositionsSwitcher
        openPositions={bot.open_positions}
        closedPositions={bot.closed_positions}
        tradesLog={(bot.details?.trades_log as Array<Record<string, unknown>> | undefined)}
        nowMs={nowMs}
        tab={posTab}
        onTabChange={setPosTab}
      />
    </div>
  );
};

/* 4. GENERIC FUTURE BOT MODULE */

const GenericBotModule: React.FC<{ bot: BotData; nowMs: number }> = ({ bot, nowMs }) => {
  const [posTab, setPosTab] = useState<'open' | 'closed'>('open');
  return (
    <div className="space-y-6">
      <PositionsSwitcher
        openPositions={bot.open_positions}
        closedPositions={bot.closed_positions}
        tradesLog={(bot.details?.trades_log as Array<Record<string, unknown>> | undefined)}
        nowMs={nowMs}
        tab={posTab}
        onTabChange={setPosTab}
      />
    </div>
  );
};

/* Shared Open / Closed Switcher */

const PositionsSwitcher: React.FC<{
  openPositions: PositionItem[];
  closedPositions: PositionItem[];
  tradesLog?: Array<Record<string, unknown>>;
  nowMs: number;
  tab: 'open' | 'closed';
  onTabChange: (t: 'open' | 'closed') => void;
}> = ({ openPositions, closedPositions, tradesLog, nowMs, tab, onTabChange }) => {
  const { t } = useI18n();
  const closedResolved = useMemo(
    () => resolveClosedPositions(closedPositions, tradesLog),
    [closedPositions, tradesLog]
  );

  if (tab === 'open') {
    return (
      <div className="space-y-2">
        <div className="flex justify-end">
          <div className="inline-flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => onTabChange('open')}
              className="px-3 py-1 rounded-lg font-medium bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm"
            >
              {t.botDetail.openTab} ({openPositions.length})
            </button>
            <button
              type="button"
              onClick={() => onTabChange('closed')}
              className="px-3 py-1 rounded-lg font-medium text-slate-600 dark:text-slate-300"
            >
              {t.botDetail.closedTab} ({closedPositions.length})
            </button>
          </div>
        </div>
        <OpenPositionsTable
          positions={openPositions}
          nowMs={nowMs}
          showBotFilter={false}
          title={t.table.openDealsTitle}
        />
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <div className="flex justify-end">
        <div className="inline-flex items-center p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
          <button
            type="button"
            onClick={() => onTabChange('open')}
            className="px-3 py-1 rounded-lg font-medium text-slate-600 dark:text-slate-300"
          >
            {t.botDetail.openTab} ({openPositions.length})
          </button>
          <button
            type="button"
            onClick={() => onTabChange('closed')}
            className="px-3 py-1 rounded-lg font-medium bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm"
          >
            {t.botDetail.closedTab} ({closedPositions.length})
          </button>
        </div>
      </div>

      <section className="glass-card overflow-hidden">
        <div className="p-5 border-b border-slate-200/60 dark:border-white/10">
          <h3 className="text-base font-bold text-slate-900 dark:text-white">
            {t.botDetail.closedTitle} ({closedResolved.rows.length})
          </h3>
        </div>
        {closedResolved.rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
            {t.botDetail.noClosed}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs tabular-nums">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-3 px-4">{t.botDetail.colMarket}</th>
                  <th className="py-3 px-3">{t.table.colOutcome}</th>
                  <th className="py-3 px-3 text-right">{t.table.colPrice}</th>
                  <th className="py-3 px-3 text-right">{t.table.colAmount}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colStatus}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colPayout}</th>
                  <th className="py-3 px-3 text-right">{t.botDetail.colFactPnl}</th>
                  <th className="py-3 px-4 text-right">{t.botDetail.colClosedAt}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
                {closedResolved.rows.map((row) => {
                  const p = row.position;
                  return (
                    <tr key={p.id} className="hover:bg-white/45 dark:hover:bg-white/[0.04]">
                      <td className="py-3 px-4 font-medium text-slate-900 dark:text-slate-100">
                        {p.market_label}
                      </td>
                      <td className="py-3 px-3 whitespace-nowrap">
                        <span
                          className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(
                            p.outcome
                          )}`}
                        >
                          {p.outcome}
                        </span>
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        {fmtPrice(p.entry_vwap)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                        {fmtUsd(row.costUsd)}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        <ClosedStatusBadge kind={row.kind} />
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap font-semibold text-slate-900 dark:text-white">
                        {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </td>
                      <td className="py-3 px-3 text-right whitespace-nowrap">
                        {row.realizedPnlUsd !== null ? (
                          <>
                            <div className={`font-bold ${pnlColorClass(row.realizedPnlUsd)}`}>
                              {fmtSignedUsd(row.realizedPnlUsd)}
                            </div>
                            {row.roiPct !== null && (
                              <div className={`text-[10px] ${pnlColorClass(row.realizedPnlUsd)}`}>
                                ({fmtSignedPct(row.roiPct)})
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-slate-400">—</span>
                        )}
                      </td>
                      <td className="py-3 px-4 text-right whitespace-nowrap text-slate-500">
                        {fmtTimestamp(p.closed_at)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              <tfoot>
                <tr className="border-t border-slate-300/60 dark:border-white/15 bg-white/40 dark:bg-white/[0.04] font-semibold">
                  <td colSpan={3} className="py-3 px-4 text-slate-700 dark:text-slate-200">
                    {t.table.totalRow} ({closedResolved.rows.length})
                  </td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalCostUsd)}
                  </td>
                  <td className="py-3 px-3 text-right text-slate-400">—</td>
                  <td className="py-3 px-3 text-right whitespace-nowrap text-slate-900 dark:text-white">
                    {fmtUsd(closedResolved.totals.totalPayoutUsd)}
                  </td>
                  <td className="py-3 px-3 text-right whitespace-nowrap">
                    <div
                      className={`font-bold ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      {fmtSignedUsd(closedResolved.totals.totalRealizedPnlUsd)}
                    </div>
                    <div
                      className={`text-[10px] ${pnlColorClass(
                        closedResolved.totals.totalRealizedPnlUsd
                      )}`}
                    >
                      ({fmtSignedPct(closedResolved.totals.totalRoiPct)})
                    </div>
                  </td>
                  <td className="py-3 px-4 text-right text-slate-400">—</td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};
