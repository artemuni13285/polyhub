import React, { useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowLeftRight,
  ChevronRight,
  Clock,
  Sparkles,
  Wallet,
} from 'lucide-react';
import { BotIcon } from '../components/BotIcon';
import { useI18n } from '../i18n';
import type { ContourEnv, DashboardSnapshot } from '../types';
import {
  buildPeriodActivitySeries,
  buildPortfolioProfitWindow,
  type ChartPeriod,
} from '../utils/charts';
import {
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  outcomeBadgeClass,
} from '../utils/format';
import {
  collectRecentClosedPositions,
  comparePositionsBySettlement,
  filterPositionsByFeedTab,
  fmtClosedFeedTime,
  fmtCountdown,
  fmtWinChancePct,
  getClosedFeedPayoutBox,
  getClosedFeedStatusMeta,
  getEntryWinChancePct,
  getLivePhase,
  getOpenFeedPayoutBox,
  getPositionMtmPnl,
  getPositionWinChancePct,
  getSecondsToEnd,
  isSettlementDelayed,
  payoutBoxClasses,
  RECENT_CLOSED_FEED_LIMIT,
  resolveOutcomeHint,
  winChanceColorClass,
  type FeedFilter,
} from '../utils/settlement';
import {
  buildScopedChartSnapshot,
  getLiveScope,
  isMicroLiveBot,
} from '../utils/liveScope';
import { MobileDynamicsChart } from './MobileDynamicsChart';
import { getMobileStrings } from './mobileI18n';

interface MobilePortfolioScreenProps {
  snapshot: DashboardSnapshot;
  theme: 'dark' | 'light';
  activeEnv: ContourEnv;
  countdownNowMs: number;
  onSelectBot: (botId: string) => void;
  onOpenDeals: (initialFilter?: 'open' | 'settling' | 'closed' | 'upcoming') => void;
  onOpenWallet: () => void;
  onOpenAssistant: () => void;
}

function fmtShortCash(val: number): string {
  const abs = Math.abs(val);
  return fmtUsd(val, abs > 0 && abs < 10 ? 2 : 0);
}

export const MobilePortfolioScreen: React.FC<MobilePortfolioScreenProps> = ({
  snapshot,
  theme,
  activeEnv,
  countdownNowMs,
  onSelectBot,
  onOpenDeals,
  onOpenWallet,
  onOpenAssistant,
}) => {
  const { lang, locale, timezone, t, formatDeals, botName } = useI18n();
  const ms = getMobileStrings(lang);

  const [chartPeriod, setChartPeriod] = useState<ChartPeriod>('24h');
  const [feedTab, setFeedTab] = useState<FeedFilter>('open');
  const [includeDryRunUpcoming, setIncludeDryRunUpcoming] = useState<boolean>(false);
  const { summary, bots, open_positions } = snapshot;

  const liveScope = useMemo(() => getLiveScope(activeEnv, bots), [activeEnv, bots]);
  const { isLive, hasMixedLive, scopedBots, scopedBotIds } = liveScope;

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
  const visibleUpcomingSource =
    hasMixedLive && !includeDryRunUpcoming ? realOpenPositions : open_positions;

  // Exact same cent-reconciled capital math as Desktop OverviewScreen (strictly MICRO_LIVE in hybrid Live)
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

  const currentMtmEquityUsd = useMemo(() => {
    if (scopedBots.length > 0) {
      return Number(
        scopedBots.reduce((sum, b) => sum + (b.metrics?.mtm_equity_usd ?? 0), 0).toFixed(2)
      );
    }
    return Number((summary.mtm_equity_usd ?? 0).toFixed(2));
  }, [scopedBots, summary.mtm_equity_usd]);

  const totalProfitUsd = Number((currentMtmEquityUsd - scopedInitialBalanceUsd).toFixed(2));
  const totalProfitPct =
    scopedInitialBalanceUsd > 0
      ? (totalProfitUsd / scopedInitialBalanceUsd) * 100
      : 0;

  const deployedPct =
    currentMtmEquityUsd > 0
      ? Math.min(100, Math.max(0, (scopedOpenCostUsd / currentMtmEquityUsd) * 100))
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

  const activitySeries = useMemo(
    () => buildPeriodActivitySeries(scopedChartSnapshot, locale, timezone, chartPeriod),
    [scopedChartSnapshot, locale, timezone, chartPeriod]
  );

  const sortedOpenFeed = useMemo(
    () =>
      [...visibleUpcomingSource].sort((a, b) =>
        comparePositionsBySettlement(a, b, countdownNowMs, 'asc')
      ),
    [visibleUpcomingSource, countdownNowMs]
  );

  const settlingFeed = useMemo(
    () => filterPositionsByFeedTab(sortedOpenFeed, 'settling', countdownNowMs),
    [sortedOpenFeed, countdownNowMs]
  );

  const recentClosedFeed = useMemo(
    () =>
      collectRecentClosedPositions(
        snapshot,
        hasMixedLive && !includeDryRunUpcoming ? scopedBotIds : null,
        RECENT_CLOSED_FEED_LIMIT
      ),
    [snapshot, hasMixedLive, includeDryRunUpcoming, scopedBotIds]
  );

  const activeFeedCount =
    feedTab === 'open'
      ? sortedOpenFeed.length
      : feedTab === 'settling'
        ? settlingFeed.length
        : recentClosedFeed.length;

  const visibleOpenSlice = useMemo(
    () => (feedTab === 'settling' ? settlingFeed : sortedOpenFeed).slice(0, 5),
    [feedTab, settlingFeed, sortedOpenFeed]
  );

  const visibleClosedSlice = useMemo(() => recentClosedFeed.slice(0, 5), [recentClosedFeed]);

  const isMicroLive = snapshot.live_execution_mode === 'MICRO_LIVE';
  const accountLabel = isLive
    ? isMicroLive
      ? ms.header.liveAccount
      : ms.header.liveDryRunAccount
    : ms.header.paperAccount;

  const activeBotsCount = bots.filter((b) => b.state?.is_active).length;

  return (
    <div data-testid="mobile-portfolio-screen" className="space-y-3.5">
      {/* 1. HERO ACCOUNT CARD (T-Investments style) */}
      <section data-testid="mobile-hero-card" className="m-card p-5 space-y-4">
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
              <span
                className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-bold ${
                  isLive ? (isMicroLive ? 'm-pill-pos' : 'm-pill-amber') : 'm-pill-accent'
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    isLive
                      ? isMicroLive
                        ? 'bg-emerald-400 animate-pulse'
                        : 'bg-amber-400 animate-pulse'
                      : 'bg-blue-500'
                  }`}
                />
                <span>{accountLabel}</span>
              </span>
              {hasMixedLive && (
                <span
                  data-testid="mobile-micro-live-scope-pill"
                  className="text-[10px] font-semibold px-2 py-0.5 rounded-full m-tile m-text-sec"
                >
                  {ms.portfolio.onlyMicroLive}
                </span>
              )}
            </div>

            <span className="text-[11px] font-medium m-text-muted tabular-nums shrink-0">
              {ms.portfolio.deposit} {fmtUsd(scopedInitialBalanceUsd, 0)}
            </span>
          </div>

          {/* Big Hero Capital Figure */}
          <div
            data-testid="mobile-hero-equity"
            className="text-[36px] font-extrabold tracking-tight leading-none tabular-nums pt-0.5"
          >
            {fmtUsd(currentMtmEquityUsd)}
          </div>

          {/* Profit Pill */}
          <div className="flex items-center gap-2 flex-wrap tabular-nums">
            <span
              data-testid="mobile-hero-pnl-pill"
              className={`inline-flex items-center px-2.5 py-1 rounded-full text-xs font-bold ${
                totalProfitUsd > 0.004
                  ? 'm-pill-pos'
                  : totalProfitUsd < -0.004
                    ? 'm-pill-neg'
                    : 'm-pill-neutral'
              }`}
            >
              {fmtSignedUsd(totalProfitUsd)} · {fmtSignedPct(totalProfitPct)}
            </span>
            <span className="text-[11.5px] m-text-muted">
              {ms.portfolio.realized}{' '}
              <strong className={scopedRealizedPnlUsd >= 0 ? 'm-text-pos' : 'm-text-neg'}>
                {fmtSignedUsd(scopedRealizedPnlUsd)}
              </strong>
            </span>
          </div>

          {/* Free vs In Deals Line + Subtle Utilization Bar */}
          <div className="pt-1 space-y-1.5 tabular-nums">
            <div className="text-xs font-medium m-text-sec flex items-center justify-between gap-2">
              <span>
                {ms.portfolio.free}{' '}
                <strong style={{ color: 'var(--m-text)' }}>{fmtShortCash(scopedCashUsd)}</strong>
                {' · '}
                {ms.portfolio.inDeals}{' '}
                <strong style={{ color: 'var(--m-text)' }}>
                  {fmtShortCash(scopedOpenCostUsd)}
                </strong>
              </span>
              <span className="text-[11px] m-text-muted">{Math.round(deployedPct)}%</span>
            </div>
            <div
              className="h-1.5 w-full rounded-full overflow-hidden"
              style={{ backgroundColor: 'var(--m-surface-muted)' }}
            >
              <div
                className="h-full rounded-full transition-all duration-300"
                style={{
                  width: `${Math.max(deployedPct > 0 ? 4 : 0, deployedPct)}%`,
                  backgroundColor: isLive ? (isMicroLive ? '#10b981' : '#f59e0b') : '#3b82f6',
                }}
              />
            </div>
          </div>
        </div>

        {/* 3 Quick Action Buttons */}
        <div className="grid grid-cols-3 gap-2.5 pt-1">
          <button
            type="button"
            data-testid="mobile-quick-deals"
            onClick={() => onOpenDeals('open')}
            className="m-tile m-row-tap py-2.5 px-2 flex flex-col items-center justify-center gap-1.5"
          >
            <div className="relative h-9 w-9 rounded-full m-pill-accent flex items-center justify-center">
              <ArrowLeftRight size={17} />
              {realOpenPositions.length > 0 && (
                <span
                  data-testid="mobile-quick-deals-count"
                  className="absolute -top-1 -right-1.5 min-w-[18px] h-[18px] px-1 rounded-full bg-blue-600 text-white text-[10px] font-bold flex items-center justify-center tabular-nums"
                >
                  {realOpenPositions.length}
                </span>
              )}
            </div>
            <span className="text-[11.5px] font-semibold truncate max-w-full">
              {ms.portfolio.quickDeals}
            </span>
          </button>

          <button
            type="button"
            data-testid="mobile-quick-wallet"
            onClick={onOpenWallet}
            className="m-tile m-row-tap py-2.5 px-2 flex flex-col items-center justify-center gap-1.5"
          >
            <div className="h-9 w-9 rounded-full m-pill-pos flex items-center justify-center">
              <Wallet size={17} />
            </div>
            <span className="text-[11.5px] font-semibold truncate max-w-full">
              {ms.portfolio.quickWallet}
            </span>
          </button>

          <button
            type="button"
            data-testid="mobile-quick-ai"
            onClick={onOpenAssistant}
            className="m-tile m-row-tap py-2.5 px-2 flex flex-col items-center justify-center gap-1.5"
          >
            <div className="h-9 w-9 rounded-full bg-violet-500/15 text-violet-500 dark:text-violet-400 flex items-center justify-center">
              <Sparkles size={17} />
            </div>
            <span className="text-[11.5px] font-semibold truncate max-w-full">
              {ms.portfolio.quickAi}
            </span>
          </button>
        </div>
      </section>

      {/* 2. INTERACTIVE PORTFOLIO CHART */}
      <MobileDynamicsChart
        title={t.overview.portfolioDynamics}
        theme={theme}
        period={chartPeriod}
        onPeriodChange={setChartPeriod}
        profitWindow={profitWindow}
        activitySeries={activitySeries}
        height={186}
        testId="mobile-portfolio-chart"
      />

      {/* 3. STRATEGIES LIST (Broker-app holdings card) */}
      <section data-testid="mobile-strategies-card" className="m-card overflow-hidden">
        <div className="px-4 pt-4 pb-2.5 flex items-center justify-between gap-2">
          <h2 className="text-[15px] font-bold">{ms.portfolio.strategies}</h2>
          <span className="text-[11.5px] font-semibold px-2.5 py-0.5 rounded-full m-tile m-text-sec tabular-nums">
            {activeBotsCount} / {bots.length} {ms.portfolio.activeCount}
          </span>
        </div>

        <div>
          {bots.map((bot, idx) => {
            const m = bot.metrics;
            const totalBotPnl = Number((m.mtm_equity_usd - m.initial_balance_usd).toFixed(2));
            const totalBotPct =
              m.initial_balance_usd > 0 ? (totalBotPnl / m.initial_balance_usd) * 100 : 0;
            const isActive = Boolean(bot.state?.is_active);
            const displayName = botName(bot.module_type, bot.name);
            const isExcludedDryRun = hasMixedLive && !isMicroLiveBot(bot);

            return (
              <React.Fragment key={bot.id}>
                {idx > 0 && <div className="m-divider mx-4" />}
                <button
                  type="button"
                  data-testid={`mobile-strategy-row-${bot.id}`}
                  onClick={() => onSelectBot(bot.id)}
                  className={`m-row-tap w-full px-4 py-3.5 flex items-center justify-between gap-3 text-left ${
                    isExcludedDryRun ? 'opacity-80' : ''
                  }`}
                >
                  <div className="flex items-center gap-3 min-w-0">
                    <BotIcon icon={bot.icon} color={bot.accent_color} size="md" />
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span className="text-[14.5px] font-bold truncate leading-snug">
                          {displayName}
                        </span>
                        {isLive && bot.execution_mode && (
                          <span
                            className={`px-1.5 py-0.5 rounded-md text-[9.5px] font-bold uppercase shrink-0 ${
                              bot.execution_mode === 'MICRO_LIVE' || bot.execution_mode === 'LIVE'
                                ? 'm-pill-pos'
                                : 'm-pill-amber'
                            }`}
                          >
                            {bot.execution_mode === 'LIVE_DRY_RUN' ? 'DRY-RUN' : bot.execution_mode}
                          </span>
                        )}
                      </div>
                      <div className="mt-0.5 flex items-center gap-1.5 text-[11.5px] m-text-muted tabular-nums truncate">
                        <span>{formatDeals(m.open_positions_count)}</span>
                        <span>·</span>
                        <span className="inline-flex items-center gap-1">
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${
                              isActive ? 'bg-emerald-500' : 'bg-amber-400'
                            }`}
                          />
                          <span className={isActive ? 'm-text-pos font-medium' : 'text-amber-500 font-medium'}>
                            {isActive ? t.status.active : t.status.paused}
                          </span>
                        </span>
                      </div>
                      {isExcludedDryRun && (
                        <div
                          data-testid={`mobile-strategy-not-in-capital-${bot.id}`}
                          className="mt-0.5 text-[10.5px] font-medium text-amber-500/90 dark:text-amber-300/85 truncate"
                        >
                          {ms.portfolio.notInCapital}
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0 tabular-nums">
                    <div className="text-right">
                      <div className="text-[15px] font-bold leading-snug">
                        {fmtUsd(m.mtm_equity_usd)}
                      </div>
                      <div
                        className={`text-[11.5px] font-semibold mt-0.5 ${
                          totalBotPnl > 0.004
                            ? 'm-text-pos'
                            : totalBotPnl < -0.004
                              ? 'm-text-neg'
                              : 'm-text-muted'
                        }`}
                      >
                        {fmtSignedUsd(totalBotPnl)} · {fmtSignedPct(totalBotPct)}
                      </div>
                    </div>
                    <ChevronRight size={16} className="m-text-muted shrink-0 opacity-60" />
                  </div>
                </button>
              </React.Fragment>
            );
          })}
        </div>
      </section>

      {/* 4. TRADE FEED (Open | Settling | Closed) */}
      <section data-testid="mobile-upcoming-card" className="m-card overflow-hidden">
        <div className="px-4 pt-4 pb-3 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <h2 className="text-[15px] font-bold whitespace-nowrap">{ms.portfolio.upcomingTitle}</h2>
              <span
                data-testid="mobile-upcoming-count"
                className="px-2 py-0.5 rounded-full text-[10.5px] font-bold m-pill-accent tabular-nums shrink-0"
              >
                {activeFeedCount}
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              {hasMixedLive && dryOpenPositionsCount > 0 && (
                <button
                  type="button"
                  data-testid="mobile-upcoming-dryrun-toggle"
                  onClick={() => setIncludeDryRunUpcoming((v) => !v)}
                  className={`px-2 py-0.5 rounded-full text-[10px] font-bold tabular-nums ${
                    includeDryRunUpcoming ? 'm-pill-amber' : 'm-tile m-text-muted'
                  }`}
                >
                  {ms.portfolio.includeDryRun} ({dryOpenPositionsCount})
                </button>
              )}
              <button
                type="button"
                data-testid="mobile-all-settlements-btn"
                onClick={() => onOpenDeals(feedTab)}
                className="text-xs font-semibold inline-flex items-center gap-0.5 whitespace-nowrap"
                style={{ color: 'var(--m-accent)' }}
              >
                <span>{ms.portfolio.allSettlements}</span>
                <span>→</span>
              </button>
            </div>
          </div>

          {/* 3-tab segmented switcher: Open | Settling | Closed */}
          <div
            role="tablist"
            aria-label={ms.portfolio.upcomingTitle}
            className="m-segment w-full grid grid-cols-3 text-[11px] tabular-nums"
          >
            {(
              [
                { key: 'open' as const, label: `${ms.portfolio.feedTabOpen} (${sortedOpenFeed.length})` },
                { key: 'settling' as const, label: `${ms.portfolio.feedTabSettling} (${settlingFeed.length})` },
                { key: 'closed' as const, label: `${ms.portfolio.feedTabClosed} (${recentClosedFeed.length})` },
              ] as const
            ).map((tab) => (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={feedTab === tab.key}
                data-testid={`mobile-feed-tab-${tab.key}`}
                onClick={() => setFeedTab(tab.key)}
                className={`m-segment-btn py-1.5 px-1 whitespace-nowrap truncate ${
                  feedTab === tab.key ? 'm-segment-btn-active' : ''
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>

        {feedTab === 'closed' ? (
          visibleClosedSlice.length === 0 ? (
            <div
              data-testid="mobile-feed-empty-closed"
              className="px-4 pb-5 pt-2 text-xs m-text-muted text-center"
            >
              {ms.portfolio.noClosedDeals}
            </div>
          ) : (
            <div>
              {visibleClosedSlice.map((row, idx) => {
                const pos = row.position;
                const statusMeta = getClosedFeedStatusMeta(row.kind, t);
                const titleText =
                  pos.city && pos.bucket_label
                    ? `${pos.city} · ${pos.bucket_label}`
                    : pos.market_question || pos.question || pos.market_label;
                const closedTime = fmtClosedFeedTime(pos.closed_at, locale, timezone);
                const entryChancePct = getEntryWinChancePct(pos);
                const entryChanceLabel = fmtWinChancePct(entryChancePct, 'integer');
                const payoutBox = getClosedFeedPayoutBox(row);
                const boxCls = payoutBoxClasses(payoutBox.tone);

                return (
                  <React.Fragment key={`m-cl-${pos.bot_id}-${pos.id}-${pos.closed_at || ''}`}>
                    {idx > 0 && <div className="m-divider mx-4" />}
                    <button
                      type="button"
                      data-testid="mobile-feed-closed-card"
                      onClick={() => onSelectBot(pos.bot_id)}
                      className="m-row-tap w-full px-4 py-3 text-left space-y-1.5 tabular-nums"
                    >
                      {/* Line 1: Strategy dot + name | closed time */}
                      <div className="flex items-center justify-between gap-2 text-[11px] m-text-muted">
                        <span className="inline-flex items-center gap-1.5 font-medium m-text-sec truncate">
                          <span
                            className="h-1.5 w-1.5 rounded-full shrink-0"
                            style={{ backgroundColor: pos.bot_color }}
                          />
                          <span className="truncate">{botName(pos.bot_id, pos.bot_name)}</span>
                        </span>
                        <span className="text-[10.5px] shrink-0">{closedTime}</span>
                      </div>

                      {/* Line 2: Market title + outcome */}
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-[13px] font-semibold truncate leading-snug">
                          {titleText}
                        </span>
                        {pos.outcome && (
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-bold shrink-0 ${outcomeBadgeClass(
                              pos.outcome
                            )}`}
                          >
                            {pos.outcome}
                          </span>
                        )}
                      </div>

                      {/* Bottom row: Status + entry chance left | Colored PnL + Payout box right */}
                      <div className="flex items-end justify-between gap-2.5 pt-0.5">
                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex items-center gap-1.5 min-w-0">
                            <span
                              className={`px-1.5 py-0.5 rounded-full text-[9.5px] font-bold truncate ${statusMeta.mobileClass}`}
                            >
                              {statusMeta.label}
                            </span>
                            {row.roiPct !== null && (
                              <span className="text-[10.5px] m-text-muted shrink-0">
                                {fmtSignedPct(row.roiPct)}
                              </span>
                            )}
                          </div>
                          <div className="text-[10.5px] m-text-muted truncate">
                            {entryChanceLabel ? (
                              <>
                                <span className="font-medium m-text-sec">
                                  {fmtUsd(row.costUsd, 2)}
                                </span>
                                {' · '}
                                <span data-testid="mobile-feed-closed-entry-chance">
                                  {ms.portfolio.entryShort} {entryChanceLabel}
                                </span>
                              </>
                            ) : (
                              <>
                                {ms.portfolio.entryShort}{' '}
                                <span className="font-medium m-text-sec">
                                  {fmtUsd(row.costUsd, 2)}
                                </span>
                              </>
                            )}
                          </div>
                        </div>

                        <div
                          data-testid="mobile-feed-closed-payout-box"
                          data-tone={payoutBox.tone}
                          className={`inline-flex flex-col items-end px-2.5 py-1 rounded-xl border leading-tight shrink-0 ${boxCls.container}`}
                        >
                          <span
                            className={`text-[12.5px] font-bold whitespace-nowrap ${boxCls.amount}`}
                          >
                            {payoutBox.amountUsd !== null
                              ? fmtSignedUsd(payoutBox.amountUsd, 2)
                              : '—'}
                          </span>
                          {payoutBox.payoutUsd !== null && (
                            <span className="text-[10px] m-text-muted whitespace-nowrap mt-0.5">
                              {ms.portfolio.revenueShort} {fmtUsd(payoutBox.payoutUsd, 2)}
                            </span>
                          )}
                        </div>
                      </div>
                    </button>
                  </React.Fragment>
                );
              })}
            </div>
          )
        ) : visibleOpenSlice.length === 0 ? (
          <div
            data-testid={
              feedTab === 'settling' ? 'mobile-feed-empty-settling' : 'mobile-feed-empty-open'
            }
            className="px-4 pb-5 pt-2 text-xs m-text-muted text-center"
          >
            {feedTab === 'settling' ? ms.portfolio.noSettlingDeals : ms.portfolio.noSettlements}
          </div>
        ) : (
          <div>
            {visibleOpenSlice.map((pos, idx) => {
              const phase = getLivePhase(pos.settlement, countdownNowMs);
              const delayed = isSettlementDelayed(pos.settlement, countdownNowMs);
              const secToEnd = getSecondsToEnd(pos.settlement, countdownNowMs);
              const mtmPnl = getPositionMtmPnl(pos);
              const hint = resolveOutcomeHint(pos);
              const winChancePct = getPositionWinChancePct(pos);
              const winChanceLabel = fmtWinChancePct(winChancePct, 'precise');
              const payoutBox = getOpenFeedPayoutBox(pos);
              const boxCls = payoutBoxClasses(payoutBox.tone);
              const titleText =
                pos.city && pos.bucket_label
                  ? `${pos.city} · ${pos.bucket_label}`
                  : pos.market_question || pos.question || pos.market_label;

              const hintMeta =
                hint === 'likely_win'
                  ? { label: t.status.likelyWin, cls: 'm-pill-pos' }
                  : hint === 'likely_loss'
                    ? { label: t.status.likelyLoss, cls: 'm-pill-neg' }
                    : { label: t.status.inPlay, cls: 'm-pill-neutral' };

              return (
                <React.Fragment key={`m-up-${pos.bot_id}-${pos.id}`}>
                  {idx > 0 && <div className="m-divider mx-4" />}
                  <button
                    type="button"
                    data-testid="mobile-feed-open-card"
                    onClick={() => onSelectBot(pos.bot_id)}
                    className="m-row-tap w-full px-4 py-3 text-left space-y-1.5 tabular-nums"
                  >
                    {/* Line 1: Strategy dot + name | countdown */}
                    <div className="flex items-center justify-between gap-2 text-[11px]">
                      <span className="inline-flex items-center gap-1.5 font-medium m-text-sec truncate">
                        <span
                          className="h-1.5 w-1.5 rounded-full shrink-0"
                          style={{ backgroundColor: pos.bot_color }}
                        />
                        <span className="truncate">{botName(pos.bot_id, pos.bot_name)}</span>
                      </span>

                      {phase === 'awaiting_oracle' && delayed ? (
                        <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold m-text-neg shrink-0">
                          <AlertTriangle size={10} />
                          {t.status.settlingDelayed}
                        </span>
                      ) : phase === 'awaiting_oracle' ? (
                        <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold text-amber-500 shrink-0">
                          <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
                          {t.status.settling}
                        </span>
                      ) : (
                        <span
                          className="inline-flex items-center gap-1 text-[10.5px] font-semibold shrink-0"
                          style={{ color: 'var(--m-accent)' }}
                        >
                          <Clock size={10} />
                          {fmtCountdown(secToEnd, t)}
                        </span>
                      )}
                    </div>

                    {/* Line 2: Market title + outcome */}
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[13px] font-semibold truncate leading-snug">
                        {titleText}
                      </span>
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-bold shrink-0 ${outcomeBadgeClass(
                          pos.outcome
                        )}`}
                      >
                        {pos.outcome}
                      </span>
                    </div>

                    {/* Bottom row: MTM + Status + Win chance left | Colored Profit & Payout box right */}
                    <div className="flex items-end justify-between gap-2.5 pt-0.5">
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span
                            className={`text-[13px] font-bold shrink-0 ${
                              mtmPnl > 0.004
                                ? 'm-text-pos'
                                : mtmPnl < -0.004
                                  ? 'm-text-neg'
                                  : 'm-text-muted'
                            }`}
                          >
                            {fmtSignedUsd(mtmPnl, 2)}
                          </span>
                          <span
                            className={`px-1.5 py-0.5 rounded-full text-[9.5px] font-semibold truncate ${hintMeta.cls}`}
                          >
                            {hintMeta.label}
                          </span>
                        </div>
                        {winChanceLabel && winChancePct !== null && (
                          <div
                            data-testid="mobile-feed-win-chance"
                            className="text-[10.5px] m-text-muted truncate"
                          >
                            {ms.portfolio.winChance}{' '}
                            <span className={`font-semibold ${winChanceColorClass(winChancePct)}`}>
                              {winChanceLabel}
                            </span>
                          </div>
                        )}
                      </div>

                      <div
                        data-testid="mobile-feed-payout-box"
                        data-tone={payoutBox.tone}
                        className={`inline-flex flex-col items-end px-2.5 py-1 rounded-xl border leading-tight shrink-0 ${boxCls.container}`}
                      >
                        <span
                          className={`text-[12.5px] font-bold whitespace-nowrap ${boxCls.amount}`}
                        >
                          {payoutBox.amountUsd !== null
                            ? fmtSignedUsd(payoutBox.amountUsd, 2)
                            : '—'}
                        </span>
                        {payoutBox.payoutUsd !== null && (
                          <span className="text-[10px] m-text-muted whitespace-nowrap mt-0.5">
                            {ms.portfolio.revenueShort} {fmtUsd(payoutBox.payoutUsd, 2)}
                          </span>
                        )}
                      </div>
                    </div>
                  </button>
                </React.Fragment>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
};
