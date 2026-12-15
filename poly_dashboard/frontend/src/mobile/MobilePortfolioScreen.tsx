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
  fmtCompactSignedUsd,
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  outcomeBadgeClass,
} from '../utils/format';
import {
  comparePositionsBySettlement,
  fmtCountdown,
  getLivePhase,
  getPositionMtmPnl,
  getSecondsToEnd,
  isSettlementDelayed,
} from '../utils/settlement';
import { MobileDynamicsChart } from './MobileDynamicsChart';
import { getMobileStrings } from './mobileI18n';

interface MobilePortfolioScreenProps {
  snapshot: DashboardSnapshot;
  theme: 'dark' | 'light';
  activeEnv: ContourEnv;
  countdownNowMs: number;
  onSelectBot: (botId: string) => void;
  onOpenDeals: (initialFilter?: 'open' | 'closed' | 'upcoming') => void;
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
  const { summary, bots, open_positions } = snapshot;

  // Exact same cent-reconciled capital math as Desktop OverviewScreen
  const currentMtmEquityUsd = useMemo(() => {
    if (bots.length > 0) {
      return Number(bots.reduce((sum, b) => sum + (b.metrics?.mtm_equity_usd ?? 0), 0).toFixed(2));
    }
    return Number((summary.mtm_equity_usd ?? 0).toFixed(2));
  }, [bots, summary.mtm_equity_usd]);

  const totalProfitUsd = Number((currentMtmEquityUsd - summary.initial_balance_usd).toFixed(2));
  const totalProfitPct =
    summary.initial_balance_usd > 0
      ? (totalProfitUsd / summary.initial_balance_usd) * 100
      : 0;

  const deployedPct =
    currentMtmEquityUsd > 0
      ? Math.min(100, Math.max(0, (summary.open_cost_usd / currentMtmEquityUsd) * 100))
      : 0;

  const profitWindow = useMemo(
    () =>
      buildPortfolioProfitWindow(
        snapshot,
        { start: t.overview.chartStart, now: t.overview.chartNow },
        locale,
        timezone,
        chartPeriod
      ),
    [snapshot, t.overview.chartStart, t.overview.chartNow, locale, timezone, chartPeriod]
  );

  const activitySeries = useMemo(
    () => buildPeriodActivitySeries(snapshot, locale, timezone, chartPeriod),
    [snapshot, locale, timezone, chartPeriod]
  );

  const topSettlements = useMemo(() => {
    return [...open_positions]
      .sort((a, b) => comparePositionsBySettlement(a, b, countdownNowMs, 'asc'))
      .slice(0, 5);
  }, [open_positions, countdownNowMs]);

  const isLive = activeEnv === 'live';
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

            <span className="text-[11px] font-medium m-text-muted tabular-nums">
              {ms.portfolio.deposit} {fmtUsd(summary.initial_balance_usd, 0)}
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
              <strong className={summary.realized_pnl_usd >= 0 ? 'm-text-pos' : 'm-text-neg'}>
                {fmtSignedUsd(summary.realized_pnl_usd)}
              </strong>
            </span>
          </div>

          {/* Free vs In Deals Line + Subtle Utilization Bar */}
          <div className="pt-1 space-y-1.5 tabular-nums">
            <div className="text-xs font-medium m-text-sec flex items-center justify-between gap-2">
              <span>
                {ms.portfolio.free}{' '}
                <strong style={{ color: 'var(--m-text)' }}>{fmtShortCash(summary.cash_usd)}</strong>
                {' · '}
                {ms.portfolio.inDeals}{' '}
                <strong style={{ color: 'var(--m-text)' }}>
                  {fmtShortCash(summary.open_cost_usd)}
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
              {open_positions.length > 0 && (
                <span className="absolute -top-1 -right-1.5 min-w-[18px] h-[18px] px-1 rounded-full bg-blue-600 text-white text-[10px] font-bold flex items-center justify-center tabular-nums">
                  {open_positions.length}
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

            return (
              <React.Fragment key={bot.id}>
                {idx > 0 && <div className="m-divider mx-4" />}
                <button
                  type="button"
                  data-testid={`mobile-strategy-row-${bot.id}`}
                  onClick={() => onSelectBot(bot.id)}
                  className="m-row-tap w-full px-4 py-3.5 flex items-center justify-between gap-3 text-left"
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

      {/* 4. UPCOMING SETTLEMENTS TOP-5 */}
      <section data-testid="mobile-upcoming-card" className="m-card overflow-hidden">
        <div className="px-4 pt-4 pb-2.5 flex items-center justify-between gap-2">
          <h2 className="text-[15px] font-bold">{ms.portfolio.upcomingTitle}</h2>
          <button
            type="button"
            data-testid="mobile-all-settlements-btn"
            onClick={() => onOpenDeals('upcoming')}
            className="text-xs font-semibold inline-flex items-center gap-0.5"
            style={{ color: 'var(--m-accent)' }}
          >
            <span>{ms.portfolio.allSettlements}</span>
            <span>→</span>
          </button>
        </div>

        {topSettlements.length === 0 ? (
          <div className="px-4 pb-5 pt-2 text-xs m-text-muted text-center">
            {ms.portfolio.noSettlements}
          </div>
        ) : (
          <div>
            {topSettlements.map((pos, idx) => {
              const phase = getLivePhase(pos.settlement, countdownNowMs);
              const delayed = isSettlementDelayed(pos.settlement, countdownNowMs);
              const secToEnd = getSecondsToEnd(pos.settlement, countdownNowMs);
              const mtmPnl = getPositionMtmPnl(pos);
              const winNet = pos.win_potential?.net_profit_usd ?? 0;
              const titleText =
                pos.city && pos.bucket_label
                  ? `${pos.city} · ${pos.bucket_label}`
                  : pos.market_question || pos.question || pos.market_label;

              return (
                <React.Fragment key={`m-up-${pos.bot_id}-${pos.id}`}>
                  {idx > 0 && <div className="m-divider mx-4" />}
                  <button
                    type="button"
                    onClick={() => onSelectBot(pos.bot_id)}
                    className="m-row-tap w-full px-4 py-3 flex items-center justify-between gap-3 text-left"
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex items-center gap-1.5 min-w-0">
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

                      <div className="flex items-center gap-2 text-[11px] m-text-muted tabular-nums flex-wrap">
                        <span className="inline-flex items-center gap-1 truncate max-w-[130px]">
                          <span
                            className="h-1.5 w-1.5 rounded-full shrink-0"
                            style={{ backgroundColor: pos.bot_color }}
                          />
                          <span className="truncate">{botName(pos.bot_id, pos.bot_name)}</span>
                        </span>

                        {phase === 'awaiting_oracle' && delayed ? (
                          <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold m-text-neg">
                            <AlertTriangle size={10} />
                            {t.status.settlingDelayed}
                          </span>
                        ) : phase === 'awaiting_oracle' ? (
                          <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold text-amber-500">
                            <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
                            {t.status.settling}
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold" style={{ color: 'var(--m-accent)' }}>
                            <Clock size={10} />
                            {fmtCountdown(secToEnd, t)}
                          </span>
                        )}
                      </div>
                    </div>

                    <div className="text-right shrink-0 tabular-nums">
                      <div
                        className={`text-[13.5px] font-bold leading-snug ${
                          mtmPnl > 0.004
                            ? 'm-text-pos'
                            : mtmPnl < -0.004
                              ? 'm-text-neg'
                              : 'm-text-muted'
                        }`}
                      >
                        {fmtSignedUsd(mtmPnl)}
                      </div>
                      <div className="text-[10.5px] m-text-muted mt-0.5">
                        {ms.portfolio.ifWon}{' '}
                        <span className="font-semibold m-text-sec">
                          {fmtCompactSignedUsd(winNet)}
                        </span>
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
