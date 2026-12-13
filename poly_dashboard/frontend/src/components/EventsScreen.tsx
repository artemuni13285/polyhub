import React, { useMemo, useState } from 'react';
import { Activity, ChevronDown, ChevronUp, Code2, ExternalLink, Search } from 'lucide-react';
import { useI18n } from '../i18n';
import type { BotData, UnifiedEvent } from '../types';
import {
  actionBadgeClass,
  fmtPrice,
  fmtSignedUsd,
  fmtTimestamp,
  fmtUsd,
  pnlColorClass,
} from '../utils/format';
import { humanActionLabel, humanizeEventNote } from '../utils/humanLabels';

interface EventsScreenProps {
  events: UnifiedEvent[];
  bots: BotData[];
  onSelectBot: (botId: string) => void;
}

type ActionTab = 'all_deals' | 'BUY' | 'RESOLVE' | 'TAKE_PROFIT' | 'SELL' | 'SKIPS';

export const EventsScreen: React.FC<EventsScreenProps> = ({
  events,
  bots,
  onSelectBot,
}) => {
  const { t, botName } = useI18n();
  const [selectedBot, setSelectedBot] = useState<string>('all');
  const [selectedAction, setSelectedAction] = useState<ActionTab>('all_deals');
  const [query, setQuery] = useState<string>('');
  const [expandedTechIds, setExpandedTechIds] = useState<Record<string, boolean>>({});

  const toggleTechDetails = (id: string) => {
    setExpandedTechIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const skipsCount = useMemo(
    () =>
      events.filter(
        (ev) =>
          (selectedBot === 'all' || ev.bot_id === selectedBot) &&
          ev.action.toUpperCase().startsWith('SKIP_')
      ).length,
    [events, selectedBot]
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return events.filter((ev) => {
      if (selectedBot !== 'all' && ev.bot_id !== selectedBot) return false;
      const act = (ev.action || '').toUpperCase();
      const isSkip = act.startsWith('SKIP_');

      if (selectedAction === 'all_deals') {
        if (isSkip) return false;
      } else if (selectedAction === 'SKIPS') {
        if (!isSkip) return false;
      } else if (act !== selectedAction) {
        return false;
      }

      if (!q) return true;
      const humanLabel = humanActionLabel(ev.action, t).toLowerCase();
      return (
        ev.title.toLowerCase().includes(q) ||
        ev.subtitle.toLowerCase().includes(q) ||
        ev.note.toLowerCase().includes(q) ||
        act.toLowerCase().includes(q) ||
        humanLabel.includes(q) ||
        botName(ev.bot_id, ev.bot_name).toLowerCase().includes(q)
      );
    });
  }, [events, selectedBot, selectedAction, query, botName, t]);

  const dealFilters: Array<{ key: ActionTab; label: string }> = [
    { key: 'all_deals', label: t.dealsScreen.allDeals },
    { key: 'BUY', label: t.actions.buy },
    { key: 'RESOLVE', label: t.actions.resolve },
    { key: 'TAKE_PROFIT', label: t.actions.takeProfit },
    { key: 'SELL', label: t.actions.sell },
  ];

  return (
    <div className="space-y-5">
      <section className="glass-card p-5 space-y-3.5">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="h-9 w-9 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center">
              <Activity size={17} />
            </div>
            <div>
              <h2 className="text-base font-bold text-slate-900 dark:text-white">
                {t.dealsScreen.title} ({filtered.length})
              </h2>
              <p className="text-xs text-slate-500 dark:text-slate-300/80">
                {t.dealsScreen.subtitle}
              </p>
            </div>
          </div>

          <div className="relative">
            <Search
              size={14}
              className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400"
            />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t.dealsScreen.searchPlaceholder}
              className="glass-input w-full sm:w-72 pl-8 pr-3 py-1.5 rounded-xl text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500"
            />
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2.5 pt-3 border-t border-slate-200/60 dark:border-white/10">
          {/* Strategy filter */}
          <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/65 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs">
            <button
              type="button"
              onClick={() => setSelectedBot('all')}
              className={`px-2.5 py-1 rounded-lg font-medium focus:outline-none ${
                selectedBot === 'all'
                  ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
              }`}
            >
              {t.dealsScreen.allStrategies}
            </button>
            {bots.map((b) => (
              <button
                key={b.id}
                type="button"
                onClick={() => setSelectedBot(b.id)}
                className={`px-2.5 py-1 rounded-lg font-medium inline-flex items-center gap-1.5 focus:outline-none ${
                  selectedBot === b.id
                    ? 'bg-white dark:bg-white/15 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                <span className="h-2 w-2 rounded-full" style={{ backgroundColor: b.accent_color }} />
                {botName(b.module_type, b.name)}
              </button>
            ))}
          </div>

          {/* Single clean human-readable operation filter row */}
          <div className="flex flex-wrap items-center gap-1 p-1 rounded-xl bg-slate-200/65 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs">
            {dealFilters.map((f) => (
              <button
                key={f.key}
                type="button"
                onClick={() => setSelectedAction(f.key)}
                className={`px-2.5 py-1 rounded-lg font-medium transition-colors focus:outline-none ${
                  selectedAction === f.key
                    ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {f.label}
              </button>
            ))}

            <span
              className="hidden sm:inline-block h-4 w-px bg-slate-300/80 dark:bg-white/15 mx-1"
              aria-hidden="true"
            />

            <button
              type="button"
              onClick={() => setSelectedAction('SKIPS')}
              className={`px-2.5 py-1 rounded-lg font-medium inline-flex items-center gap-1.5 transition-colors focus:outline-none ${
                selectedAction === 'SKIPS'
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
      </section>

      <section className="glass-card overflow-hidden">
        {filtered.length === 0 ? (
          <div className="py-14 text-center text-sm text-slate-500 dark:text-slate-400">
            {t.dealsScreen.empty}
          </div>
        ) : (
          <div className="divide-y divide-slate-200/60 dark:divide-white/[0.08]">
            {filtered.map((ev) => {
              const { summary, techDetails } = humanizeEventNote(
                ev.action,
                ev.note,
                ev.pnl_usd,
                t
              );
              const techOpen = Boolean(expandedTechIds[ev.id]);

              return (
                <div
                  key={ev.id}
                  className="p-4 hover:bg-white/45 dark:hover:bg-white/[0.04] transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-3"
                >
                  <div className="space-y-1 min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <span className="tabular-nums text-[11px] text-slate-400 font-mono">
                        {fmtTimestamp(ev.timestamp)}
                      </span>
                      <button
                        type="button"
                        onClick={() => onSelectBot(ev.bot_id)}
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-medium border hover:opacity-85"
                        style={{
                          backgroundColor: `${ev.bot_color}18`,
                          borderColor: `${ev.bot_color}40`,
                          color: ev.bot_color,
                        }}
                      >
                        {botName(ev.bot_id, ev.bot_name)}
                      </button>
                      <span
                        className={`px-2 py-0.5 rounded-md text-[11px] font-semibold ${actionBadgeClass(
                          ev.action
                        )}`}
                      >
                        {humanActionLabel(ev.action, t)}
                      </span>
                      {ev.side && ev.side !== 'NONE' && (
                        <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
                          {ev.side}
                        </span>
                      )}
                    </div>

                    <div className="text-sm font-medium text-slate-900 dark:text-white leading-snug flex items-center gap-1.5">
                      <span className="truncate">{ev.title}</span>
                      {ev.url && (
                        <a
                          href={ev.url}
                          target="_blank"
                          rel="noreferrer"
                          className="text-blue-500 hover:text-blue-400 shrink-0"
                        >
                          <ExternalLink size={13} />
                        </a>
                      )}
                    </div>

                    {ev.subtitle && (
                      <div className="text-xs text-slate-500 dark:text-slate-400 truncate">
                        {ev.subtitle}
                      </div>
                    )}

                    {(summary || techDetails) && (
                      <div className="pt-0.5 space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          {summary && (
                            <span className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                              {summary}
                            </span>
                          )}
                          {techDetails && (
                            <button
                              type="button"
                              onClick={() => toggleTechDetails(ev.id)}
                              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10.5px] font-medium bg-slate-200/70 dark:bg-white/[0.06] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 border border-slate-300/60 dark:border-white/10 transition-colors focus:outline-none"
                            >
                              <Code2 size={11} />
                              <span>
                                {techOpen
                                  ? t.dealsScreen.hideTechDetails
                                  : t.dealsScreen.techDetails}
                              </span>
                              {techOpen ? <ChevronUp size={11} /> : <ChevronDown size={11} />}
                            </button>
                          )}
                        </div>
                        {techDetails && techOpen && (
                          <div className="px-2.5 py-1.5 rounded-lg bg-slate-900/[0.05] dark:bg-black/30 border border-slate-300/50 dark:border-white/10 font-mono text-[11px] text-slate-600 dark:text-slate-300 break-all">
                            {techDetails}
                          </div>
                        )}
                      </div>
                    )}
                  </div>

                  <div className="sm:text-right tabular-nums text-xs shrink-0 flex sm:flex-col items-center sm:items-end gap-3 sm:gap-1">
                    {ev.size_usd != null && ev.size_usd > 0 && (
                      <div className="font-semibold text-slate-900 dark:text-white">
                        {fmtUsd(ev.size_usd)}
                      </div>
                    )}
                    {ev.price != null && ev.price > 0 && (
                      <div className="text-[11px] text-slate-500 dark:text-slate-400">
                        {t.dealsScreen.priceLabel} {fmtPrice(ev.price)}
                      </div>
                    )}
                    {ev.pnl_usd != null && Math.abs(ev.pnl_usd) > 0.004 && (
                      <div className={`font-semibold ${pnlColorClass(ev.pnl_usd)}`}>
                        PnL {fmtSignedUsd(ev.pnl_usd)}
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
};
