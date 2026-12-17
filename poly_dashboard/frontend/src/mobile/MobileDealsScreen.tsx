import React, { useMemo, useState } from 'react';
import { AlertTriangle, Clock, Search, X } from 'lucide-react';
import { useI18n } from '../i18n';
import type { ContourEnv, DashboardSnapshot, PositionItem } from '../types';
import { getLiveScope, isMicroLiveBot } from '../utils/liveScope';
import { resolveClosedPositions, type ClosedOutcomeKind } from '../utils/closedPositions';
import {
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  outcomeBadgeClass,
} from '../utils/format';
import {
  comparePositionsBySettlement,
  filterPositionsByFeedTab,
  fmtClosedFeedTime,
  fmtCountdown,
  fmtFeedSettlementTime,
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
  resolveOutcomeHint,
  winChanceColorClass,
} from '../utils/settlement';
import { getMobileStrings } from './mobileI18n';

export type MobileDealsFilter = 'open' | 'settling' | 'closed' | 'upcoming';

function normalizeMobileDealsFilter(raw: MobileDealsFilter): 'open' | 'settling' | 'closed' {
  if (raw === 'upcoming' || raw === 'settling') return 'settling';
  if (raw === 'closed') return 'closed';
  return 'open';
}

interface MobileDealsScreenProps {
  snapshot: DashboardSnapshot;
  activeEnv?: ContourEnv;
  countdownNowMs: number;
  initialFilter?: MobileDealsFilter;
  onSelectBot: (botId: string) => void;
}

interface AggregatedClosedRow {
  botId: string;
  botName: string;
  botColor: string;
  position: PositionItem;
  kind: ClosedOutcomeKind;
  costUsd: number;
  payoutUsd: number | null;
  realizedPnlUsd: number | null;
  roiPct: number | null;
  closedMs: number;
}

export const MobileDealsScreen: React.FC<MobileDealsScreenProps> = ({
  snapshot,
  activeEnv = 'paper',
  countdownNowMs,
  initialFilter = 'open',
  onSelectBot,
}) => {
  const { lang, locale, timezone, t, botName } = useI18n();
  const ms = getMobileStrings(lang);

  const [filter, setFilter] = useState<'open' | 'settling' | 'closed'>(() =>
    normalizeMobileDealsFilter(initialFilter)
  );
  const [selectedBotId, setSelectedBotId] = useState<string>('all');
  const [includeDryRun, setIncludeDryRun] = useState<boolean>(false);
  const [query, setQuery] = useState<string>('');

  const liveScope = useMemo(() => getLiveScope(activeEnv, snapshot.bots || []), [activeEnv, snapshot.bots]);
  const { hasMixedLive, scopedBotIds, dryBotIds } = liveScope;

  // Keep synced when navigated from MobilePortfolioScreen Trade Feed
  React.useEffect(() => {
    setFilter(normalizeMobileDealsFilter(initialFilter));
  }, [initialFilter]);

  // Reset bot filter if current contour doesn't contain selected bot
  React.useEffect(() => {
    if (selectedBotId !== 'all' && !snapshot.bots.some((b) => b.id === selectedBotId)) {
      setSelectedBotId('all');
    }
  }, [snapshot.bots, selectedBotId]);

  const rawAllOpen = useMemo(() => {
    const raw = snapshot.open_positions || [];
    return [...raw].sort((a, b) => comparePositionsBySettlement(a, b, countdownNowMs, 'asc'));
  }, [snapshot.open_positions, countdownNowMs]);

  const dryOpenCount = useMemo(
    () => (hasMixedLive ? rawAllOpen.filter((p) => dryBotIds.has(p.bot_id)).length : 0),
    [hasMixedLive, rawAllOpen, dryBotIds]
  );

  const allOpen = useMemo(() => {
    if (hasMixedLive && !includeDryRun && selectedBotId === 'all') {
      return rawAllOpen.filter((p) => scopedBotIds.has(p.bot_id));
    }
    return rawAllOpen;
  }, [hasMixedLive, includeDryRun, selectedBotId, rawAllOpen, scopedBotIds]);

  const rawAllClosed = useMemo<AggregatedClosedRow[]>(() => {
    const out: AggregatedClosedRow[] = [];
    for (const bot of snapshot.bots || []) {
      const resolved = resolveClosedPositions(bot.closed_positions || [], bot.details?.trades_log);
      for (const r of resolved.rows) {
        const msTs = r.position.closed_at ? Date.parse(r.position.closed_at) : 0;
        out.push({
          botId: bot.id,
          botName: botName(bot.module_type, bot.name),
          botColor: bot.accent_color,
          position: r.position,
          kind: r.kind,
          costUsd: r.costUsd,
          payoutUsd: r.payoutUsd,
          realizedPnlUsd: r.realizedPnlUsd,
          roiPct: r.roiPct,
          closedMs: Number.isFinite(msTs) ? msTs : 0,
        });
      }
    }
    out.sort((a, b) => b.closedMs - a.closedMs);
    return out;
  }, [snapshot.bots, botName]);

  const allClosed = useMemo(() => {
    if (hasMixedLive && !includeDryRun && selectedBotId === 'all') {
      return rawAllClosed.filter((r) => scopedBotIds.has(r.botId));
    }
    return rawAllClosed;
  }, [hasMixedLive, includeDryRun, selectedBotId, rawAllClosed, scopedBotIds]);

  const needle = query.trim().toLowerCase();

  const matchesPos = (pos: PositionItem): boolean => {
    if (selectedBotId !== 'all' && pos.bot_id !== selectedBotId) return false;
    if (!needle) return true;
    const hay = [
      pos.market_question,
      pos.question,
      pos.market_label,
      pos.city,
      pos.bucket_label,
      pos.source_wallet_label,
      pos.outcome,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase();
    return hay.includes(needle);
  };

  const allSettling = useMemo(
    () => filterPositionsByFeedTab(allOpen, 'settling', countdownNowMs),
    [allOpen, countdownNowMs]
  );

  const filteredOpen = useMemo(() => allOpen.filter(matchesPos), [allOpen, selectedBotId, needle]);

  const filteredSettling = useMemo(
    () => allSettling.filter(matchesPos),
    [allSettling, selectedBotId, needle]
  );

  const filteredClosed = useMemo(() => {
    return allClosed.filter((row) => {
      if (selectedBotId !== 'all' && row.botId !== selectedBotId) return false;
      if (!needle) return true;
      const p = row.position;
      const hay = [p.market_question, p.question, p.market_label, p.city, p.bucket_label, p.outcome, row.botName]
        .filter(Boolean)
        .join(' ')
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [allClosed, selectedBotId, needle]);

  const renderPositionCard = (pos: PositionItem, showHint: boolean) => {
    const phase = getLivePhase(pos.settlement, countdownNowMs);
    const delayed = isSettlementDelayed(pos.settlement, countdownNowMs);
    const secToEnd = getSecondsToEnd(pos.settlement, countdownNowMs);
    const mtmPnl = getPositionMtmPnl(pos);
    const hint = resolveOutcomeHint(pos);
    const winChancePct = getPositionWinChancePct(pos);
    const winChanceLabel = fmtWinChancePct(winChancePct, 'precise');
    const payoutBox = getOpenFeedPayoutBox(pos);
    const boxCls = payoutBoxClasses(payoutBox.tone);
    const timeLabel = fmtFeedSettlementTime(pos.settlement, countdownNowMs, t, locale, timezone);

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
      <button
        key={`deal-${pos.bot_id}-${pos.id}`}
        type="button"
        onClick={() => onSelectBot(pos.bot_id)}
        className="m-card-sm m-row-tap w-full p-3.5 text-left space-y-2 tabular-nums"
      >
        {/* Line 1: Strategy + Timer */}
        <div className="flex items-center justify-between gap-2 text-[11px]">
          <span className="inline-flex items-center gap-1.5 font-medium m-text-sec truncate">
            <span
              className="h-2 w-2 rounded-full shrink-0"
              style={{ backgroundColor: pos.bot_color }}
            />
            <span className="truncate">{botName(pos.bot_id, pos.bot_name)}</span>
          </span>

          {phase === 'awaiting_oracle' && delayed ? (
            <span className="inline-flex items-center gap-1 font-semibold m-text-neg shrink-0">
              <AlertTriangle size={11} />
              {t.status.settlingDelayed}
            </span>
          ) : phase === 'awaiting_oracle' ? (
            <span className="inline-flex items-center gap-1 font-semibold text-amber-500 shrink-0">
              <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
              {t.status.settling}
            </span>
          ) : (
            <span className="inline-flex items-center gap-1 font-semibold shrink-0" style={{ color: 'var(--m-accent)' }}>
              <Clock size={11} />
              {fmtCountdown(secToEnd, t)}
            </span>
          )}
        </div>

        {/* Line 2: Market title + YES/NO */}
        <div className="flex items-start justify-between gap-2">
          <div className="text-[13.5px] font-semibold leading-snug line-clamp-2 flex-1">
            {titleText}
          </div>
          <span
            className={`px-2 py-0.5 rounded-md text-[10px] font-bold shrink-0 ${outcomeBadgeClass(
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
                  mtmPnl > 0.004 ? 'm-text-pos' : mtmPnl < -0.004 ? 'm-text-neg' : 'm-text-muted'
                }`}
              >
                {fmtSignedUsd(mtmPnl, 2)}
              </span>
              <span className={`px-2 py-0.5 rounded-full text-[9.5px] font-semibold truncate ${hintMeta.cls}`}>
                {hintMeta.label}
              </span>
            </div>
            <div className="flex items-center gap-1.5 text-[10.5px] m-text-muted min-w-0 truncate">
              {winChanceLabel && winChancePct !== null && (
                <span className="shrink-0">
                  {ms.portfolio.winChance}{' '}
                  <span className={`font-semibold ${winChanceColorClass(winChancePct)}`}>
                    {winChanceLabel}
                  </span>
                </span>
              )}
              {showHint && timeLabel ? (
                <span className="truncate">{winChanceLabel ? `· ${timeLabel}` : timeLabel}</span>
              ) : (
                <span className="truncate">
                  {winChanceLabel ? `· ${fmtUsd(pos.cost_usd, 2)}` : fmtUsd(pos.cost_usd, 2)}
                </span>
              )}
            </div>
          </div>

          <div
            data-testid="mobile-deals-payout-box"
            data-tone={payoutBox.tone}
            className={`inline-flex flex-col items-end px-2.5 py-1 rounded-xl border leading-tight shrink-0 ${boxCls.container}`}
          >
            <span className={`text-[12.5px] font-bold whitespace-nowrap ${boxCls.amount}`}>
              {payoutBox.amountUsd !== null ? fmtSignedUsd(payoutBox.amountUsd, 2) : '—'}
            </span>
            {payoutBox.payoutUsd !== null && (
              <span className="text-[10px] m-text-muted whitespace-nowrap mt-0.5">
                {ms.portfolio.revenueShort} {fmtUsd(payoutBox.payoutUsd, 2)}
              </span>
            )}
          </div>
        </div>
      </button>
    );
  };

  return (
    <div data-testid="mobile-deals-screen" className="space-y-3">
      {/* Primary 3-way Segmented Filter: Open | Settling | Closed */}
      <div className="m-segment w-full grid grid-cols-3 text-xs tabular-nums">
        <button
          type="button"
          data-testid="mobile-deals-tab-open"
          onClick={() => setFilter('open')}
          className={`m-segment-btn py-2 px-1 whitespace-nowrap truncate ${filter === 'open' ? 'm-segment-btn-active' : ''}`}
        >
          {ms.deals.filterOpen} ({allOpen.length})
        </button>
        <button
          type="button"
          data-testid="mobile-deals-tab-settling"
          onClick={() => setFilter('settling')}
          className={`m-segment-btn py-2 px-1 whitespace-nowrap truncate ${filter === 'settling' ? 'm-segment-btn-active' : ''}`}
        >
          {ms.deals.filterUpcoming} ({allSettling.length})
        </button>
        <button
          type="button"
          data-testid="mobile-deals-tab-closed"
          onClick={() => setFilter('closed')}
          className={`m-segment-btn py-2 px-1 whitespace-nowrap truncate ${filter === 'closed' ? 'm-segment-btn-active' : ''}`}
        >
          {ms.deals.filterClosed} ({allClosed.length})
        </button>
      </div>

      {/* Strategy Filter Pills */}
      <div className="flex items-center gap-1.5 overflow-x-auto m-no-scrollbar py-0.5">
        <button
          type="button"
          onClick={() => setSelectedBotId('all')}
          className={`px-3 py-1.5 rounded-full text-xs font-semibold whitespace-nowrap shrink-0 ${
            selectedBotId === 'all' ? 'bg-blue-600 text-white' : 'm-card-sm m-text-sec'
          }`}
        >
          {hasMixedLive && !includeDryRun ? t.overview.realOnlyLabel : ms.deals.allStrategies}
        </button>
        {snapshot.bots.map((bot) => {
          const isDry = hasMixedLive && !isMicroLiveBot(bot);
          return (
            <button
              key={bot.id}
              type="button"
              onClick={() => setSelectedBotId(bot.id)}
              className={`px-3 py-1.5 rounded-full text-xs font-semibold whitespace-nowrap shrink-0 inline-flex items-center gap-1.5 ${
                selectedBotId === bot.id ? 'bg-blue-600 text-white' : 'm-card-sm m-text-sec'
              }`}
            >
              <span
                className="h-2 w-2 rounded-full shrink-0"
                style={{
                  backgroundColor: selectedBotId === bot.id ? '#ffffff' : bot.accent_color,
                }}
              />
              <span>{botName(bot.module_type, bot.name)}</span>
              {isDry && (
                <span className="px-1 rounded text-[9px] font-bold uppercase bg-amber-500/20 text-amber-600 dark:text-amber-300">
                  DRY
                </span>
              )}
            </button>
          );
        })}
        {hasMixedLive && selectedBotId === 'all' && (
          <button
            type="button"
            data-testid="mobile-deals-dryrun-toggle"
            onClick={() => setIncludeDryRun((v) => !v)}
            className={`px-2.5 py-1.5 rounded-full text-[11px] font-bold whitespace-nowrap shrink-0 ${
              includeDryRun ? 'm-pill-amber' : 'm-tile m-text-muted'
            }`}
          >
            {ms.portfolio.includeDryRun}
            {dryOpenCount > 0 ? ` (${dryOpenCount})` : ''}
          </button>
        )}
      </div>

      {/* Search bar */}
      <div className="relative">
        <Search size={15} className="absolute left-3.5 top-1/2 -translate-y-1/2 m-text-muted pointer-events-none" />
        <input
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={ms.deals.searchPlaceholder}
          className="m-input pl-9 pr-9"
        />
        {query && (
          <button
            type="button"
            onClick={() => setQuery('')}
            className="absolute right-3 top-1/2 -translate-y-1/2 p-1 rounded-full m-text-muted"
            aria-label="Очистить поиск"
          >
            <X size={14} />
          </button>
        )}
      </div>

      {/* List */}
      {filter === 'open' && (
        filteredOpen.length === 0 ? (
          <div className="m-card p-8 text-center text-xs m-text-muted">{ms.deals.emptyOpen}</div>
        ) : (
          <div className="space-y-2.5">{filteredOpen.map((p) => renderPositionCard(p, false))}</div>
        )
      )}

      {filter === 'settling' && (
        filteredSettling.length === 0 ? (
          <div className="m-card p-8 text-center text-xs m-text-muted">{ms.deals.emptyUpcoming}</div>
        ) : (
          <div className="space-y-2.5">
            {filteredSettling.map((p) => renderPositionCard(p, true))}
          </div>
        )
      )}

      {filter === 'closed' && (
        filteredClosed.length === 0 ? (
          <div className="m-card p-8 text-center text-xs m-text-muted">{ms.deals.emptyClosed}</div>
        ) : (
          <div className="space-y-2.5">
            {filteredClosed.slice(0, 80).map((row) => {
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
                <button
                  key={`c-${row.botId}-${pos.id}-${pos.closed_at}`}
                  type="button"
                  onClick={() => onSelectBot(row.botId)}
                  className="m-card-sm m-row-tap w-full p-3.5 text-left space-y-2 tabular-nums"
                >
                  <div className="flex items-center justify-between gap-2 text-[11px]">
                    <span className="inline-flex items-center gap-1.5 font-medium m-text-sec truncate">
                      <span
                        className="h-2 w-2 rounded-full shrink-0"
                        style={{ backgroundColor: row.botColor }}
                      />
                      <span className="truncate">{row.botName}</span>
                    </span>
                    <span className="text-[10.5px] m-text-muted shrink-0">{closedTime}</span>
                  </div>

                  <div className="flex items-start justify-between gap-2">
                    <div className="text-[13.5px] font-semibold leading-snug line-clamp-2 flex-1">
                      {titleText}
                    </div>
                    <span
                      className={`px-2 py-0.5 rounded-md text-[10px] font-bold shrink-0 ${outcomeBadgeClass(
                        pos.outcome
                      )}`}
                    >
                      {pos.outcome}
                    </span>
                  </div>

                  <div className="flex items-end justify-between gap-2.5 pt-0.5">
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span
                          className={`px-2 py-0.5 rounded-full text-[10px] font-bold truncate ${statusMeta.mobileClass}`}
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
                            <span className="font-medium m-text-sec">{fmtUsd(row.costUsd, 2)}</span>
                            {' · '}
                            <span>
                              {ms.portfolio.entryShort} {entryChanceLabel}
                            </span>
                          </>
                        ) : (
                          <>
                            {ms.portfolio.entryShort}{' '}
                            <span className="font-medium m-text-sec">{fmtUsd(row.costUsd, 2)}</span>
                          </>
                        )}
                      </div>
                    </div>

                    <div
                      data-testid="mobile-deals-closed-payout-box"
                      data-tone={payoutBox.tone}
                      className={`inline-flex flex-col items-end px-2.5 py-1 rounded-xl border leading-tight shrink-0 ${boxCls.container}`}
                    >
                      <span className={`text-[12.5px] font-bold whitespace-nowrap ${boxCls.amount}`}>
                        {payoutBox.amountUsd !== null ? fmtSignedUsd(payoutBox.amountUsd, 2) : '—'}
                      </span>
                      {payoutBox.payoutUsd !== null && (
                        <span className="text-[10px] m-text-muted whitespace-nowrap mt-0.5">
                          {ms.portfolio.revenueShort} {fmtUsd(payoutBox.payoutUsd, 2)}
                        </span>
                      )}
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        )
      )}
    </div>
  );
};
