import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowLeft,
  ArrowLeftRight,
  Briefcase,
  MoreHorizontal,
  Pause,
  Play,
  RefreshCw,
  Sparkles,
  Wallet,
} from 'lucide-react';
import {
  fetchMe,
  fetchSnapshot,
  fetchWalletStatus,
  logoutUser,
  toggleBotState,
  triggerRefresh,
  updateUserProfile,
} from '../api';
import { isValidLang, useI18n, type LangCode } from '../i18n';
import type { AuthUser, BotData, ContourEnv, DashboardSnapshot, WalletStatusData } from '../types';
import { MobileAssistantScreen } from './MobileAssistantScreen';
import { MobileAuthScreen } from './MobileAuthScreen';
import { MobileConfirmSheet } from './MobileConfirmSheet';
import { MobileDealsScreen, type MobileDealsFilter } from './MobileDealsScreen';
import { MobileMoreScreen } from './MobileMoreScreen';
import { MobilePortfolioScreen } from './MobilePortfolioScreen';
import { MobileStrategyDetailScreen } from './MobileStrategyDetailScreen';
import { MobileWalletScreen } from './MobileWalletScreen';
import { getMobileStrings } from './mobileI18n';
import {
  isMobilePath,
  parseRequestedBotIdFromUrl,
  readStoredEnv,
  readStoredTheme,
  writeStoredEnv,
  writeStoredTheme,
} from './viewportMode';
import './mobile.css';

export type MobileTab = 'portfolio' | 'deals' | 'wallet' | 'assistant' | 'more';

interface MobileAppProps {
  onSwitchToDesktop: () => void;
}

export const MobileApp: React.FC<MobileAppProps> = ({ onSwitchToDesktop }) => {
  const { lang, t, setLang, setTimezone } = useI18n();
  const ms = getMobileStrings(lang);

  const [theme, setThemeState] = useState<'dark' | 'light'>(() => readStoredTheme());
  const [user, setUser] = useState<AuthUser | null>(null);
  const [authChecked, setAuthChecked] = useState(false);

  const [activeEnv, setActiveEnv] = useState<ContourEnv>(() => readStoredEnv());
  const [activeTab, setActiveTab] = useState<MobileTab>('portfolio');
  const [dealsInitialFilter, setDealsInitialFilter] = useState<MobileDealsFilter>('open');
  const [selectedBotId, setSelectedBotId] = useState<string | null>(() => {
    if (typeof window !== 'undefined') {
      return parseRequestedBotIdFromUrl(
        window.location.pathname,
        window.location.search,
        window.location.hash
      );
    }
    return null;
  });

  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [walletStatus, setWalletStatus] = useState<WalletStatusData | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [countdownNowMs, setCountdownNowMs] = useState(() => Date.now());

  // Bot Pause/Resume bottom sheet state
  const [pendingToggleBot, setPendingToggleBot] = useState<BotData | null>(null);
  const [toggleBusy, setToggleBusy] = useState(false);
  const [toggleError, setToggleError] = useState<string | null>(null);

  const setTheme = useCallback((next: 'dark' | 'light') => {
    setThemeState(next);
    writeStoredTheme(next);
  }, []);

  // Sync dark class & theme-color meta tag
  useEffect(() => {
    const root = document.documentElement;
    if (theme === 'dark') root.classList.add('dark');
    else root.classList.remove('dark');
    writeStoredTheme(theme);

    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute('content', theme === 'dark' ? '#0b0e14' : '#f3f5f8');
    }
  }, [theme]);

  // Check session on startup
  useEffect(() => {
    fetchMe()
      .then((res) => {
        setUser(res.user);
        if (isValidLang(res.user.language)) setLang(res.user.language);
        if (res.user.timezone) setTimezone(res.user.timezone);
      })
      .catch(() => {
        setUser(null);
      })
      .finally(() => {
        setAuthChecked(true);
      });
  }, [setLang, setTimezone]);

  // Countdown tick every 30s
  useEffect(() => {
    const id = window.setInterval(() => setCountdownNowMs(Date.now()), 30000);
    return () => window.clearInterval(id);
  }, []);

  const loadSnapshot = useCallback(
    async (force = false, targetEnv: ContourEnv = activeEnv) => {
      if (force) setRefreshing(true);
      try {
        const data = force ? await triggerRefresh(targetEnv) : await fetchSnapshot(targetEnv);
        setSnapshot(data);
        setCountdownNowMs(Date.now());
        setError(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : t.auth.errors.generic);
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [activeEnv, t.auth.errors.generic]
  );

  // Poll live telemetry when signed in
  useEffect(() => {
    if (!user) return;
    loadSnapshot(false, activeEnv);
    fetchWalletStatus(false)
      .then((res) => setWalletStatus(res.wallet))
      .catch(() => {});
    const id = window.setInterval(() => loadSnapshot(false, activeEnv), 30000);
    return () => window.clearInterval(id);
  }, [user, activeEnv, loadSnapshot]);

  const handleSelectEnv = useCallback(
    (nextEnv: ContourEnv) => {
      if (nextEnv === activeEnv) return;
      setActiveEnv(nextEnv);
      writeStoredEnv(nextEnv);
      setSelectedBotId(null);
      if (user) {
        loadSnapshot(false, nextEnv);
        if (nextEnv === 'live') {
          fetchWalletStatus(false)
            .then((res) => setWalletStatus(res.wallet))
            .catch(() => {});
        }
      }
    },
    [activeEnv, user, loadSnapshot]
  );

  const handleAuthenticated = (authedUser: AuthUser) => {
    setUser(authedUser);
    if (isValidLang(authedUser.language)) setLang(authedUser.language);
    if (authedUser.timezone) setTimezone(authedUser.timezone);
    setActiveTab('portfolio');
    setSelectedBotId(null);
  };

  const handleLogout = async () => {
    try {
      await logoutUser();
    } catch {
      // ignore
    }
    setUser(null);
    setWalletStatus(null);
    setSelectedBotId(null);
    setActiveTab('portfolio');
  };

  const handleSelectLanguage = (code: LangCode) => {
    if (user) {
      updateUserProfile({ language: code })
        .then((res) => setUser(res.user))
        .catch(() => {});
    }
  };

  const handleSelectTimezone = (tz: string) => {
    if (user) {
      updateUserProfile({ timezone: tz })
        .then((res) => setUser(res.user))
        .catch(() => {});
    }
  };

  const handleConfirmToggle = async (bot: BotData, action: 'pause' | 'resume') => {
    setToggleBusy(true);
    setToggleError(null);
    try {
      const res = await toggleBotState(bot.id, action);
      setSnapshot(res.snapshot);
      setPendingToggleBot(null);
    } catch (err) {
      setToggleError(err instanceof Error ? err.message : t.auth.errors.generic);
    } finally {
      setToggleBusy(false);
    }
  };

  const handleNavigateTab = (tab: MobileTab) => {
    setSelectedBotId(null);
    setActiveTab(tab);
    window.scrollTo({ top: 0 });
  };

  const handleSelectBot = (botId: string) => {
    setSelectedBotId(botId);
    window.scrollTo({ top: 0 });
  };

  const handleOpenDeals = (initialFilter: MobileDealsFilter = 'open') => {
    setDealsInitialFilter(initialFilter);
    setSelectedBotId(null);
    setActiveTab('deals');
    window.scrollTo({ top: 0 });
  };

  const selectedBot = useMemo(() => {
    if (!selectedBotId || !snapshot) return null;
    return snapshot.bots.find((b) => b.id === selectedBotId) || null;
  }, [selectedBotId, snapshot]);

  // Redirect cleanly to Mobile Overview (/m) if a direct strategy URL points to a hidden/missing bot
  useEffect(() => {
    if (!snapshot) return;
    if (selectedBotId && !selectedBot) {
      setSelectedBotId(null);
      setActiveTab('portfolio');
      if (typeof window !== 'undefined') {
        const nextUrl = isMobilePath(window.location.pathname) ? '/m' : '/';
        if (window.location.pathname !== nextUrl || window.location.search) {
          window.history.replaceState(null, '', nextUrl);
        }
      }
    } else if (
      !selectedBotId &&
      typeof window !== 'undefined' &&
      isMobilePath(window.location.pathname) &&
      window.location.pathname !== '/m'
    ) {
      window.history.replaceState(null, '', '/m');
    }
  }, [selectedBotId, selectedBot, snapshot]);

  const sshOk = snapshot?.ssh?.status === 'connected';
  const sshErr = snapshot?.ssh?.status === 'error';
  const isLive = activeEnv === 'live';
  const isMicroLive =
    (snapshot?.live_execution_mode || walletStatus?.live_bots?.live_execution_mode) === 'MICRO_LIVE';

  const navItems: Array<{
    key: MobileTab;
    label: string;
    Icon: React.ComponentType<{ size?: number | string; strokeWidth?: number | string }>;
  }> = [
    { key: 'portfolio', label: ms.tabs.portfolio, Icon: Briefcase },
    { key: 'deals', label: ms.tabs.deals, Icon: ArrowLeftRight },
    { key: 'wallet', label: ms.tabs.wallet, Icon: Wallet },
    { key: 'assistant', label: ms.tabs.assistant, Icon: Sparkles },
    { key: 'more', label: ms.tabs.more, Icon: MoreHorizontal },
  ];

  return (
    <div className="mobile-app" data-testid="mobile-app-root">
      {!authChecked ? (
        <div className="min-h-[100dvh] flex items-center justify-center p-6">
          <div className="m-card px-6 py-4 flex items-center gap-3 text-sm font-semibold">
            <RefreshCw size={18} className="animate-spin" style={{ color: 'var(--m-accent)' }} />
            <span>PolyHub…</span>
          </div>
        </div>
      ) : !user ? (
        <MobileAuthScreen
          theme={theme}
          onToggleTheme={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
          onAuthenticated={handleAuthenticated}
          onSwitchToDesktop={onSwitchToDesktop}
        />
      ) : (
        <>
          {/* TOP COMPACT 1-LINE HEADER */}
          <header className="m-header">
            <div className="m-header-inner">
              {selectedBot ? (
                <>
                  <button
                    type="button"
                    data-testid="mobile-back-btn"
                    onClick={() => setSelectedBotId(null)}
                    className="inline-flex items-center gap-1.5 text-sm font-bold py-1.5 pr-2 min-w-0"
                  >
                    <ArrowLeft size={18} className="shrink-0" />
                    <span className="truncate">{ms.header.backToPortfolio}</span>
                  </button>

                  <button
                    type="button"
                    data-testid="mobile-strategy-toggle-btn"
                    onClick={() => {
                      setToggleError(null);
                      setPendingToggleBot(selectedBot);
                    }}
                    className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-bold shrink-0 ${
                      selectedBot.state?.is_active ? 'm-pill-amber' : 'm-pill-pos'
                    }`}
                  >
                    {selectedBot.state?.is_active ? <Pause size={13} /> : <Play size={13} />}
                    <span>
                      {selectedBot.state?.is_active ? ms.strategy.pause : ms.strategy.start}
                    </span>
                  </button>
                </>
              ) : (
                <>
                  {/* Left: Segmented Paper | Live Contour Switcher */}
                  <div
                    role="group"
                    aria-label="Переключатель контура Paper / Live"
                    data-testid="mobile-env-switcher"
                    className="m-segment-pill inline-flex items-center text-xs shrink-0"
                  >
                    <button
                      type="button"
                      data-testid="mobile-env-paper"
                      aria-pressed={activeEnv === 'paper'}
                      onClick={() => handleSelectEnv('paper')}
                      className={`px-3 py-1.5 rounded-full font-bold transition-all ${
                        activeEnv === 'paper'
                          ? 'bg-blue-600 text-white shadow-sm'
                          : 'm-text-sec'
                      }`}
                    >
                      Paper
                    </button>
                    <button
                      type="button"
                      data-testid="mobile-env-live"
                      aria-pressed={activeEnv === 'live'}
                      onClick={() => handleSelectEnv('live')}
                      className={`px-2.5 py-1.5 rounded-full font-bold inline-flex items-center gap-1.5 transition-all whitespace-nowrap ${
                        isLive
                          ? isMicroLive
                            ? 'bg-emerald-600 text-white shadow-sm'
                            : 'bg-amber-500 text-slate-950 shadow-sm'
                          : 'm-text-sec'
                      }`}
                    >
                      <span
                        className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                          isLive
                            ? isMicroLive
                              ? 'bg-white animate-pulse'
                              : 'bg-slate-950 animate-pulse'
                            : 'bg-slate-400'
                        }`}
                      />
                      <span>
                        {isLive ? (isMicroLive ? 'LIVE · MICRO' : 'LIVE · DRY-RUN') : 'Live'}
                      </span>
                    </button>
                  </div>

                  {/* Right: Online Status Dot + Refresh */}
                  <div className="flex items-center gap-2 shrink-0">
                    <span
                      data-testid="mobile-online-indicator"
                      title={sshOk ? ms.header.online : sshErr ? ms.header.offline : ms.header.syncing}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-semibold m-tile"
                    >
                      <span
                        className={`h-2 w-2 rounded-full ${
                          sshOk
                            ? 'bg-emerald-500'
                            : sshErr
                              ? 'bg-rose-500'
                              : 'bg-amber-400 animate-pulse'
                        }`}
                      />
                      <span className="m-text-sec hidden min-[370px]:inline">
                        {sshOk ? ms.header.online : sshErr ? ms.header.offline : ms.header.syncing}
                      </span>
                    </span>

                    <button
                      type="button"
                      data-testid="mobile-refresh-btn"
                      onClick={() => loadSnapshot(true, activeEnv)}
                      disabled={refreshing}
                      aria-label={ms.header.refresh}
                      className="h-9 w-9 rounded-full m-tile flex items-center justify-center m-text-sec disabled:opacity-50 active:scale-95 transition-transform"
                    >
                      <RefreshCw size={16} className={refreshing ? 'animate-spin' : ''} />
                    </button>
                  </div>
                </>
              )}
            </div>
          </header>

          {/* MAIN CONTENT */}
          {activeTab === 'assistant' && !selectedBot ? (
            <MobileAssistantScreen activeEnv={activeEnv} />
          ) : (
            <main className="m-main">
              {error && (
                <div className="mb-3.5 p-3.5 rounded-2xl m-pill-neg text-xs font-medium flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <AlertTriangle size={15} className="shrink-0" />
                    <span className="truncate">{error}</span>
                  </div>
                  <button
                    type="button"
                    onClick={() => loadSnapshot(true, activeEnv)}
                    className="px-2.5 py-1 rounded-lg bg-white/20 font-bold shrink-0"
                  >
                    {t.overview.retry}
                  </button>
                </div>
              )}

              {selectedBot && snapshot ? (
                <MobileStrategyDetailScreen
                  bot={selectedBot}
                  theme={theme}
                  activeEnv={activeEnv}
                  collectedAt={snapshot.collected_at}
                  snapshotEvents={snapshot.env === activeEnv ? snapshot.events : undefined}
                  countdownNowMs={countdownNowMs}
                  onSnapshotRefresh={() => loadSnapshot(true, activeEnv)}
                  onSnapshotUpdated={(nextSnap) => setSnapshot(nextSnap)}
                />
              ) : activeTab === 'wallet' ? (
                <MobileWalletScreen
                  bots={snapshot?.bots || []}
                  vpsGeoblock={snapshot?.system?.geoblock}
                  walletData={walletStatus}
                  onWalletUpdated={setWalletStatus}
                />
              ) : activeTab === 'more' ? (
                <MobileMoreScreen
                  user={user}
                  snapshot={snapshot}
                  theme={theme}
                  onSetTheme={setTheme}
                  onSelectLanguage={handleSelectLanguage}
                  onSelectTimezone={handleSelectTimezone}
                  onSwitchToDesktop={onSwitchToDesktop}
                  onLogout={handleLogout}
                />
              ) : loading && !snapshot ? (
                <div className="m-card p-10 flex flex-col items-center justify-center gap-3 text-center">
                  <RefreshCw size={24} className="animate-spin" style={{ color: 'var(--m-accent)' }} />
                  <div className="text-sm font-semibold">{t.overview.syncing}</div>
                </div>
              ) : snapshot ? (
                activeTab === 'deals' ? (
                  <MobileDealsScreen
                    snapshot={snapshot}
                    activeEnv={activeEnv}
                    countdownNowMs={countdownNowMs}
                    initialFilter={dealsInitialFilter}
                    onSelectBot={handleSelectBot}
                  />
                ) : (
                  <MobilePortfolioScreen
                    snapshot={snapshot}
                    theme={theme}
                    activeEnv={activeEnv}
                    countdownNowMs={countdownNowMs}
                    onSelectBot={handleSelectBot}
                    onOpenDeals={handleOpenDeals}
                    onOpenWallet={() => handleNavigateTab('wallet')}
                    onOpenAssistant={() => handleNavigateTab('assistant')}
                  />
                )
              ) : null}
            </main>
          )}

          {/* BOTTOM FIXED 5-TAB NAVIGATION BAR */}
          <nav aria-label="Нижняя навигация" data-testid="mobile-tabbar" className="m-tabbar">
            <div className="m-tabbar-inner">
              {navItems.map(({ key, label, Icon }) => {
                const isActive = !selectedBot && activeTab === key;
                return (
                  <button
                    key={key}
                    type="button"
                    data-testid={`mobile-tab-${key}`}
                    aria-current={isActive ? 'page' : undefined}
                    onClick={() => handleNavigateTab(key)}
                    className={`m-tab-btn ${isActive ? 'm-tab-btn-active' : ''}`}
                  >
                    <Icon size={20} strokeWidth={isActive ? 2.3 : 1.85} />
                    <span className="text-[10.5px] font-semibold leading-none truncate max-w-full px-0.5">
                      {label}
                    </span>
                  </button>
                );
              })}
            </div>
          </nav>

          {/* BOT PAUSE / RESUME CONFIRMATION SHEET */}
          <MobileConfirmSheet
            bot={pendingToggleBot}
            busy={toggleBusy}
            error={toggleError}
            onCancel={() => {
              if (!toggleBusy) setPendingToggleBot(null);
            }}
            onConfirm={handleConfirmToggle}
          />
        </>
      )}
    </div>
  );
};

export default MobileApp;
