import React, { useState } from 'react';
import {
  Activity,
  ChevronDown,
  ChevronRight,
  Crown,
  Layers,
  LayoutDashboard,
  Moon,
  Server,
  Sparkles,
  Sun,
  Wallet,
  X,
} from 'lucide-react';
import { useI18n } from '../i18n';
import type { ActiveRoute, BotData } from '../types';

interface SidebarProps {
  bots: BotData[];
  route: ActiveRoute;
  onNavigate: (route: ActiveRoute) => void;
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  mobileOpen: boolean;
  onCloseMobile: () => void;
}

export const Sidebar: React.FC<SidebarProps> = ({
  bots,
  route,
  onNavigate,
  theme,
  onToggleTheme,
  mobileOpen,
  onCloseMobile,
}) => {
  const { t, botName } = useI18n();
  const [strategiesExpanded, setStrategiesExpanded] = useState(true);

  const handleSelect = (next: ActiveRoute) => {
    onNavigate(next);
    onCloseMobile();
  };

  const navBtnClass = (active: boolean) =>
    `group relative w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-[13.5px] font-medium transition-all duration-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-400/50 ${
      active
        ? 'bg-blue-500/15 dark:bg-white/[0.08] text-blue-700 dark:text-white border border-blue-400/30 dark:border-white/[0.12] shadow-[inset_0_1px_0_rgba(255,255,255,0.12)]'
        : 'text-slate-600 dark:text-slate-300/80 hover:text-slate-900 dark:hover:text-white hover:bg-slate-200/50 dark:hover:bg-white/[0.05] border border-transparent'
    }`;

  const content = (
    <div className="flex flex-col h-full glass-sidebar">
      {/* Clean Brand Header — zero focus box */}
      <div className="px-5 pt-5 pb-4 flex items-center justify-between">
        <div
          onClick={() => handleSelect({ view: 'overview' })}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') handleSelect({ view: 'overview' });
          }}
          className="flex items-center gap-3 cursor-pointer select-none focus:outline-none group"
        >
          <div className="h-9 w-9 shrink-0 rounded-[22%] overflow-hidden ring-1 ring-slate-900/10 dark:ring-white/15 shadow-[0_8px_20px_-4px_rgba(37,99,235,0.45)] bg-[#070B14] transition-transform duration-200 group-hover:scale-105">
            <img
              src="/logo-rounded-128.png?v=2"
              alt="PolyHub"
              width={36}
              height={36}
              className="h-full w-full object-cover block"
            />
          </div>
          <div className="min-w-0">
            <div className="text-[16px] font-bold tracking-tight text-slate-900 dark:text-white leading-none">
              PolyHub
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-300/75 leading-none mt-1 truncate">
              {t.brandSubtitle}
            </div>
          </div>
        </div>

        <button
          type="button"
          onClick={onCloseMobile}
          className="lg:hidden p-1.5 rounded-lg text-slate-500 hover:bg-white/60 dark:hover:bg-white/10 focus:outline-none"
          aria-label={t.nav.closeMenu}
        >
          <X size={18} />
        </button>
      </div>

      {/* Main Client Navigation */}
      <nav className="flex-1 overflow-y-auto px-3.5 py-2 space-y-1.5">
        <button
          type="button"
          onClick={() => handleSelect({ view: 'overview' })}
          className={navBtnClass(route.view === 'overview')}
        >
          <LayoutDashboard
            size={17}
            className={
              route.view === 'overview'
                ? 'text-blue-600 dark:text-sky-400'
                : 'text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
            }
          />
          <span className="flex-1 text-left truncate">{t.nav.overview}</span>
        </button>

        {/* Expandable Strategies Group */}
        <div>
          <button
            type="button"
            onClick={() => setStrategiesExpanded((v) => !v)}
            className="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-[13.5px] font-medium text-slate-600 dark:text-slate-300/80 hover:text-slate-900 dark:hover:text-white hover:bg-white/60 dark:hover:bg-white/[0.06] transition-all focus:outline-none"
          >
            <Layers
              size={17}
              className={
                route.view === 'bot' ? 'text-blue-600 dark:text-sky-400' : 'text-slate-400'
              }
            />
            <span className="flex-1 text-left truncate">{t.nav.strategies}</span>
            {strategiesExpanded ? (
              <ChevronDown size={14} className="text-slate-400 shrink-0" />
            ) : (
              <ChevronRight size={14} className="text-slate-400 shrink-0" />
            )}
          </button>

          {strategiesExpanded && (
            <div className="mt-1 ml-3 pl-3 border-l border-slate-300/60 dark:border-white/10 space-y-1">
              {bots.map((bot) => {
                const isSelected = route.view === 'bot' && route.botId === bot.id;
                const containerUp = bot.container?.running !== false;
                const isActive = bot.state?.is_active && containerUp && !bot.error;
                const dotClass =
                  bot.error || !containerUp
                    ? 'bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.8)]'
                    : isActive
                      ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.9)]'
                      : 'bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.8)]';

                return (
                  <button
                    key={bot.id}
                    type="button"
                    onClick={() => handleSelect({ view: 'bot', botId: bot.id })}
                    className={`w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-[13px] font-medium transition-all focus:outline-none ${
                      isSelected
                        ? 'bg-blue-500/15 dark:bg-white/[0.08] text-blue-700 dark:text-white border border-blue-400/25 dark:border-white/[0.12]'
                        : 'text-slate-600 dark:text-slate-300/80 hover:text-slate-900 dark:hover:text-white hover:bg-slate-200/50 dark:hover:bg-white/[0.05] border border-transparent'
                    }`}
                  >
                    <span className={`h-2 w-2 rounded-full shrink-0 ${dotClass}`} />
                    <span className="flex-1 text-left truncate">
                      {botName(bot.module_type, bot.name)}
                    </span>
                    {bot.metrics?.open_positions_count > 0 && (
                      <span className="tabular-nums text-[11px] px-1.5 py-0.5 rounded-md font-semibold shrink-0 bg-slate-200/85 text-slate-800 border border-slate-300/75 dark:bg-white/[0.09] dark:text-[#F1F5F9] dark:border-white/[0.12]">
                        {bot.metrics.open_positions_count}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        <button
          type="button"
          onClick={() => handleSelect({ view: 'events' })}
          className={navBtnClass(route.view === 'events')}
        >
          <Activity
            size={17}
            className={
              route.view === 'events'
                ? 'text-blue-600 dark:text-sky-400'
                : 'text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
            }
          />
          <span className="flex-1 text-left truncate">{t.nav.deals}</span>
        </button>

        <button
          type="button"
          onClick={() => handleSelect({ view: 'wallet' })}
          className={navBtnClass(route.view === 'wallet')}
        >
          <Wallet
            size={17}
            className={
              route.view === 'wallet'
                ? 'text-blue-600 dark:text-sky-400'
                : 'text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
            }
          />
          <span className="flex-1 text-left truncate">{t.nav.wallet}</span>
        </button>

        <button
          type="button"
          onClick={() => handleSelect({ view: 'pricing' })}
          className={navBtnClass(route.view === 'pricing')}
        >
          <Crown
            size={17}
            className={
              route.view === 'pricing'
                ? 'text-blue-600 dark:text-sky-400'
                : 'text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
            }
          />
          <span className="flex-1 text-left truncate">{t.nav.pricing}</span>
        </button>
      </nav>

      {/* Bottom Area: Pro Promo Card + System + Theme Toggle */}
      <div className="p-3.5 space-y-2.5 border-t border-slate-200/65 dark:border-white/10">
        <div className="pro-plan-card p-3.5 text-white">
          <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-sky-100/95">
            <Sparkles size={12} />
            <span>{t.promo.badge}</span>
          </div>
          <p className="text-[12px] text-blue-50/90 leading-snug mt-1">
            {t.promo.text}
          </p>
          <button
            type="button"
            onClick={() => handleSelect({ view: 'pricing' })}
            className="mt-3 w-full py-2 px-3 rounded-xl bg-white hover:bg-sky-50 text-slate-900 text-xs font-semibold shadow-sm transition-colors focus:outline-none"
          >
            {t.promo.cta}
          </button>
        </div>

        <button
          type="button"
          onClick={() => handleSelect({ view: 'system' })}
          className={navBtnClass(route.view === 'system')}
        >
          <Server
            size={16}
            className={
              route.view === 'system'
                ? 'text-blue-600 dark:text-sky-400'
                : 'text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200'
            }
          />
          <span className="flex-1 text-left text-[13px] truncate">{t.nav.system}</span>
        </button>

        <button
          type="button"
          onClick={onToggleTheme}
          className="glass-control w-full flex items-center justify-between px-3.5 py-2 rounded-xl focus:outline-none"
        >
          <span className="flex items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-200">
            {theme === 'dark' ? (
              <Moon size={14} className="text-sky-400" />
            ) : (
              <Sun size={14} className="text-amber-500" />
            )}
            {theme === 'dark' ? t.nav.darkTheme : t.nav.lightTheme}
          </span>
          <span
            className={`w-9 h-5 rounded-full p-0.5 transition-colors flex items-center ${
              theme === 'dark' ? 'bg-blue-500/85 justify-end' : 'bg-slate-300 justify-start'
            }`}
          >
            <span className="h-4 w-4 rounded-full bg-white shadow-sm" />
          </span>
        </button>
      </div>
    </div>
  );

  return (
    <>
      <aside className="hidden lg:block w-60 xl:w-64 shrink-0 sticky top-0 h-screen z-20">
        {content}
      </aside>

      {mobileOpen && (
        <div className="fixed inset-0 z-50 lg:hidden flex">
          <div
            className="fixed inset-0 bg-slate-950/60 backdrop-blur-sm"
            onClick={onCloseMobile}
          />
          <aside className="relative z-10 w-64 max-w-[82vw] h-full shadow-2xl">
            {content}
          </aside>
        </div>
      )}
    </>
  );
};
