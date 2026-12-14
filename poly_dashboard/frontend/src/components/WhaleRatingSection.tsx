import React, { useMemo, useState } from 'react';
import {
  AlertCircle,
  ArrowRight,
  Award,
  Check,
  CheckCircle2,
  Copy,
  Loader2,
  SlidersHorizontal,
  Trophy,
} from 'lucide-react';
import { toggleCopyWhale } from '../api';
import { useI18n } from '../i18n';
import type { DashboardSnapshot, WalletStat, WhaleTier } from '../types';
import {
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  pnlColorClass,
  shortAddress,
} from '../utils/format';
import { GlassTooltip } from './GlassTooltip';

export type WhaleSortKey = 'smart' | 'pnl' | 'roi' | 'turnover' | 'adj_wr' | 'slippage';
export type WhaleFilterKey = 'all' | 'sample' | 'live_ready' | 'low_sample' | 'losing';

function parseWhaleIdentity(w: WalletStat): { name: string; category: string } {
  const parts = String(w.label || '').split(' · ');
  const name = parts[0] || shortAddress(w.address);
  const category =
    w.category && w.category.trim().length > 0
      ? w.category.trim()
      : parts.length > 1
        ? parts.slice(1).join(' · ')
        : '';
  return { name, category };
}

function categoryPillClass(category: string): string {
  if (category.includes('Кибер')) {
    return 'bg-violet-500/15 text-violet-700 dark:text-violet-300 border-violet-400/30';
  }
  if (category.includes('Спорт')) {
    return 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-400/30';
  }
  if (category.includes('Событ')) {
    return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-400/30';
  }
  if (category.includes('Крипт')) {
    return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/30';
  }
  return 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border-slate-400/25';
}

function scoreBadgeClass(score: number, tier: WhaleTier): string {
  if (tier === 'top' || score >= 68) {
    return 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border-emerald-400/40';
  }
  if (tier === 'weak' || score < 38) {
    return 'bg-rose-500/20 text-rose-700 dark:text-rose-300 border-rose-400/40';
  }
  if (tier === 'unstable') {
    return 'bg-orange-500/20 text-orange-700 dark:text-orange-300 border-orange-400/40';
  }
  return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-400/35';
}

function tierBadgeMeta(
  tier: WhaleTier,
  wr: {
    tierTop: string;
    tierLowSample: string;
    tierUnstable: string;
    tierWeak: string;
  }
): { label: string; dot: string; cls: string } {
  switch (tier) {
    case 'top':
      return {
        label: wr.tierTop,
        dot: 'bg-emerald-400',
        cls: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300 border-emerald-400/30',
      };
    case 'unstable':
      return {
        label: wr.tierUnstable,
        dot: 'bg-orange-400',
        cls: 'bg-orange-500/12 text-orange-700 dark:text-orange-300 border-orange-400/30',
      };
    case 'weak':
      return {
        label: wr.tierWeak,
        dot: 'bg-rose-400',
        cls: 'bg-rose-500/12 text-rose-700 dark:text-rose-300 border-rose-400/30',
      };
    default:
      return {
        label: wr.tierLowSample,
        dot: 'bg-amber-400',
        cls: 'bg-amber-500/12 text-amber-700 dark:text-amber-300 border-amber-400/30',
      };
  }
}

function formatSignedPts(v: number): string {
  return `${v >= 0 ? '+' : ''}${v.toFixed(1)}`;
}

function buildBreakdownTooltip(
  w: WalletStat,
  wr: {
    tipBase: string;
    tipWr: string;
    tipRoi: string;
    tipPnlTurn: string;
    tipSlip: string;
    tipSampleWeight: string;
    marketsWord: string;
  }
): string {
  const bd = w.score_breakdown;
  if (!bd) {
    return `Whale Score: ${(w.whale_score ?? 45).toFixed(1)} / 100`;
  }
  const swPct = Math.round((bd.sample_weight ?? 0) * 100);
  return [
    `${wr.tipBase}: ${bd.base.toFixed(1)}`,
    `${wr.tipWr}: ${formatSignedPts(bd.win_rate)} (${bd.adjusted_win_rate_pct.toFixed(1)}%)`,
    `${wr.tipRoi}: ${formatSignedPts(bd.roi)}`,
    `${wr.tipPnlTurn}: ${formatSignedPts(bd.pnl_turnover)}`,
    `${wr.tipSlip}: ${formatSignedPts(bd.slippage)}`,
    `${wr.tipSampleWeight}: ${swPct}% (${bd.closed_markets} ${wr.marketsWord})`,
  ].join(' · ');
}

function effectiveTier(w: WalletStat): WhaleTier {
  if (w.whale_tier === 'top' || w.whale_tier === 'low_sample' || w.whale_tier === 'unstable' || w.whale_tier === 'weak') {
    return w.whale_tier;
  }
  return 'low_sample';
}

function effectiveClosedMarkets(w: WalletStat): number {
  return w.closed_markets ?? w.closed_positions_count ?? w.wins + w.losses;
}

/* -------------------------------------------------------------------------
 * Compact Top-3 Whales Widget for PolyCopy Overview tab
 * ------------------------------------------------------------------------- */

interface TopWhalesPreviewCardProps {
  wallets: WalletStat[];
  onOpenFullRating: () => void;
}

export const TopWhalesPreviewCard: React.FC<TopWhalesPreviewCardProps> = ({
  wallets,
  onOpenFullRating,
}) => {
  const { t } = useI18n();
  const wr = t.whaleRating;

  const sortedTop = useMemo(() => {
    return [...wallets]
      .sort((a, b) => (b.whale_score ?? 0) - (a.whale_score ?? 0) || b.realized_pnl_usd - a.realized_pnl_usd)
      .slice(0, 3);
  }, [wallets]);

  const liveReadyCount = useMemo(
    () => wallets.filter((w) => effectiveTier(w) === 'top').length,
    [wallets]
  );
  const weakCount = useMemo(
    () => wallets.filter((w) => effectiveTier(w) === 'weak').length,
    [wallets]
  );

  return (
    <section className="glass-card p-5 space-y-4">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <div className="h-9 w-9 rounded-xl bg-amber-500/15 border border-amber-400/30 text-amber-600 dark:text-amber-300 flex items-center justify-center shrink-0">
            <Award size={18} />
          </div>
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {wr.topWidgetTitle}
              </h3>
              <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-400/30 tabular-nums">
                {wr.summaryLiveReady}: {liveReadyCount}
              </span>
              {weakCount > 0 && (
                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-400/30 tabular-nums">
                  {wr.summaryWeak}: {weakCount}
                </span>
              )}
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              {wr.topWidgetSubtitle}
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={onOpenFullRating}
          data-testid="open-full-whale-rating-btn"
          className="self-start sm:self-center inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white shadow-sm shadow-blue-600/25 transition-colors focus:outline-none shrink-0"
        >
          <Trophy size={14} />
          <span>
            {wr.openFullRating} ({wallets.length})
          </span>
          <ArrowRight size={14} />
        </button>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-3 tabular-nums">
        {sortedTop.map((w, idx) => {
          const { name, category } = parseWhaleIdentity(w);
          const score = w.whale_score ?? 45.0;
          const tier = effectiveTier(w);
          const tm = tierBadgeMeta(tier, wr);
          const closedMkts = effectiveClosedMarkets(w);
          const roi = w.roi_pct;

          return (
            <div
              key={w.address}
              className="p-4 rounded-2xl bg-white/55 dark:bg-white/[0.045] border border-white/80 dark:border-white/10 flex flex-col justify-between gap-3"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <span className="inline-flex items-center justify-center h-5 w-5 rounded-full text-[10px] font-bold bg-slate-200/80 dark:bg-white/10 text-slate-700 dark:text-slate-200 shrink-0">
                      #{idx + 1}
                    </span>
                    <span className="font-bold text-sm text-slate-900 dark:text-white truncate">
                      {name}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 mt-1.5">
                    {category && (
                      <span
                        className={`inline-flex px-1.5 py-0.5 rounded-md text-[10px] font-medium border ${categoryPillClass(
                          category
                        )}`}
                      >
                        {category}
                      </span>
                    )}
                    <span
                      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[10px] font-semibold border ${tm.cls}`}
                    >
                      <span className={`h-1.5 w-1.5 rounded-full ${tm.dot}`} />
                      {tm.label}
                    </span>
                  </div>
                </div>

                <div
                  className={`px-2.5 py-1 rounded-xl text-sm font-extrabold border shrink-0 ${scoreBadgeClass(
                    score,
                    tier
                  )}`}
                >
                  {score.toFixed(0)}
                </div>
              </div>

              <div className="grid grid-cols-3 gap-2 pt-2 border-t border-slate-200/60 dark:border-white/10 text-[11px]">
                <div>
                  <div className="text-slate-400">{t.botDetail.realizedShort}</div>
                  <div className={`font-bold ${pnlColorClass(w.realized_pnl_usd)}`}>
                    {fmtSignedUsd(w.realized_pnl_usd)}
                  </div>
                </div>
                <div>
                  <div className="text-slate-400">ROI</div>
                  <div
                    className={`font-bold ${
                      roi !== null && roi !== undefined
                        ? pnlColorClass(roi)
                        : 'text-slate-400'
                    }`}
                  >
                    {roi !== null && roi !== undefined ? fmtSignedPct(roi) : '—'}
                  </div>
                </div>
                <div>
                  <div className="text-slate-400">W/L</div>
                  <div className="font-semibold text-slate-800 dark:text-slate-100">
                    {w.wins}W/{w.losses}L{' '}
                    <span className="text-[10px] text-slate-400">({closedMkts})</span>
                  </div>
                </div>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
};

/* -------------------------------------------------------------------------
 * Full «Рейтинг китов» Section (Desktop Table + Mobile Cards + Controls)
 * ------------------------------------------------------------------------- */

interface WhaleRatingSectionProps {
  botId: string;
  wallets: WalletStat[];
  onSnapshotUpdated?: (snapshot: DashboardSnapshot) => void;
  onSnapshotRefresh?: () => void;
}

export const WhaleRatingSection: React.FC<WhaleRatingSectionProps> = ({
  botId,
  wallets,
  onSnapshotUpdated,
  onSnapshotRefresh,
}) => {
  const { t } = useI18n();
  const wr = t.whaleRating;

  const [sortBy, setSortBy] = useState<WhaleSortKey>('smart');
  const [filterBy, setFilterBy] = useState<WhaleFilterKey>('all');
  const [copiedAddr, setCopiedAddr] = useState<string | null>(null);
  const [togglingAddr, setTogglingAddr] = useState<string | null>(null);
  const [optimisticActive, setOptimisticActive] = useState<Record<string, boolean>>({});
  const [toast, setToast] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const handleCopy = (addr: string) => {
    navigator.clipboard?.writeText(addr);
    setCopiedAddr(addr);
    setTimeout(() => setCopiedAddr(null), 1500);
  };

  const handleToggleWhale = async (w: WalletStat) => {
    const addr = w.address.toLowerCase();
    const curActive = optimisticActive[addr] ?? w.is_active;
    const nextActive = !curActive;

    setTogglingAddr(addr);
    setOptimisticActive((prev) => ({ ...prev, [addr]: nextActive }));
    setToast(null);
    try {
      const res = await toggleCopyWhale(botId, addr, nextActive);
      if (res.snapshot && onSnapshotUpdated) {
        onSnapshotUpdated(res.snapshot);
      } else {
        onSnapshotRefresh?.();
      }
      setOptimisticActive((prev) => {
        const copy = { ...prev };
        delete copy[addr];
        return copy;
      });
      const { name } = parseWhaleIdentity(w);
      setToast({
        kind: 'ok',
        text: `${name}: ${nextActive ? wr.statusActive : wr.statusPaused} — ${wr.toggleActiveNote}`,
      });
    } catch (err) {
      setOptimisticActive((prev) => {
        const copy = { ...prev };
        delete copy[addr];
        return copy;
      });
      setToast({
        kind: 'err',
        text: `${wr.toggleError}: ${err instanceof Error ? err.message : ''}`,
      });
    } finally {
      setTogglingAddr(null);
    }
  };

  const filterCounts = useMemo(() => {
    let sample = 0;
    let liveReady = 0;
    let lowSample = 0;
    let losing = 0;
    let activeCnt = 0;
    let weakCnt = 0;
    for (const w of wallets) {
      const cm = effectiveClosedMarkets(w);
      const tier = effectiveTier(w);
      const isAct = optimisticActive[w.address.toLowerCase()] ?? w.is_active;
      if (isAct) activeCnt += 1;
      if (cm >= 5) sample += 1;
      if (tier === 'top') liveReady += 1;
      if (tier === 'low_sample') lowSample += 1;
      if (tier === 'weak') weakCnt += 1;
      if (w.realized_pnl_usd < -0.005) losing += 1;
    }
    return {
      all: wallets.length,
      sample,
      live_ready: liveReady,
      low_sample: lowSample,
      losing,
      activeCnt,
      weakCnt,
    };
  }, [wallets, optimisticActive]);

  const visibleWallets = useMemo(() => {
    const filtered = wallets.filter((w) => {
      const cm = effectiveClosedMarkets(w);
      const tier = effectiveTier(w);
      switch (filterBy) {
        case 'sample':
          return cm >= 5;
        case 'live_ready':
          return tier === 'top';
        case 'low_sample':
          return tier === 'low_sample';
        case 'losing':
          return w.realized_pnl_usd < -0.005;
        default:
          return true;
      }
    });

    const sorted = [...filtered];
    sorted.sort((a, b) => {
      switch (sortBy) {
        case 'pnl':
          return b.realized_pnl_usd - a.realized_pnl_usd || (b.whale_score ?? 0) - (a.whale_score ?? 0);
        case 'roi': {
          const ra = a.roi_pct ?? -9999;
          const rb = b.roi_pct ?? -9999;
          return rb - ra || (b.whale_score ?? 0) - (a.whale_score ?? 0);
        }
        case 'turnover': {
          const ta = a.closed_turnover_usd ?? 0;
          const tb = b.closed_turnover_usd ?? 0;
          return tb - ta || b.buys - a.buys;
        }
        case 'adj_wr': {
          const wa = a.adjusted_win_rate_pct ?? 50;
          const wb = b.adjusted_win_rate_pct ?? 50;
          return wb - wa || (b.whale_score ?? 0) - (a.whale_score ?? 0);
        }
        case 'slippage': {
          // Lower slippage is better; wallets with buys first
          const sa = a.avg_buy_slippage_pct !== null && a.buys > 0 ? a.avg_buy_slippage_pct : 9999;
          const sb = b.avg_buy_slippage_pct !== null && b.buys > 0 ? b.avg_buy_slippage_pct : 9999;
          return sa - sb || a.skip_slippage - b.skip_slippage;
        }
        default:
          return (
            (b.whale_score ?? 0) - (a.whale_score ?? 0) ||
            b.realized_pnl_usd - a.realized_pnl_usd ||
            effectiveClosedMarkets(b) - effectiveClosedMarkets(a)
          );
      }
    });
    return sorted;
  }, [wallets, filterBy, sortBy]);

  const sortOptions: Array<{ key: WhaleSortKey; label: string }> = [
    { key: 'smart', label: wr.sortSmart },
    { key: 'pnl', label: wr.sortPnl },
    { key: 'roi', label: wr.sortRoi },
    { key: 'turnover', label: wr.sortTurnover },
    { key: 'adj_wr', label: wr.sortAdjWr },
    { key: 'slippage', label: wr.sortSlippage },
  ];

  const filterOptions: Array<{ key: WhaleFilterKey; label: string; count: number }> = [
    { key: 'all', label: wr.filterAll, count: filterCounts.all },
    { key: 'sample', label: wr.filterSample, count: filterCounts.sample },
    { key: 'live_ready', label: wr.filterLiveReady, count: filterCounts.live_ready },
    { key: 'low_sample', label: wr.filterLowSample, count: filterCounts.low_sample },
    { key: 'losing', label: wr.filterLosing, count: filterCounts.losing },
  ];

  return (
    <section className="glass-card overflow-hidden" data-testid="whale-rating-section">
      {/* Header + Summary Badges */}
      <div className="p-5 border-b border-slate-200/60 dark:border-white/10 space-y-4">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
          <div className="flex items-start gap-3">
            <div className="h-10 w-10 rounded-xl bg-amber-500/15 border border-amber-400/30 text-amber-600 dark:text-amber-300 flex items-center justify-center shrink-0">
              <Trophy size={19} />
            </div>
            <div>
              <h3 className="text-base sm:text-lg font-bold text-slate-900 dark:text-white">
                {wr.title} ({wallets.length})
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 leading-relaxed">
                {wr.subtitle}
              </p>
            </div>
          </div>

          {/* Mini summary pills */}
          <div className="flex flex-wrap items-center gap-2 text-[11px] tabular-nums">
            <span className="px-2.5 py-1 rounded-xl bg-white/55 dark:bg-white/[0.05] border border-slate-200/70 dark:border-white/10 text-slate-700 dark:text-slate-200 font-semibold">
              {wr.summaryActive}: <strong>{filterCounts.activeCnt}/{wallets.length}</strong>
            </span>
            <span className="px-2.5 py-1 rounded-xl bg-emerald-500/12 border border-emerald-400/30 text-emerald-700 dark:text-emerald-300 font-semibold">
              {wr.summaryLiveReady}: <strong>{filterCounts.live_ready}</strong>
            </span>
            <span className="px-2.5 py-1 rounded-xl bg-amber-500/12 border border-amber-400/30 text-amber-700 dark:text-amber-300 font-semibold">
              {wr.summaryLowSample}: <strong>{filterCounts.low_sample}</strong>
            </span>
            <span className="px-2.5 py-1 rounded-xl bg-rose-500/12 border border-rose-400/30 text-rose-700 dark:text-rose-300 font-semibold">
              {wr.summaryWeak}: <strong>{filterCounts.weakCnt}</strong>
            </span>
          </div>
        </div>

        {/* Toast feedback for whale toggle */}
        {toast && (
          <div
            className={`px-3.5 py-2.5 rounded-xl text-xs flex items-center gap-2 border ${
              toast.kind === 'ok'
                ? 'bg-emerald-500/15 border-emerald-400/35 text-emerald-800 dark:text-emerald-200'
                : 'bg-rose-500/15 border-rose-400/35 text-rose-800 dark:text-rose-200'
            }`}
          >
            {toast.kind === 'ok' ? (
              <CheckCircle2 size={14} className="shrink-0 text-emerald-500" />
            ) : (
              <AlertCircle size={14} className="shrink-0 text-rose-500" />
            )}
            <span>{toast.text}</span>
          </div>
        )}

        {/* Quick Filter Chips */}
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Whale filters">
          {filterOptions.map((opt) => {
            const active = filterBy === opt.key;
            return (
              <button
                key={opt.key}
                type="button"
                onClick={() => setFilterBy(opt.key)}
                data-testid={`whale-filter-${opt.key}`}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-semibold border transition-all focus:outline-none ${
                  active
                    ? 'bg-blue-600 text-white border-blue-500 shadow-sm shadow-blue-600/20'
                    : 'bg-white/55 dark:bg-white/[0.045] text-slate-600 dark:text-slate-300 border-slate-200/75 dark:border-white/10 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                <span>{opt.label}</span>
                <span
                  className={`px-1.5 py-0.5 rounded-full text-[10px] tabular-nums ${
                    active
                      ? 'bg-white/20 text-white'
                      : 'bg-slate-200/70 dark:bg-white/10 text-slate-600 dark:text-slate-300'
                  }`}
                >
                  {opt.count}
                </span>
              </button>
            );
          })}
        </div>

        {/* Sort Switcher */}
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
            <SlidersHorizontal size={12} />
            {wr.sortLabel}:
          </span>
          <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/55 dark:bg-white/[0.06] border border-white/70 dark:border-white/10 text-xs">
            {sortOptions.map((opt) => {
              const active = sortBy === opt.key;
              return (
                <button
                  key={opt.key}
                  type="button"
                  onClick={() => setSortBy(opt.key)}
                  data-testid={`whale-sort-${opt.key}`}
                  className={`px-2.5 py-1 rounded-lg font-medium transition-all focus:outline-none ${
                    active
                      ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* Empty Filter State */}
      {visibleWallets.length === 0 ? (
        <div className="py-12 px-6 text-center text-xs text-slate-500 dark:text-slate-400">
          {wr.emptyFilter}
        </div>
      ) : (
        <>
          {/* DESKTOP 8-COLUMN TABLE (md+) */}
          <div className="hidden md:block overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-slate-200/60 dark:border-white/10 text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                  <th className="py-2.5 px-3">{wr.colRankWhale}</th>
                  <th className="py-2.5 px-2">{wr.colRating}</th>
                  <th className="py-2.5 px-2 text-right">{wr.colTurnoverDeals}</th>
                  <th className="py-2.5 px-2 text-right">{wr.colWinRate}</th>
                  <th className="py-2.5 px-2 text-right">{wr.colRoi}</th>
                  <th className="py-2.5 px-2 text-right">{wr.colSlippage}</th>
                  <th className="py-2.5 px-2 text-right">{wr.colPnlSplit}</th>
                  <th className="py-2.5 px-3 text-right">{wr.colControl}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] tabular-nums">
                {visibleWallets.map((w, idx) => {
                  const addr = w.address.toLowerCase();
                  const { name, category } = parseWhaleIdentity(w);
                  const score = w.whale_score ?? 45.0;
                  const tier = effectiveTier(w);
                  const tm = tierBadgeMeta(tier, wr);
                  const closedMkts = effectiveClosedMarkets(w);
                  const closedTurn = w.closed_turnover_usd ?? 0;
                  const roi = w.roi_pct;
                  const adjWr = w.adjusted_win_rate_pct ?? 50.0;
                  const slipShare = w.skip_slippage_share_pct ?? 0;
                  const isActive = optimisticActive[addr] ?? w.is_active;
                  const isBusy = togglingAddr === addr;
                  const tipText = buildBreakdownTooltip(w, wr);

                  return (
                    <tr
                      key={w.address}
                      className={`hover:bg-white/45 dark:hover:bg-white/[0.04] transition-colors ${
                        !isActive ? 'opacity-65' : ''
                      }`}
                    >
                      {/* 1. # + Whale */}
                      <td className="py-2.5 px-3">
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 inline-flex items-center justify-center h-5 min-w-[20px] px-1 rounded-md text-[10px] font-bold bg-slate-200/75 dark:bg-white/10 text-slate-700 dark:text-slate-200 shrink-0">
                            {idx + 1}
                          </span>
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-1">
                              <span className="font-semibold text-slate-900 dark:text-white leading-tight">
                                {name}
                              </span>
                              {category && (
                                <span
                                  className={`inline-flex px-1.5 py-0.5 rounded-md text-[10px] font-medium border leading-none ${categoryPillClass(
                                    category
                                  )}`}
                                >
                                  {category}
                                </span>
                              )}
                            </div>
                            <button
                              type="button"
                              onClick={() => handleCopy(w.address)}
                              className="inline-flex items-center gap-1 text-[10px] font-mono text-slate-500 hover:text-blue-400 mt-0.5"
                              title={w.address}
                            >
                              <span>{shortAddress(w.address)}</span>
                              {copiedAddr === w.address ? (
                                <Check size={10} className="text-emerald-500" />
                              ) : (
                                <Copy size={10} />
                              )}
                            </button>
                          </div>
                        </div>
                      </td>

                      {/* 2. Rating (0-100 badge + ? tooltip + Tier pill stacked cleanly for 1280px fit) */}
                      <td className="py-2.5 px-2">
                        <div className="flex flex-col items-start gap-1">
                          <div className="flex items-center gap-1.5">
                            <span
                              className={`inline-flex items-center justify-center min-w-[34px] px-1.5 py-0.5 rounded-lg text-xs font-extrabold border ${scoreBadgeClass(
                                score,
                                tier
                              )}`}
                            >
                              {score.toFixed(0)}
                            </span>
                            <GlassTooltip text={tipText} maxWidth={290} />
                          </div>
                          <span
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-semibold border whitespace-nowrap leading-none ${tm.cls}`}
                          >
                            <span className={`h-1.5 w-1.5 rounded-full ${tm.dot}`} />
                            {tm.label}
                          </span>
                        </div>
                      </td>

                      {/* 3. Turnover / Deals */}
                      <td className="py-2.5 px-2 text-right">
                        <div className="font-semibold text-slate-900 dark:text-white">
                          {closedTurn > 0 ? fmtUsd(closedTurn, 0) : '$0'}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                          {closedMkts} {wr.marketsWord} · {w.buys} {wr.buysWord}
                        </div>
                      </td>

                      {/* 4. Win Rate (W/L, raw %, adjusted WR) */}
                      <td className="py-2.5 px-2 text-right">
                        <div className="font-semibold text-slate-800 dark:text-slate-100 whitespace-nowrap">
                          <span className="text-emerald-600 dark:text-emerald-400">{w.wins}W</span>
                          {' / '}
                          <span className="text-rose-600 dark:text-rose-400">{w.losses}L</span>
                          {w.wins + w.losses > 0 && (
                            <span className="text-[10px] text-slate-500 dark:text-slate-400 ml-1">
                              ({w.win_rate_pct.toFixed(0)}%)
                            </span>
                          )}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                          {wr.adjWrPrefix} {adjWr.toFixed(1)}%
                        </div>
                      </td>

                      {/* 5. ROI % */}
                      <td className="py-2.5 px-2 text-right font-bold whitespace-nowrap">
                        {roi !== null && roi !== undefined ? (
                          <span className={pnlColorClass(roi)}>{fmtSignedPct(roi)}</span>
                        ) : (
                          <span className="text-slate-400 font-normal">—</span>
                        )}
                      </td>

                      {/* 6. Slippage */}
                      <td className="py-2.5 px-2 text-right">
                        <div
                          className={`font-semibold whitespace-nowrap ${
                            w.avg_buy_slippage_pct === null
                              ? 'text-slate-400 font-normal'
                              : w.avg_buy_slippage_pct > 1.5
                                ? 'text-rose-600 dark:text-rose-400'
                                : w.avg_buy_slippage_pct <= 0
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : 'text-slate-700 dark:text-slate-200'
                          }`}
                        >
                          {w.avg_buy_slippage_pct !== null
                            ? `${w.avg_buy_slippage_pct >= 0 ? '+' : ''}${w.avg_buy_slippage_pct.toFixed(2)}%`
                            : '—'}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                          {wr.skipsWord}:{' '}
                          <span
                            className={
                              w.skip_slippage >= 3
                                ? 'text-amber-600 dark:text-amber-400 font-semibold'
                                : ''
                            }
                          >
                            {w.skip_slippage}
                          </span>
                          {w.skip_slippage > 0 ? ` (${slipShare.toFixed(0)}%)` : ''}
                        </div>
                      </td>

                      {/* 7. Realized / Unrealized PnL */}
                      <td className="py-2.5 px-2 text-right">
                        <div className={`font-bold whitespace-nowrap ${pnlColorClass(w.realized_pnl_usd)}`}>
                          {fmtSignedUsd(w.realized_pnl_usd)}
                        </div>
                        <div className="text-[10px] text-slate-500 dark:text-slate-400 whitespace-nowrap">
                          {t.botDetail.openShort}:{' '}
                          <span className={w.unrealized_pnl_usd !== 0 ? pnlColorClass(w.unrealized_pnl_usd) : ''}>
                            {fmtSignedUsd(w.unrealized_pnl_usd)}
                          </span>
                          {w.open_positions_count > 0 ? ` (${w.open_positions_count})` : ''}
                        </div>
                      </td>

                      {/* 8. Control Toggle (Активен / Пауза) */}
                      <td className="py-2.5 px-3 text-right">
                        <button
                          type="button"
                          role="switch"
                          aria-checked={isActive}
                          disabled={isBusy}
                          onClick={() => handleToggleWhale(w)}
                          data-testid={`whale-toggle-${addr}`}
                          className={`inline-flex items-center gap-1.5 px-2 py-1 rounded-xl text-[11px] font-semibold border transition-all focus:outline-none disabled:opacity-60 whitespace-nowrap ${
                            isActive
                              ? 'bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-700 dark:text-emerald-300 border-emerald-400/35'
                              : 'bg-slate-200/70 dark:bg-white/[0.06] hover:bg-slate-200 dark:hover:bg-white/10 text-slate-600 dark:text-slate-400 border-slate-300/70 dark:border-white/15'
                          }`}
                        >
                          {isBusy ? (
                            <Loader2 size={12} className="animate-spin" />
                          ) : (
                            <span
                              className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors shrink-0 ${
                                isActive ? 'bg-emerald-500' : 'bg-slate-400/60 dark:bg-slate-600'
                              }`}
                            >
                              <span
                                className={`inline-block h-3 w-3 transform rounded-full bg-white shadow transition-transform ${
                                  isActive ? 'translate-x-3.5' : 'translate-x-0.5'
                                }`}
                              />
                            </span>
                          )}
                          <span>{isActive ? wr.statusActive : wr.statusPaused}</span>
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* MOBILE CARD LIST (< md, e.g. 390x844 — zero horizontal overflow) */}
          <div className="md:hidden divide-y divide-slate-200/60 dark:divide-white/10 tabular-nums">
            {visibleWallets.map((w, idx) => {
              const addr = w.address.toLowerCase();
              const { name, category } = parseWhaleIdentity(w);
              const score = w.whale_score ?? 45.0;
              const tier = effectiveTier(w);
              const tm = tierBadgeMeta(tier, wr);
              const closedMkts = effectiveClosedMarkets(w);
              const closedTurn = w.closed_turnover_usd ?? 0;
              const roi = w.roi_pct;
              const adjWr = w.adjusted_win_rate_pct ?? 50.0;
              const slipShare = w.skip_slippage_share_pct ?? 0;
              const isActive = optimisticActive[addr] ?? w.is_active;
              const isBusy = togglingAddr === addr;
              const tipText = buildBreakdownTooltip(w, wr);

              return (
                <div
                  key={w.address}
                  className={`p-4 space-y-3 ${!isActive ? 'opacity-70' : ''}`}
                >
                  {/* Card Top Row: Rank + Name + Score */}
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="inline-flex items-center justify-center h-5 min-w-[22px] px-1 rounded-md text-[10px] font-bold bg-slate-200/80 dark:bg-white/10 text-slate-700 dark:text-slate-200">
                          #{idx + 1}
                        </span>
                        <span className="font-bold text-sm text-slate-900 dark:text-white truncate">
                          {name}
                        </span>
                        {category && (
                          <span
                            className={`inline-flex px-1.5 py-0.5 rounded-md text-[10px] font-medium border ${categoryPillClass(
                              category
                            )}`}
                          >
                            {category}
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() => handleCopy(w.address)}
                        className="inline-flex items-center gap-1 text-[11px] font-mono text-slate-500 mt-1"
                      >
                        <span>{shortAddress(w.address)}</span>
                        {copiedAddr === w.address ? (
                          <Check size={11} className="text-emerald-500" />
                        ) : (
                          <Copy size={11} />
                        )}
                      </button>
                    </div>

                    <div className="flex items-center gap-1.5 shrink-0">
                      <GlassTooltip text={tipText} maxWidth={270} />
                      <span
                        className={`inline-flex items-center justify-center min-w-[40px] px-2 py-1 rounded-xl text-sm font-extrabold border ${scoreBadgeClass(
                          score,
                          tier
                        )}`}
                      >
                        {score.toFixed(0)}
                      </span>
                    </div>
                  </div>

                  {/* Tier Pill + Toggle Row */}
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-semibold border ${tm.cls}`}
                    >
                      <span className={`h-1.5 w-1.5 rounded-full ${tm.dot}`} />
                      {tm.label}
                    </span>

                    <button
                      type="button"
                      role="switch"
                      aria-checked={isActive}
                      disabled={isBusy}
                      onClick={() => handleToggleWhale(w)}
                      data-testid={`whale-toggle-mobile-${addr}`}
                      className={`inline-flex items-center gap-2 px-2.5 py-1 rounded-xl text-[11px] font-semibold border transition-all focus:outline-none ${
                        isActive
                          ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/35'
                          : 'bg-slate-200/70 dark:bg-white/[0.06] text-slate-600 dark:text-slate-400 border-slate-300/70 dark:border-white/15'
                      }`}
                    >
                      {isBusy ? (
                        <Loader2 size={12} className="animate-spin" />
                      ) : (
                        <span
                          className={`relative inline-flex h-4 w-7 items-center rounded-full ${
                            isActive ? 'bg-emerald-500' : 'bg-slate-400/60 dark:bg-slate-600'
                          }`}
                        >
                          <span
                            className={`inline-block h-3 w-3 transform rounded-full bg-white shadow ${
                              isActive ? 'translate-x-3.5' : 'translate-x-0.5'
                            }`}
                          />
                        </span>
                      )}
                      <span>{isActive ? wr.statusActive : wr.statusPaused}</span>
                    </button>
                  </div>

                  {/* 2x3 KPI Grid */}
                  <div className="grid grid-cols-3 gap-2 text-[11px] pt-1">
                    <div className="p-2 rounded-xl bg-white/45 dark:bg-white/[0.035] border border-white/70 dark:border-white/10">
                      <div className="text-[10px] text-slate-400">{wr.colPnlSplit}</div>
                      <div className={`font-bold ${pnlColorClass(w.realized_pnl_usd)}`}>
                        {fmtSignedUsd(w.realized_pnl_usd)}
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {t.botDetail.openShort} {fmtSignedUsd(w.unrealized_pnl_usd)}
                      </div>
                    </div>

                    <div className="p-2 rounded-xl bg-white/45 dark:bg-white/[0.035] border border-white/70 dark:border-white/10">
                      <div className="text-[10px] text-slate-400">{wr.colRoi}</div>
                      <div
                        className={`font-bold ${
                          roi !== null && roi !== undefined ? pnlColorClass(roi) : 'text-slate-400'
                        }`}
                      >
                        {roi !== null && roi !== undefined ? fmtSignedPct(roi) : '—'}
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {closedTurn > 0 ? fmtUsd(closedTurn, 0) : '$0'}
                      </div>
                    </div>

                    <div className="p-2 rounded-xl bg-white/45 dark:bg-white/[0.035] border border-white/70 dark:border-white/10">
                      <div className="text-[10px] text-slate-400">{wr.colWinRate}</div>
                      <div className="font-semibold text-slate-800 dark:text-slate-100">
                        {w.wins}W/{w.losses}L
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {wr.adjWrPrefix} {adjWr.toFixed(0)}%
                      </div>
                    </div>

                    <div className="p-2 rounded-xl bg-white/45 dark:bg-white/[0.035] border border-white/70 dark:border-white/10 col-span-2">
                      <div className="text-[10px] text-slate-400">{wr.colTurnoverDeals}</div>
                      <div className="font-semibold text-slate-800 dark:text-slate-100">
                        {closedMkts} {wr.marketsWord} · {w.buys} {wr.buysWord}
                      </div>
                    </div>

                    <div className="p-2 rounded-xl bg-white/45 dark:bg-white/[0.035] border border-white/70 dark:border-white/10">
                      <div className="text-[10px] text-slate-400">Slippage</div>
                      <div className="font-semibold text-slate-800 dark:text-slate-100">
                        {w.avg_buy_slippage_pct !== null
                          ? `${w.avg_buy_slippage_pct >= 0 ? '+' : ''}${w.avg_buy_slippage_pct.toFixed(2)}%`
                          : '—'}
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {wr.skipsWord} {w.skip_slippage}
                        {w.skip_slippage > 0 ? ` (${slipShare.toFixed(0)}%)` : ''}
                      </div>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
};
