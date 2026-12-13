import React, { useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  Crown,
  LogOut,
  Menu,
  RefreshCw,
  Shield,
  User,
  Wallet,
} from 'lucide-react';
import { useI18n, type LangCode } from '../i18n';
import type { AuthUser, SshMeta } from '../types';
import { fmtTimeOnly } from '../utils/format';
import { LanguageSwitcher } from './LanguageSwitcher';

interface TopBarProps {
  title: string;
  user: AuthUser;
  ssh?: SshMeta;
  tradingMode: 'paper' | 'micro_live' | 'live';
  refreshing: boolean;
  onRefresh: () => void;
  onOpenWallet: () => void;
  onOpenPricing: () => void;
  onOpenAccount: (tab: 'profile' | 'security') => void;
  onLogout: () => void;
  onSelectLanguage: (code: LangCode) => void;
  onOpenMobileMenu: () => void;
  onOpenOverview?: () => void;
}

export const TopBar: React.FC<TopBarProps> = ({
  title,
  user,
  ssh,
  tradingMode,
  refreshing,
  onRefresh,
  onOpenWallet,
  onOpenPricing,
  onOpenAccount,
  onLogout,
  onSelectLanguage,
  onOpenMobileMenu,
  onOpenOverview,
}) => {
  const { t } = useI18n();
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuOpen(false);
    };
    document.addEventListener('mousedown', onDocClick);
    document.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onDocClick);
      document.removeEventListener('keydown', onEsc);
    };
  }, []);

  const sshOk = ssh?.status === 'connected';
  const sshError = ssh?.status === 'error';

  const statusTooltip = ssh?.last_success_at
    ? `${t.topBar.syncedAt} ${fmtTimeOnly(ssh.last_success_at)}`
    : ssh?.last_error || t.topBar.updating;

  const initial = (user.first_name?.charAt(0) || user.email.charAt(0) || 'A').toUpperCase();

  return (
    <header className="sticky top-0 z-40 h-16 glass-topbar">
      <div className="h-full px-3 sm:px-7 flex items-center justify-between gap-2 sm:gap-3">
        {/* Left: Section Title */}
        <div className="flex items-center gap-2 sm:gap-3 min-w-0">
          <button
            type="button"
            onClick={onOpenMobileMenu}
            className="glass-control lg:hidden p-2 rounded-xl text-slate-700 dark:text-slate-200 shrink-0 focus:outline-none"
            aria-label={t.nav.openMenu}
          >
            <Menu size={18} />
          </button>
          <button
            type="button"
            onClick={onOpenOverview}
            aria-label="PolyHub"
            className="lg:hidden h-8 w-8 shrink-0 rounded-[22%] overflow-hidden ring-1 ring-slate-900/10 dark:ring-white/15 shadow-[0_6px_16px_-4px_rgba(37,99,235,0.45)] bg-[#070B14] focus:outline-none active:scale-95 transition-transform"
          >
            <img
              src="/logo-rounded-128.png?v=2"
              alt="PolyHub"
              width={32}
              height={32}
              className="h-full w-full object-cover block"
            />
          </button>
          <h1 className="text-base sm:text-xl font-bold tracking-tight text-slate-900 dark:text-white truncate">
            {title}
          </h1>
        </div>

        {/* Right Controls */}
        <div className="flex items-center gap-1.5 sm:gap-2.5 shrink-0">
          {/* Clickable Trading Mode Status Pill -> Wallet & Live Mode */}
          <button
            type="button"
            onClick={onOpenWallet}
            title={t.topBar.modeChipTooltip}
            className={`hidden md:inline-flex items-center gap-1.5 h-9 px-3 rounded-full text-xs font-semibold border transition-all focus:outline-none ${
              tradingMode === 'paper'
                ? 'bg-sky-500/15 hover:bg-sky-500/20 border-sky-400/25 text-sky-700 dark:text-sky-300'
                : tradingMode === 'micro_live'
                  ? 'bg-amber-500/15 hover:bg-amber-500/20 border-amber-400/30 text-amber-700 dark:text-amber-300'
                  : 'bg-emerald-500/15 hover:bg-emerald-500/20 border-emerald-400/30 text-emerald-700 dark:text-emerald-300'
            }`}
          >
            <Wallet size={13} className="shrink-0" />
            <span>
              {tradingMode === 'paper'
                ? t.topBar.paperMode
                : tradingMode === 'micro_live'
                  ? t.topBar.microLiveMode
                  : t.topBar.liveMode}
            </span>
          </button>

          {/* Minimalist Online Status */}
          <div
            title={statusTooltip}
            className={`hidden sm:inline-flex items-center gap-2 px-3 py-1.5 rounded-full text-xs font-medium border backdrop-blur-md ${
              sshOk
                ? 'bg-emerald-500/15 border-emerald-400/25 text-emerald-700 dark:text-emerald-300'
                : sshError
                  ? 'bg-rose-500/15 border-rose-400/30 text-rose-700 dark:text-rose-300'
                  : 'bg-amber-500/15 border-amber-400/25 text-amber-700 dark:text-amber-300'
            }`}
          >
            <span className="relative flex h-2 w-2">
              {sshOk && (
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
              )}
              <span
                className={`relative inline-flex rounded-full h-2 w-2 ${
                  sshOk ? 'bg-emerald-400' : sshError ? 'bg-rose-500' : 'bg-amber-400'
                }`}
              />
            </span>
            <span>{sshOk ? t.topBar.online : sshError ? t.topBar.offline : t.topBar.updating}</span>
          </div>

          {/* Language Switcher (RU / EN / FR / VI) */}
          <LanguageSwitcher onSelectLanguage={onSelectLanguage} />

          {/* Icon-Only Manual Refresh */}
          <button
            type="button"
            onClick={onRefresh}
            disabled={refreshing}
            title={t.topBar.refreshTitle}
            aria-label={t.topBar.refreshTitle}
            className="glass-control h-9 w-9 rounded-full flex items-center justify-center text-slate-700 dark:text-slate-200 disabled:opacity-50 focus:outline-none"
          >
            <RefreshCw size={15} className={refreshing ? 'animate-spin text-blue-500' : ''} />
          </button>

          {/* Pricing Button (separate from Account!) */}
          <button
            type="button"
            onClick={onOpenPricing}
            className="glass-control hidden md:inline-flex items-center gap-1.5 h-9 px-3.5 rounded-full text-xs font-semibold text-slate-800 dark:text-white focus:outline-none"
          >
            <Crown size={13} className="text-sky-500 dark:text-sky-400" />
            <span>{t.topBar.pricing}</span>
          </button>

          {/* User Profile Chip + Dropdown -> My Account */}
          <div ref={menuRef} className="relative inline-flex items-center">
            <button
              type="button"
              onClick={() => setMenuOpen((v) => !v)}
              aria-expanded={menuOpen}
              className="glass-control h-9 flex items-center gap-2 pl-1.5 pr-2.5 rounded-full focus:outline-none"
            >
              <span className="h-6 w-6 rounded-full bg-gradient-to-br from-sky-400 via-blue-600 to-indigo-600 text-white text-[11px] font-bold flex items-center justify-center shadow-sm">
                {initial}
              </span>
              <div className="hidden md:flex items-center gap-1.5 text-xs max-w-[160px]">
                <span className="font-semibold text-slate-900 dark:text-white truncate">
                  {user.first_name}
                </span>
                <span className="text-slate-400 dark:text-slate-500">·</span>
                <span className="text-[11px] font-medium text-blue-600 dark:text-sky-400 shrink-0">
                  {user.plan_name}
                </span>
              </div>
              <ChevronDown
                size={12}
                className={`text-slate-400 transition-transform ${menuOpen ? 'rotate-180' : ''}`}
              />
            </button>

            {menuOpen && (
              <div
                className="glass-dropdown w-56 p-1.5"
                style={{
                  position: 'absolute',
                  top: 'calc(100% + 8px)',
                  right: 0,
                  zIndex: 1000,
                }}
              >
                <div className="px-3 py-2 border-b border-slate-200/70 dark:border-white/10 mb-1">
                  <div className="text-xs font-bold text-slate-900 dark:text-white truncate">
                    {user.first_name} {user.last_name}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                    {user.email}
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => {
                    setMenuOpen(false);
                    onOpenAccount('profile');
                  }}
                  className="w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100/80 dark:hover:bg-white/[0.08] transition-colors focus:outline-none"
                >
                  <User size={14} className="text-blue-600 dark:text-sky-400" />
                  <span>{t.topBar.profileMenuProfile}</span>
                </button>

                <button
                  type="button"
                  onClick={() => {
                    setMenuOpen(false);
                    onOpenAccount('security');
                  }}
                  className="w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100/80 dark:hover:bg-white/[0.08] transition-colors focus:outline-none"
                >
                  <Shield size={14} className="text-indigo-500 dark:text-indigo-400" />
                  <span>{t.topBar.profileMenuSecurity}</span>
                </button>

                <div className="my-1 border-t border-slate-200/70 dark:border-white/10" />

                <button
                  type="button"
                  onClick={() => {
                    setMenuOpen(false);
                    onLogout();
                  }}
                  className="w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs font-medium text-rose-600 dark:text-rose-300 hover:bg-rose-500/15 transition-colors focus:outline-none"
                >
                  <LogOut size={14} />
                  <span>{t.topBar.profileMenuLogout}</span>
                </button>
              </div>
            )}
          </div>
        </div>
      </div>
    </header>
  );
};
