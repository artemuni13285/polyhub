import React, { useState } from 'react';
import {
  ChevronRight,
  Container,
  Globe,
  LogOut,
  Monitor,
  Moon,
  Server,
  ShieldAlert,
  ShieldCheck,
  Sun,
} from 'lucide-react';
import { LANGUAGE_OPTIONS, TIMEZONE_OPTIONS, useI18n, type LangCode } from '../i18n';
import type { AuthUser, DashboardSnapshot } from '../types';
import { fmtUptime } from '../utils/format';
import { getMobileStrings } from './mobileI18n';

interface MobileMoreScreenProps {
  user: AuthUser;
  snapshot: DashboardSnapshot | null;
  theme: 'dark' | 'light';
  onSetTheme: (next: 'dark' | 'light') => void;
  onSelectLanguage: (code: LangCode) => void;
  onSelectTimezone: (tz: string) => void;
  onSwitchToDesktop: () => void;
  onLogout: () => void;
}

export const MobileMoreScreen: React.FC<MobileMoreScreenProps> = ({
  user,
  snapshot,
  theme,
  onSetTheme,
  onSelectLanguage,
  onSelectTimezone,
  onSwitchToDesktop,
  onLogout,
}) => {
  const { lang, timezone, setLang, setTimezone } = useI18n();
  const ms = getMobileStrings(lang);

  const [showAllContainers, setShowAllContainers] = useState(false);

  const initials =
    `${user.first_name?.charAt(0) || ''}${user.last_name?.charAt(0) || ''}`.toUpperCase() ||
    user.email.charAt(0).toUpperCase();

  const system = snapshot?.system;
  const ssh = snapshot?.ssh;
  const geo = system?.geoblock;
  const containers = system?.containers || [];
  const botNames = new Set((snapshot?.bots || []).map((b) => b.container_name));
  const displayedContainers = showAllContainers
    ? containers
    : containers.filter((c) => botNames.has(c.name) || c.name === 'poly_dashboard');

  const handleLangClick = (code: LangCode) => {
    setLang(code);
    onSelectLanguage(code);
  };

  const handleTzChange = (nextTz: string) => {
    setTimezone(nextTz);
    onSelectTimezone(nextTz);
  };

  return (
    <div data-testid="mobile-more-screen" className="space-y-3.5">
      {/* 1. PROFILE CARD */}
      <section className="m-card p-4 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <div className="h-12 w-12 rounded-2xl bg-gradient-to-br from-blue-500 to-indigo-600 text-white font-bold text-base flex items-center justify-center shrink-0">
            {initials}
          </div>
          <div className="min-w-0">
            <div className="text-[15px] font-bold truncate">
              {user.first_name} {user.last_name}
            </div>
            <div className="text-xs m-text-muted truncate">{user.email}</div>
          </div>
        </div>
        <span className="px-2.5 py-1 rounded-full text-[11px] font-bold m-pill-accent shrink-0">
          {user.plan_name}
        </span>
      </section>

      {/* 2. SWITCH TO DESKTOP VERSION */}
      <section className="m-card overflow-hidden">
        <button
          type="button"
          data-testid="mobile-open-desktop-btn"
          onClick={onSwitchToDesktop}
          className="m-row-tap w-full p-4 flex items-center justify-between gap-3 text-left"
        >
          <div className="flex items-center gap-3 min-w-0">
            <div className="h-10 w-10 rounded-2xl m-pill-accent flex items-center justify-center shrink-0">
              <Monitor size={18} />
            </div>
            <div className="min-w-0">
              <div className="text-sm font-bold">{ms.more.openDesktop}</div>
              <div className="text-xs m-text-muted mt-0.5 truncate">{ms.more.openDesktopDesc}</div>
            </div>
          </div>
          <ChevronRight size={18} className="m-text-muted shrink-0" />
        </button>
      </section>

      {/* 3. APPEARANCE, LANGUAGE & TIMEZONE */}
      <section className="m-card p-4 space-y-4">
        <h2 className="text-xs font-bold uppercase tracking-wider m-text-muted">
          {ms.more.appearance}
        </h2>

        {/* Theme segmented control */}
        <div className="flex items-center justify-between gap-3">
          <span className="text-sm font-semibold">{ms.more.themeLabel}</span>
          <div className="m-segment text-xs">
            <button
              type="button"
              data-testid="mobile-theme-dark"
              onClick={() => onSetTheme('dark')}
              className={`m-segment-btn px-3 py-1.5 inline-flex items-center gap-1.5 ${
                theme === 'dark' ? 'm-segment-btn-active' : ''
              }`}
            >
              <Moon size={13} />
              <span>{ms.more.dark}</span>
            </button>
            <button
              type="button"
              data-testid="mobile-theme-light"
              onClick={() => onSetTheme('light')}
              className={`m-segment-btn px-3 py-1.5 inline-flex items-center gap-1.5 ${
                theme === 'light' ? 'm-segment-btn-active' : ''
              }`}
            >
              <Sun size={13} />
              <span>{ms.more.light}</span>
            </button>
          </div>
        </div>

        <div className="m-divider" />

        {/* Language chips */}
        <div className="space-y-2">
          <div className="text-sm font-semibold">{ms.more.languageLabel}</div>
          <div className="grid grid-cols-4 gap-1.5">
            {LANGUAGE_OPTIONS.map((opt) => (
              <button
                key={opt.code}
                type="button"
                onClick={() => handleLangClick(opt.code)}
                className={`py-2 rounded-xl text-xs font-bold transition-colors ${
                  lang === opt.code ? 'bg-blue-600 text-white' : 'm-tile m-text-sec'
                }`}
              >
                {opt.short}
              </button>
            ))}
          </div>
        </div>

        <div className="m-divider" />

        {/* Timezone */}
        <div className="space-y-1.5">
          <label className="block text-sm font-semibold">{ms.more.timezoneLabel}</label>
          <select
            value={timezone}
            onChange={(e) => handleTzChange(e.target.value)}
            className="m-input text-sm font-medium"
          >
            {TIMEZONE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>
      </section>

      {/* 4. VPS & DOCKER STATUS */}
      {system && (
        <section className="m-card p-4 space-y-3.5 tabular-nums">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <Server size={16} style={{ color: 'var(--m-accent)' }} />
              <span className="text-sm font-bold truncate">
                {ms.more.systemTitle} · {system.hostname || 'equicore-server'}
              </span>
            </div>
            <span className="text-[11px] m-text-muted shrink-0">
              {ms.more.uptime} {fmtUptime(system.uptime_seconds)}
            </span>
          </div>

          <div className="grid grid-cols-3 gap-2">
            {[
              { label: 'CPU', pct: system.cpu?.percent ?? 0, sub: `${system.cpu?.cores ?? 2}c`, color: '#10b981' },
              {
                label: 'RAM',
                pct: system.ram?.percent ?? 0,
                sub: `${((system.ram?.used_mb ?? 0) / 1024).toFixed(1)}G`,
                color: '#3b82f6',
              },
              {
                label: 'Disk',
                pct: system.disk?.percent ?? 0,
                sub: `${Math.round(system.disk?.free_gb ?? 0)}G free`,
                color: '#6366f1',
              },
            ].map((metric) => (
              <div key={metric.label} className="m-tile p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="m-text-muted font-medium">{metric.label}</span>
                  <span className="font-bold">{Math.round(metric.pct)}%</span>
                </div>
                <div className="h-1.5 rounded-full overflow-hidden bg-black/10 dark:bg-white/10">
                  <div
                    className="h-full rounded-full"
                    style={{ width: `${Math.min(100, Math.max(4, metric.pct))}%`, backgroundColor: metric.color }}
                  />
                </div>
                <div className="text-[10px] m-text-muted truncate">{metric.sub}</div>
              </div>
            ))}
          </div>

          <div className="flex items-center justify-between text-xs pt-0.5">
            <span className="inline-flex items-center gap-1.5 m-text-muted">
              <Globe size={13} />
              <span>{ms.more.proxyLabel}</span>
            </span>
            <span
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10.5px] font-bold ${
                geo?.blocked === false ? 'm-pill-pos' : 'm-pill-amber'
              }`}
            >
              {geo?.blocked === false ? <ShieldCheck size={11} /> : <ShieldAlert size={11} />}
              <span>
                {geo?.country || '?'} · {geo?.blocked === false ? 'ALLOWED' : 'BLOCKED'}
              </span>
            </span>
          </div>

          {ssh && (
            <div className="flex items-center justify-between text-xs">
              <span className="m-text-muted">{ms.more.syncLatency}</span>
              <span className="font-semibold">
                {ssh.last_latency_ms ?? 0} ms · {ssh.status}
              </span>
            </div>
          )}

          {/* Docker Containers */}
          {containers.length > 0 && (
            <div className="pt-2.5 border-t space-y-2" style={{ borderColor: 'var(--m-divider)' }}>
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1.5 text-xs font-bold">
                  <Container size={14} style={{ color: 'var(--m-accent)' }} />
                  <span>
                    {ms.more.containersTitle} ({displayedContainers.length}/{containers.length})
                  </span>
                </span>
                <button
                  type="button"
                  onClick={() => setShowAllContainers((v) => !v)}
                  className="text-[11px] font-semibold"
                  style={{ color: 'var(--m-accent)' }}
                >
                  {showAllContainers ? ms.more.showBotContainers : ms.more.showAllContainers}
                </button>
              </div>

              <div className="space-y-1.5">
                {displayedContainers.map((c) => (
                  <div
                    key={c.name}
                    className="px-3 py-2 rounded-xl m-tile flex items-center justify-between gap-2 text-xs"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <span
                        className={`h-2 w-2 rounded-full shrink-0 ${
                          c.running ? 'bg-emerald-500' : 'bg-rose-500'
                        }`}
                      />
                      <span className="font-mono font-semibold truncate">{c.name}</span>
                    </div>
                    <span className="text-[11px] m-text-muted shrink-0 truncate max-w-[140px]">
                      {c.status}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </section>
      )}

      {/* 5. LOGOUT BUTTON */}
      <button
        type="button"
        data-testid="mobile-logout-btn"
        onClick={onLogout}
        className="w-full py-3.5 rounded-2xl text-sm font-bold m-pill-neg flex items-center justify-center gap-2"
      >
        <LogOut size={16} />
        <span>{ms.more.logout}</span>
      </button>
    </div>
  );
};
