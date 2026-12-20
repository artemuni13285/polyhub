import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, ArrowDown, ArrowUp, ArrowUpDown, Clock, Search } from 'lucide-react';
import { useI18n } from '../i18n';
import type { BotData, PositionItem } from '../types';
import {
  fmtPrice,
  fmtSignedPct,
  fmtSignedUsd,
  fmtUsd,
  outcomeBadgeClass,
  pnlColorClass,
} from '../utils/format';
import {
  comparePositionsBySettlement,
  fmtCountdown,
  fmtSettlementTooltip,
  fmtTzShortEstimate,
  getLivePhase,
  getPositionMtmPnl,
  getSecondsToEnd,
  isSettlementDelayed,
  resolveOutcomeHint,
} from '../utils/settlement';

export const SettlementCell: React.FC<{ pos: PositionItem; nowMs: number }> = ({
  pos,
  nowMs,
}) => {
  const { t, locale, timezone, tzShort } = useI18n();
  const phase = getLivePhase(pos.settlement, nowMs);
  const delayed = isSettlementDelayed(pos.settlement, nowMs);
  const secToEnd = getSecondsToEnd(pos.settlement, nowMs);
  const shortEst = fmtTzShortEstimate(pos.settlement, nowMs, t, locale, timezone);
  const tooltip = fmtSettlementTooltip(pos.settlement, nowMs, t, locale, timezone, tzShort);

  return (
    <div title={tooltip} className="inline-flex flex-col items-end cursor-help tabular-nums">
      {phase === 'awaiting_oracle' && delayed ? (
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-400/30">
          <AlertTriangle size={10} />
          {t.status.settlingDelayed}
        </span>
      ) : phase === 'awaiting_oracle' ? (
        <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/30">
          <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
          {t.status.settling}
        </span>
      ) : phase === 'in_progress' ? (
        <span className="inline-flex items-center gap-1 font-semibold text-slate-900 dark:text-white">
          <Clock size={11} className="text-sky-500 dark:text-sky-400 shrink-0" />
          {fmtCountdown(secToEnd, t)}
        </span>
      ) : (
        <span className="text-slate-400 dark:text-slate-500 font-medium">{t.status.tbd}</span>
      )}
      {phase !== 'unknown' && (
        <span className="text-[10px] text-slate-500 dark:text-slate-400 mt-0.5">
          {shortEst}
        </span>
      )}
    </div>
  );
};

interface OpenPositionsTableProps {
  positions: PositionItem[];
  bots?: BotData[];
  nowMs: number;
  showBotFilter?: boolean;
  onSelectBot?: (botId: string) => void;
  title?: string;
  dryRunToggle?: {
    included: boolean;
    dryCount: number;
    onToggle: () => void;
  };
}

export const OpenPositionsTable: React.FC<OpenPositionsTableProps> = ({
  positions,
  bots = [],
  nowMs,
  showBotFilter = true,
  onSelectBot,
  title,
  dryRunToggle,
}) => {
  const { t, tzShort, botName } = useI18n();
  const [selectedBot, setSelectedBot] = useState<string>('all');
  const [query, setQuery] = useState('');
  const [settlementSort, setSettlementSort] = useState<'none' | 'asc' | 'desc'>('asc');

  useEffect(() => {
    if (selectedBot !== 'all' && !bots.some((b) => b.id === selectedBot)) {
      setSelectedBot('all');
    }
  }, [bots, selectedBot]);

  const toggleSort = () => {
    setSettlementSort((prev) => (prev === 'asc' ? 'desc' : 'asc'));
  };

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = positions.filter((p) => {
      if (selectedBot !== 'all' && p.bot_id !== selectedBot) return false;
      if (!q) return true;
      return (
        (p.market_label || '').toLowerCase().includes(q) ||
        (p.city || '').toLowerCase().includes(q) ||
        (p.outcome || '').toLowerCase().includes(q) ||
        botName(p.bot_id, p.bot_name).toLowerCase().includes(q) ||
        (p.source_wallet_label || '').toLowerCase().includes(q)
      );
    });
    if (settlementSort !== 'none') {
      return [...list].sort((a, b) =>
        comparePositionsBySettlement(a, b, nowMs, settlementSort)
      );
    }
    return list;
  }, [positions, selectedBot, query, settlementSort, nowMs, botName]);

  const totals = useMemo(() => {
    let cost = 0;
    let mtm = 0;
    let unrealCents = 0;
    let payout = 0;
    for (const p of filtered) {
      cost += p.cost_usd || 0;
      mtm += p.mtm_value_usd ?? p.cost_usd ?? 0;
      unrealCents += Math.round(getPositionMtmPnl(p) * 100);
      payout += p.win_potential?.payout_usd ?? p.shares ?? 0;
    }
    const unreal = Number((unrealCents / 100).toFixed(2));
    const netWin = payout - cost;
    const roiWin = cost > 0 ? (netWin / cost) * 100 : 0;
    return { cost, mtm, unreal, payout, netWin, roiWin };
  }, [filtered]);

  return (
    <section className="glass-card overflow-hidden">
      <div className="px-6 py-5 border-b border-slate-200/60 dark:border-white/10 flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <h2 className="text-base font-bold text-slate-900 dark:text-white">
            {title || t.table.openDealsTitle}
          </h2>
          <span className="tabular-nums text-xs font-semibold px-2.5 py-0.5 rounded-full bg-blue-500/15 text-blue-700 dark:text-sky-300 border border-blue-400/25">
            {filtered.length}
          </span>
          {dryRunToggle && (
            <button
              type="button"
              data-testid="open-table-dryrun-toggle"
              onClick={dryRunToggle.onToggle}
              className={`px-2.5 py-0.5 rounded-full text-[11px] font-semibold border transition-colors tabular-nums focus:outline-none ${
                dryRunToggle.included
                  ? 'bg-amber-500/20 text-amber-800 dark:text-amber-200 border-amber-400/40'
                  : 'bg-slate-200/70 dark:bg-white/[0.06] text-slate-600 dark:text-slate-300 border-slate-300/60 dark:border-white/10 hover:text-amber-600 dark:hover:text-amber-300'
              }`}
            >
              {t.overview.includeDryRunChip} ({dryRunToggle.dryCount})
            </button>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          {showBotFilter && bots.length > 0 && (
            <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/65 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10">
              <button
                type="button"
                onClick={() => setSelectedBot('all')}
                className={`px-2.5 py-1 rounded-lg text-xs font-medium transition-all focus:outline-none ${
                  selectedBot === 'all'
                    ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {t.table.all}
              </button>
              {bots.map((b) => (
                <button
                  key={b.id}
                  type="button"
                  onClick={() => setSelectedBot(b.id)}
                  className={`px-2.5 py-1 rounded-lg text-xs font-medium transition-all flex items-center gap-1.5 focus:outline-none ${
                    selectedBot === b.id
                      ? 'bg-white dark:bg-white/15 text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: b.accent_color }}
                  />
                  <span>{botName(b.module_type, b.name)}</span>
                </button>
              ))}
            </div>
          )}

          <div className="relative">
            <Search
              size={14}
              className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none"
            />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t.table.searchPlaceholder}
              className="glass-input w-48 sm:w-52 pl-8 pr-3 py-1.5 rounded-xl text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500"
            />
          </div>
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="py-12 px-6 text-center text-sm text-slate-500 dark:text-slate-400">
          {positions.length === 0 ? t.table.emptyNoDeals : t.table.emptyFiltered}
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                {showBotFilter && <th className="py-3 px-3 font-semibold">{t.table.colStrategy}</th>}
                <th className="py-3 px-2.5 font-semibold">{t.table.colEvent}</th>
                <th className="py-3 px-2 font-semibold">{t.table.colOutcome}</th>
                <th className="py-3 px-2 font-semibold text-right">
                  <button
                    type="button"
                    onClick={toggleSort}
                    className="inline-flex items-center gap-1 uppercase tracking-wider font-semibold text-blue-600 dark:text-sky-300 hover:text-blue-500 transition-colors focus:outline-none"
                    title={t.time.sortTooltip}
                  >
                    <span>
                      {t.time.settlementColumn} ({tzShort})
                    </span>
                    {settlementSort === 'asc' ? (
                      <ArrowUp size={12} />
                    ) : settlementSort === 'desc' ? (
                      <ArrowDown size={12} />
                    ) : (
                      <ArrowUpDown size={12} />
                    )}
                  </button>
                </th>
                <th className="py-3 px-2 font-semibold text-right">{t.table.colPrice}</th>
                <th className="py-3 px-2 font-semibold text-right">{t.table.colAmount}</th>
                <th className="py-3 px-2.5 font-semibold text-right">{t.table.colValuation}</th>
                <th className="py-3 px-3 font-semibold text-right">{t.table.colForecast}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07] text-xs">
              {filtered.map((pos) => {
                const unreal = getPositionMtmPnl(pos);
                const unrealPct = pos.unrealized_pnl_pct ?? 0;
                const mtmVal = pos.mtm_value_usd ?? pos.cost_usd;
                const win = pos.win_potential;
                const hint = resolveOutcomeHint(pos);

                const shortEvent =
                  pos.city && pos.bucket_label
                    ? `${pos.city} · ${pos.bucket_label}`
                    : pos.market_question || pos.question || pos.market_label;

                return (
                  <tr
                    key={`${pos.bot_id}-${pos.id}`}
                    className="hover:bg-white/50 dark:hover:bg-white/[0.05] transition-colors"
                  >
                    {showBotFilter && (
                      <td className="py-3 px-3 whitespace-nowrap">
                        <button
                          type="button"
                          onClick={() => onSelectBot?.(pos.bot_id)}
                          className="inline-flex items-center gap-1.5 px-2 py-1 rounded-lg text-[11px] font-medium border transition-opacity hover:opacity-85 focus:outline-none"
                          style={{
                            backgroundColor: `${pos.bot_color}18`,
                            borderColor: `${pos.bot_color}38`,
                            color: pos.bot_color,
                          }}
                        >
                          <span
                            className="h-1.5 w-1.5 rounded-full"
                            style={{ backgroundColor: pos.bot_color }}
                          />
                          {botName(pos.bot_id, pos.bot_name)}
                        </button>
                      </td>
                    )}

                    <td className="py-3 px-2.5 max-w-[190px]">
                      <div className="font-semibold text-slate-900 dark:text-white leading-snug truncate">
                        {shortEvent}
                      </div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                        {pos.target_date
                          ? pos.target_date
                          : pos.source_wallet_label
                            ? `${t.table.traderPrefix}: ${pos.source_wallet_label}`
                            : `${pos.shares.toFixed(0)} ${t.table.sharesShort}`}
                      </div>
                    </td>

                    <td className="py-3 px-2 whitespace-nowrap">
                      <div className="flex flex-col items-start gap-1">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${outcomeBadgeClass(pos.outcome)}`}
                        >
                          {pos.outcome}
                        </span>
                        {hint === 'likely_win' && (
                          <span className="text-[10px] font-medium text-emerald-600 dark:text-emerald-400">
                            {t.status.likelyWin}
                          </span>
                        )}
                        {hint === 'likely_loss' && (
                          <span className="text-[10px] font-medium text-rose-600 dark:text-rose-400">
                            {t.status.likelyLoss}
                          </span>
                        )}
                      </div>
                    </td>

                    <td className="py-3 px-2 text-right whitespace-nowrap">
                      <SettlementCell pos={pos} nowMs={nowMs} />
                    </td>

                    <td className="py-3 px-2 text-right tabular-nums whitespace-nowrap text-slate-700 dark:text-slate-200 font-medium">
                      <div>{fmtPrice(pos.entry_vwap)}</div>
                      {(pos.mtm_source === 'clob_mid' || pos.mtm_source === 'empty_bids_zero') && pos.mtm_price !== undefined && (
                        <div className="text-[10px] text-slate-400">
                          {t.table.nowPrice} {fmtPrice(pos.mtm_price)}
                        </div>
                      )}
                    </td>

                    <td className="py-3 px-2 text-right tabular-nums whitespace-nowrap font-medium text-slate-800 dark:text-slate-100">
                      {fmtUsd(pos.cost_usd)}
                    </td>

                    <td className="py-3 px-2.5 text-right tabular-nums whitespace-nowrap">
                      <div className="font-semibold text-slate-900 dark:text-white">
                        {fmtUsd(mtmVal)}
                      </div>
                      <div className={`text-[11px] font-medium ${pnlColorClass(unreal)}`}>
                        {fmtSignedUsd(unreal)} ({fmtSignedPct(unrealPct)})
                      </div>
                    </td>

                    <td className="py-3 px-3 text-right tabular-nums whitespace-nowrap">
                      <div
                        className={`inline-flex flex-col items-end px-2.5 py-1 rounded-xl border ${
                          hint === 'likely_loss'
                            ? 'bg-slate-200/60 dark:bg-white/[0.04] border-slate-300/60 dark:border-white/10'
                            : 'bg-emerald-500/15 border-emerald-400/25'
                        }`}
                      >
                        <span
                          className={`font-semibold ${
                            hint === 'likely_loss'
                              ? 'text-slate-600 dark:text-slate-300'
                              : 'text-emerald-700 dark:text-emerald-300'
                          }`}
                        >
                          {fmtSignedUsd(win.net_profit_usd)}
                        </span>
                        <span className="text-[10px] text-slate-500 dark:text-slate-400">
                          {t.table.revenuePrefix} {fmtUsd(win.payout_usd)}
                        </span>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
            <tfoot>
              <tr className="border-t border-slate-200/75 dark:border-white/10 bg-slate-100/50 dark:bg-white/[0.03] text-xs font-semibold tabular-nums">
                <td
                  colSpan={showBotFilter ? 5 : 4}
                  className="py-3.5 px-3 text-slate-600 dark:text-slate-300"
                >
                  {t.table.totalRow} ({filtered.length})
                </td>
                <td className="py-3.5 px-2 text-right text-slate-900 dark:text-white">
                  {fmtUsd(totals.cost)}
                </td>
                <td className="py-3.5 px-2.5 text-right">
                  <div className="text-slate-900 dark:text-white">{fmtUsd(totals.mtm)}</div>
                  <div className={`text-[11px] ${pnlColorClass(totals.unreal)}`}>
                    {fmtSignedUsd(totals.unreal)}
                  </div>
                </td>
                <td className="py-3.5 px-3 text-right text-emerald-600 dark:text-emerald-400">
                  <div>{fmtSignedUsd(totals.netWin)}</div>
                  <div className="text-[10px] text-slate-500 dark:text-slate-400">
                    {t.table.revenuePrefix} {fmtUsd(totals.payout)}
                  </div>
                </td>
              </tr>
            </tfoot>
          </table>
        </div>
      )}
    </section>
  );
};
