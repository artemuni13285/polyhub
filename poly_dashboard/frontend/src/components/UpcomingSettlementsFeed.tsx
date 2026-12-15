import React, { useMemo, useState } from 'react';
import { AlertTriangle, CalendarClock, Clock } from 'lucide-react';
import { useI18n } from '../i18n';
import type { PositionItem } from '../types';
import {
  fmtCompactSignedUsd,
  fmtSignedUsd,
  outcomeBadgeClass,
  pnlColorClass,
} from '../utils/format';
import {
  comparePositionsBySettlement,
  computeSettlementFeedSummary,
  filterPositionsByFeedTab,
  fmtCountdown,
  fmtFeedSettlementTime,
  fmtSettlementTooltip,
  getLivePhase,
  getPositionMtmPnl,
  getSecondsToEnd,
  isSettlementDelayed,
  resolveOutcomeHint,
  shouldShowFeedSummary,
  type FeedFilter,
} from '../utils/settlement';

interface DryRunToggleProp {
  included: boolean;
  dryCount: number;
  onToggle: () => void;
}

interface UpcomingSettlementsFeedProps {
  positions: PositionItem[];
  nowMs: number;
  onSelectBot: (botId: string) => void;
  variant?: 'sticky' | 'inline';
  dryRunToggle?: DryRunToggleProp;
}

export const UpcomingSettlementsFeed: React.FC<UpcomingSettlementsFeedProps> = ({
  positions,
  nowMs,
  onSelectBot,
  variant = 'sticky',
  dryRunToggle,
}) => {
  const { t, locale, timezone, tzShort, formatDeals, botName } = useI18n();
  const [filter, setFilter] = useState<FeedFilter>('all');

  const sortedAll = useMemo(
    () => [...positions].sort((a, b) => comparePositionsBySettlement(a, b, nowMs, 'asc')),
    [positions, nowMs]
  );

  const summaryAll = useMemo(
    () => computeSettlementFeedSummary(sortedAll, 'all', nowMs),
    [sortedAll, nowMs]
  );
  const summary24h = useMemo(
    () => computeSettlementFeedSummary(sortedAll, '24h', nowMs),
    [sortedAll, nowMs]
  );
  const summarySettling = useMemo(
    () => computeSettlementFeedSummary(sortedAll, 'settling', nowMs),
    [sortedAll, nowMs]
  );

  const showSummaryStrip = shouldShowFeedSummary(filter);

  const filtered = useMemo(
    () => filterPositionsByFeedTab(sortedAll, filter, nowMs),
    [sortedAll, filter, nowMs]
  );

  const isSticky = variant === 'sticky';

  return (
    <aside
      className={`glass-card flex flex-col overflow-hidden ${
        isSticky ? 'max-h-[calc(100vh-104px)]' : 'max-h-[420px]'
      }`}
    >
      {/* Header */}
      <div className="p-5 pb-4 border-b border-slate-200/60 dark:border-white/10 space-y-3.5 shrink-0">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center shrink-0">
              <CalendarClock size={16} />
            </div>
            <h2 className="text-sm font-bold text-slate-900 dark:text-white truncate">
              {t.feed.title}
            </h2>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {dryRunToggle && (
              <button
                type="button"
                data-testid="feed-dryrun-toggle"
                onClick={dryRunToggle.onToggle}
                className={`px-2 py-0.5 rounded-full text-[10.5px] font-semibold border transition-colors tabular-nums focus:outline-none ${
                  dryRunToggle.included
                    ? 'bg-amber-500/20 text-amber-800 dark:text-amber-200 border-amber-400/40'
                    : 'bg-slate-200/70 dark:bg-white/[0.06] text-slate-600 dark:text-slate-300 border-slate-300/60 dark:border-white/10 hover:text-amber-600 dark:hover:text-amber-300'
                }`}
              >
                {t.overview.includeDryRunChip} ({dryRunToggle.dryCount})
              </button>
            )}
            <span
              data-testid="feed-count-badge"
              className="tabular-nums text-[11px] font-semibold px-2 py-0.5 rounded-full bg-blue-500/15 text-blue-700 dark:text-sky-300 border border-blue-400/25 shrink-0"
            >
              {filtered.length}
            </span>
          </div>
        </div>

        {/* Filter Pills */}
        <div className="grid grid-cols-3 gap-1 p-1 rounded-xl bg-slate-200/65 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-[11px]">
          {[
            { key: 'all' as const, label: `${t.feed.filterAll} (${summaryAll.count})` },
            { key: '24h' as const, label: `${t.feed.filter24h} (${summary24h.count})` },
            { key: 'settling' as const, label: `${t.feed.filterSettling} (${summarySettling.count})` },
          ].map((opt) => (
            <button
              key={opt.key}
              type="button"
              onClick={() => setFilter(opt.key)}
              className={`py-1 px-1.5 rounded-lg font-medium transition-all tabular-nums truncate focus:outline-none ${
                filter === opt.key
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>

        {/* Summary Strip: shown ONLY on the "Settling" tab so All/24h don't duplicate top KPIs */}
        {showSummaryStrip && (
          <div
            data-testid="feed-active-summary"
            className="px-3.5 py-2.5 rounded-xl bg-blue-500/[0.07] dark:bg-white/[0.045] border border-blue-400/20 dark:border-white/10 flex items-center justify-between gap-2 tabular-nums"
          >
            <div className="min-w-0">
              <div className="text-[10.5px] font-medium text-slate-500 dark:text-slate-300/80 truncate">
                {t.feed.currentMtmLabel}
              </div>
              <div
                data-testid="feed-summary-mtm"
                className={`text-[15px] font-bold leading-tight mt-0.5 ${pnlColorClass(
                  summarySettling.mtmPnlUsd
                )}`}
              >
                {fmtSignedUsd(summarySettling.mtmPnlUsd)}
              </div>
              <div className="text-[10px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                {t.feed.settlingPrefix} · {formatDeals(summarySettling.count)}
              </div>
            </div>

            <div className="text-right shrink-0">
              <div className="text-[10px] text-slate-500 dark:text-slate-300/75">
                {t.feed.ifWonLabel}
              </div>
              <div
                data-testid="feed-summary-win"
                className="text-xs font-semibold text-emerald-600 dark:text-emerald-400 mt-0.5"
              >
                {fmtCompactSignedUsd(summarySettling.winProfitUsd)}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Scrollable Honest-MTM Frosted Cards */}
      <div className="flex-1 overflow-y-auto p-3.5 space-y-2.5">
        {filtered.length === 0 ? (
          <div className="py-10 px-4 text-center text-xs text-slate-500 dark:text-slate-400">
            {t.feed.empty}
          </div>
        ) : (
          filtered.map((pos) => {
            const phase = getLivePhase(pos.settlement, nowMs);
            const delayed = isSettlementDelayed(pos.settlement, nowMs);
            const secToEnd = getSecondsToEnd(pos.settlement, nowMs);
            const hint = resolveOutcomeHint(pos);
            const mtmPnl = getPositionMtmPnl(pos);
            const winNetProfit = pos.win_potential?.net_profit_usd ?? 0;

            const tooltip = fmtSettlementTooltip(
              pos.settlement,
              nowMs,
              t,
              locale,
              timezone,
              tzShort
            );
            const timeLabel = fmtFeedSettlementTime(
              pos.settlement,
              nowMs,
              t,
              locale,
              timezone
            );

            const titleText =
              pos.city && pos.bucket_label
                ? `${pos.city} · ${pos.bucket_label}`
                : pos.market_question || pos.question || pos.market_label;

            const displayBot = botName(pos.bot_id, pos.bot_name);

            const statusLabel =
              hint === 'likely_win'
                ? t.status.likelyWin
                : hint === 'likely_loss'
                  ? t.status.likelyLoss
                  : t.status.inPlay;

            const statusClass =
              hint === 'likely_win'
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25'
                : hint === 'likely_loss'
                  ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/25'
                  : 'bg-slate-200/70 dark:bg-white/[0.06] text-slate-600 dark:text-slate-300 border-slate-300/60 dark:border-white/10';

            return (
              <button
                key={`feed-${pos.bot_id}-${pos.id}`}
                type="button"
                onClick={() => onSelectBot(pos.bot_id)}
                title={tooltip}
                className="w-full text-left p-3.5 rounded-2xl bg-slate-100/70 dark:bg-white/[0.035] hover:bg-white/90 dark:hover:bg-white/[0.07] border border-slate-200/80 dark:border-white/[0.08] hover:border-blue-400/40 dark:hover:border-white/20 transition-all space-y-1.5 group focus:outline-none"
              >
                {/* Line 1: Strategy + Timer */}
                <div className="flex items-center justify-between gap-2 text-[11px]">
                  <span className="inline-flex items-center gap-1.5 font-medium text-slate-600 dark:text-slate-200 truncate">
                    <span
                      className="h-2 w-2 rounded-full shrink-0"
                      style={{
                        backgroundColor: pos.bot_color,
                        boxShadow: `0 0 8px ${pos.bot_color}99`,
                      }}
                    />
                    <span className="truncate">{displayBot}</span>
                  </span>

                  {phase === 'awaiting_oracle' && delayed ? (
                    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-400/30 shrink-0">
                      <AlertTriangle size={10} />
                      {t.status.settlingDelayed}
                    </span>
                  ) : phase === 'awaiting_oracle' ? (
                    <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/30 shrink-0">
                      <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
                      {t.status.settling}
                    </span>
                  ) : phase === 'in_progress' ? (
                    <span className="inline-flex items-center gap-1 text-[11px] font-semibold tabular-nums text-blue-700 dark:text-sky-300 shrink-0">
                      <Clock size={11} />
                      {fmtCountdown(secToEnd, t)}
                    </span>
                  ) : (
                    <span className="text-[10px] text-slate-400 shrink-0">{t.status.tbd}</span>
                  )}
                </div>

                {/* Line 2: Event Title + Outcome */}
                <div className="flex items-center justify-between gap-2">
                  <div className="text-[13px] font-semibold text-slate-900 dark:text-white leading-snug truncate group-hover:text-blue-600 dark:group-hover:text-sky-300 transition-colors">
                    {titleText}
                  </div>
                  <span
                    className={`px-1.5 py-0.5 rounded-md text-[10px] font-bold shrink-0 ${outcomeBadgeClass(
                      pos.outcome
                    )}`}
                  >
                    {pos.outcome}
                  </span>
                </div>

                {/* Line 3: Prominent Honest Current MTM + Outcome Hint */}
                <div className="flex items-center justify-between gap-2 pt-0.5 tabular-nums">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <span
                      data-testid="feed-card-mtm"
                      className={`text-[13px] font-bold shrink-0 ${pnlColorClass(mtmPnl)}`}
                    >
                      {fmtSignedUsd(mtmPnl)}
                    </span>
                    <span
                      className={`px-1.5 py-0.5 rounded-md text-[10px] font-medium border truncate ${statusClass}`}
                    >
                      {statusLabel}
                    </span>
                  </div>

                  {timeLabel && (
                    <span
                      className={`text-[10px] shrink-0 ${
                        delayed
                          ? 'text-rose-600/90 dark:text-rose-300/90 font-medium'
                          : 'text-slate-400 dark:text-slate-400'
                      }`}
                    >
                      {timeLabel}
                    </span>
                  )}
                </div>

                {/* Line 4: Subtle Secondary Ceiling Potential ("при победе +$37" or "+$0.48" below $10) */}
                <div className="text-[10.5px] text-slate-500 dark:text-slate-400 tabular-nums">
                  {t.feed.ifWonPrefix}{' '}
                  <span
                    data-testid="feed-card-win"
                    className="font-medium text-slate-600 dark:text-slate-300"
                  >
                    {fmtCompactSignedUsd(winNetProfit)}
                  </span>
                </div>
              </button>
            );
          })
        )}
      </div>
    </aside>
  );
};
