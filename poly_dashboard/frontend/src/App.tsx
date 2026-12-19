import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, RefreshCw, Smartphone } from 'lucide-react';
import { MobileApp } from './mobile/MobileApp';
import { getMobileStrings } from './mobile/mobileI18n';
import {
  isMobilePath,
  parseRequestedBotIdFromUrl,
  readStoredViewOverride,
  resolveAppMode,
  shouldShowReturnToMobileLink,
  writeStoredViewOverride,
  type StoredViewOverride,
} from './mobile/viewportMode';
import {
  fetchMe,
  fetchSnapshot,
  fetchWalletStatus,
  logoutUser,
  toggleBotState,
  triggerRefresh,
  updateUserProfile,
} from './api';
import { AccountScreen } from './components/AccountScreen';
import { AssistantWidget } from './components/AssistantWidget';
import { AuthScreen } from './components/AuthScreen';
import { BackgroundLayer } from './components/BackgroundLayer';
import { BotDetailScreen } from './components/BotDetailScreen';
import { EventsScreen } from './components/EventsScreen';
import { FilmGrainLayer } from './components/FilmGrainLayer';
import { AddBotModal, ConfirmToggleModal } from './components/Modals';
import { OverviewScreen } from './components/OverviewScreen';
import { PricingScreen } from './components/PricingScreen';
import { Sidebar } from './components/Sidebar';
import { SystemScreen } from './components/SystemScreen';
import { TopBar } from './components/TopBar';
import { WalletScreen } from './components/WalletScreen';
import { isValidLang, useI18n, type LangCode } from './i18n';
import type {
  ActiveRoute,
  AuthUser,
  BotData,
  ContourEnv,
  DashboardSnapshot,
  WalletStatusData,
} from './types';

const DesktopApp: React.FC = () => {
  const { t, setLang, setTimezone, botName } = useI18n();
  const [theme, setTheme] = useState<'dark' | 'light'>(() => {
    const saved = localStorage.getItem('polyhub-theme');
    return saved === 'light' ? 'light' : 'dark';
  });

  // Auth state
  const [user, setUser] = useState<AuthUser | null>(null);
  const [authChecked, setAuthChecked] = useState<boolean>(false);

  // Dashboard state
  const [activeEnv, setActiveEnv] = useState<ContourEnv>(() => {
    if (typeof window !== 'undefined') {
      const requestedBotId = parseRequestedBotIdFromUrl(
        window.location.pathname,
        window.location.search,
        window.location.hash
      );
      if (requestedBotId) {
        return requestedBotId.startsWith('live_') ? 'live' : 'paper';
      }
    }
    const saved = localStorage.getItem('polyhub-env');
    return saved === 'live' ? 'live' : 'paper';
  });
  const [route, setRoute] = useState<ActiveRoute>(() => {
    if (typeof window !== 'undefined') {
      const requestedBotId = parseRequestedBotIdFromUrl(
        window.location.pathname,
        window.location.search,
        window.location.hash
      );
      if (requestedBotId) {
        return { view: 'bot', botId: requestedBotId };
      }
    }
    return { view: 'overview' };
  });
  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [walletStatus, setWalletStatus] = useState<WalletStatusData | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [countdownNowMs, setCountdownNowMs] = useState<number>(() => Date.now());
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  // Modals state
  const [addBotOpen, setAddBotOpen] = useState(false);
  const [pendingToggleBot, setPendingToggleBot] = useState<BotData | null>(null);
  const [toggleBusy, setToggleBusy] = useState(false);
  const [toggleError, setToggleError] = useState<string | null>(null);

  // Sync dark/light class on <html>
  useEffect(() => {
    const root = document.documentElement;
    if (theme === 'dark') {
      root.classList.add('dark');
    } else {
      root.classList.remove('dark');
    }
    localStorage.setItem('polyhub-theme', theme);
  }, [theme]);

  // Check existing session cookie on startup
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

  // Local 30s countdown tick
  useEffect(() => {
    const cdId = window.setInterval(() => setCountdownNowMs(Date.now()), 30000);
    return () => window.clearInterval(cdId);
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

  const handleSelectEnv = useCallback(
    (nextEnv: ContourEnv) => {
      if (nextEnv === activeEnv) return;
      setActiveEnv(nextEnv);
      localStorage.setItem('polyhub-env', nextEnv);
      // Reset bot-detail route when switching contours so Paper/Live routes never collide
      setRoute((cur) => (cur.view === 'bot' ? { view: 'overview' } : cur));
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

  const handleAuthenticated = (authedUser: AuthUser) => {
    setUser(authedUser);
    if (isValidLang(authedUser.language)) setLang(authedUser.language);
    if (authedUser.timezone) setTimezone(authedUser.timezone);
    setRoute({ view: 'overview' });
  };

  const handleLogout = async () => {
    try {
      await logoutUser();
    } catch {
      // ignore
    }
    setUser(null);
    setWalletStatus(null);
    setRoute({ view: 'overview' });
  };

  const handleSelectLanguage = (code: LangCode) => {
    if (user) {
      updateUserProfile({ language: code })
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

  const selectedBot = useMemo(() => {
    if (route.view !== 'bot' || !snapshot) return null;
    return snapshot.bots.find((b) => b.id === route.botId) || null;
  }, [route, snapshot]);

  // Redirect cleanly to Overview when visiting a hidden/removed strategy URL (e.g. /bots/poly_weather)
  // and keep desktop URL in sync with /bots/<botId> and /
  useEffect(() => {
    if (!snapshot) return;
    if (route.view === 'bot' && !selectedBot) {
      setRoute({ view: 'overview' });
      if (typeof window !== 'undefined' && window.location.pathname !== '/') {
        window.history.replaceState(null, '', '/');
      }
    } else if (
      route.view === 'bot' &&
      selectedBot &&
      typeof window !== 'undefined' &&
      !isMobilePath(window.location.pathname)
    ) {
      const desired = `/bots/${selectedBot.id}`;
      if (window.location.pathname !== desired) {
        window.history.replaceState(null, '', desired);
      }
    } else if (
      route.view === 'overview' &&
      typeof window !== 'undefined' &&
      window.location.pathname !== '/' &&
      !isMobilePath(window.location.pathname)
    ) {
      window.history.replaceState(null, '', '/');
    }
  }, [route, snapshot, selectedBot]);

  const headerTitle = useMemo(() => {
    if (route.view === 'overview') return t.nav.overview;
    if (route.view === 'bot' && selectedBot) {
      return botName(selectedBot.module_type, selectedBot.name);
    }
    if (route.view === 'events') return t.nav.deals;
    if (route.view === 'wallet') return t.wallet.title;
    if (route.view === 'pricing') return t.nav.pricing;
    if (route.view === 'account') return t.nav.account;
    return t.nav.system;
  }, [route, selectedBot, t, botName]);

  return (
    <div className="relative min-h-screen flex">
      {/* Volumetric Glassmorphism Backdrop + 2x Retina Luminance-Reactive Film Grain */}
      <BackgroundLayer theme={theme} />
      <FilmGrainLayer />

      {!authChecked ? (
        <div className="relative z-10 min-h-screen w-full flex items-center justify-center">
          <div className="glass-card px-8 py-6 flex items-center gap-3 text-sm font-medium text-slate-900 dark:text-white">
            <RefreshCw size={18} className="animate-spin text-blue-500" />
            <span>PolyHub…</span>
          </div>
        </div>
      ) : !user ? (
        <AuthScreen
          theme={theme}
          onToggleTheme={() => setTheme((cur) => (cur === 'dark' ? 'light' : 'dark'))}
          onAuthenticated={handleAuthenticated}
        />
      ) : (
        <div className="relative z-10 min-h-screen flex w-full">
          <Sidebar
            bots={snapshot?.bots || []}
            route={route}
            onNavigate={setRoute}
            theme={theme}
            onToggleTheme={() => setTheme((cur) => (cur === 'dark' ? 'light' : 'dark'))}
            mobileOpen={mobileMenuOpen}
            onCloseMobile={() => setMobileMenuOpen(false)}
          />

          <div className="flex-1 flex flex-col min-w-0">
            <TopBar
              title={headerTitle}
              user={user}
              ssh={snapshot?.ssh}
              activeEnv={activeEnv}
              liveExecutionMode={snapshot?.live_execution_mode || walletStatus?.live_bots?.live_execution_mode}
              tradingMode={
                walletStatus?.live_bots?.any_micro_live
                  ? 'micro_live'
                  : walletStatus?.trading_mode || 'paper'
              }
              refreshing={refreshing}
              onSelectEnv={handleSelectEnv}
              onRefresh={() => loadSnapshot(true, activeEnv)}
              onOpenWallet={() => setRoute({ view: 'wallet' })}
              onOpenPricing={() => setRoute({ view: 'pricing' })}
              onOpenAccount={(tab) => setRoute({ view: 'account', tab })}
              onLogout={handleLogout}
              onSelectLanguage={handleSelectLanguage}
              onOpenMobileMenu={() => setMobileMenuOpen(true)}
              onOpenOverview={() => setRoute({ view: 'overview' })}
            />

            <main className="flex-1 px-3.5 sm:px-7 py-4 sm:py-6 max-w-[1860px] w-full mx-auto overflow-x-clip">
              {error && (
                <div className="mb-6 p-4 rounded-2xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200 flex items-center justify-between gap-3 backdrop-blur-xl">
                  <div className="flex items-center gap-2">
                    <AlertTriangle size={15} className="shrink-0" />
                    <span>{error}</span>
                  </div>
                  <button
                    type="button"
                    onClick={() => loadSnapshot(true)}
                    className="px-3 py-1 rounded-lg bg-rose-500/20 hover:bg-rose-500/30 font-semibold"
                  >
                    {t.overview.retry}
                  </button>
                </div>
              )}

              {route.view === 'pricing' ? (
                <PricingScreen />
              ) : route.view === 'wallet' ? (
                <WalletScreen
                  bots={snapshot?.bots || []}
                  vpsGeoblock={snapshot?.system?.geoblock}
                  walletData={walletStatus}
                  onWalletUpdated={setWalletStatus}
                  onOpenBotSettings={(botId) => setRoute({ view: 'bot', botId, tab: 'settings' })}
                />
              ) : route.view === 'account' ? (
                <AccountScreen
                  user={user}
                  initialTab={route.tab || 'profile'}
                  onUserUpdated={setUser}
                  onOpenPricing={() => setRoute({ view: 'pricing' })}
                  onLogout={handleLogout}
                />
              ) : loading && !snapshot ? (
                <div className="glass-card p-14 flex flex-col items-center justify-center text-center gap-3">
                  <RefreshCw size={26} className="animate-spin text-blue-500" />
                  <div className="text-sm font-semibold text-slate-900 dark:text-white">
                    {t.overview.syncing}
                  </div>
                </div>
              ) : snapshot ? (
                <>
                  {route.view === 'overview' && (
                    <OverviewScreen
                      snapshot={snapshot}
                      theme={theme}
                      activeEnv={activeEnv}
                      walletStatus={walletStatus}
                      countdownNowMs={countdownNowMs}
                      onSelectBot={(botId) => setRoute({ view: 'bot', botId })}
                      onRequestToggleBot={(bot) => {
                        setToggleError(null);
                        setPendingToggleBot(bot);
                      }}
                      onOpenWallet={() => setRoute({ view: 'wallet' })}
                    />
                  )}

                  {route.view === 'bot' && selectedBot && (
                    <BotDetailScreen
                      bot={selectedBot}
                      theme={theme}
                      activeEnv={activeEnv}
                      collectedAt={snapshot.collected_at}
                      snapshotEvents={snapshot.env === activeEnv ? snapshot.events : undefined}
                      countdownNowMs={countdownNowMs}
                      initialTab={route.tab || 'overview'}
                      onBack={() => setRoute({ view: 'overview' })}
                      onRequestToggleBot={(bot) => {
                        setToggleError(null);
                        setPendingToggleBot(bot);
                      }}
                      onSnapshotRefresh={() => loadSnapshot(true, activeEnv)}
                      onSnapshotUpdated={(nextSnap) => setSnapshot(nextSnap)}
                    />
                  )}

                  {route.view === 'events' && (
                    <EventsScreen
                      events={snapshot.events}
                      bots={snapshot.bots}
                      activeEnv={activeEnv}
                      onSelectBot={(botId) => setRoute({ view: 'bot', botId })}
                    />
                  )}

                  {route.view === 'system' && (
                    <SystemScreen
                      snapshot={snapshot}
                      onSelectBot={(botId) => setRoute({ view: 'bot', botId })}
                      onOpenAddBot={() => setAddBotOpen(true)}
                    />
                  )}
                </>
              ) : null}
            </main>
          </div>
        </div>
      )}

      {/* Modals */}
      <ConfirmToggleModal
        bot={pendingToggleBot}
        busy={toggleBusy}
        error={toggleError}
        onCancel={() => {
          if (!toggleBusy) setPendingToggleBot(null);
        }}
        onConfirm={handleConfirmToggle}
      />

      <AddBotModal open={addBotOpen} onClose={() => setAddBotOpen(false)} />

      {/* Floating Read-Only Vertex AI Assistant Widget (authenticated owner only) */}
      {user && (
        <AssistantWidget
          env={activeEnv}
          bots={snapshot?.bots || []}
          initialBalanceUsd={snapshot?.summary?.initial_balance_usd}
        />
      )}
    </div>
  );
};

export const App: React.FC = () => {
  const { lang } = useI18n();
  const [viewportWidth, setViewportWidth] = useState<number>(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280
  );
  const [pathname, setPathname] = useState<string>(() =>
    typeof window !== 'undefined' ? window.location.pathname : '/'
  );
  const [viewOverride, setViewOverride] = useState<StoredViewOverride>(() =>
    readStoredViewOverride()
  );

  useEffect(() => {
    const onResize = () => setViewportWidth(window.innerWidth);
    const onPopState = () => setPathname(window.location.pathname);
    window.addEventListener('resize', onResize);
    window.addEventListener('popstate', onPopState);
    return () => {
      window.removeEventListener('resize', onResize);
      window.removeEventListener('popstate', onPopState);
    };
  }, []);

  const mode = resolveAppMode({
    pathname,
    viewportWidth,
    storedOverride: viewOverride,
  });

  const handleSwitchToDesktop = useCallback(() => {
    writeStoredViewOverride('desktop');
    setViewOverride('desktop');
    if (typeof window !== 'undefined' && isMobilePath(window.location.pathname)) {
      window.history.replaceState(null, '', '/');
      setPathname('/');
    }
  }, []);

  const handleSwitchToMobile = useCallback(() => {
    writeStoredViewOverride(null);
    setViewOverride(null);
  }, []);

  if (mode === 'mobile') {
    return <MobileApp onSwitchToDesktop={handleSwitchToDesktop} />;
  }

  const showMobileReturn = shouldShowReturnToMobileLink({ mode, viewportWidth });
  const ms = getMobileStrings(lang);

  if (!showMobileReturn) {
    return <DesktopApp />;
  }

  return (
    <>
      <DesktopApp />
      <button
        type="button"
        data-testid="return-to-mobile-btn"
        onClick={handleSwitchToMobile}
        className="fixed bottom-3 left-3 z-50 inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full text-[11px] font-semibold bg-slate-900/85 dark:bg-white/15 text-white border border-white/20 backdrop-blur-md shadow-lg"
      >
        <Smartphone size={12} />
        <span>{ms.more.returnToMobile}</span>
      </button>
    </>
  );
};

export default App;
