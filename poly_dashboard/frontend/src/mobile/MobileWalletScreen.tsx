import React, { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Circle,
  Copy,
  ExternalLink,
  Globe,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Unlink,
  Wallet,
} from 'lucide-react';
import {
  checkWalletProxyApi,
  connectWalletApi,
  disconnectWalletApi,
  fetchWalletStatus,
  updateWalletLimitsApi,
} from '../api';
import { useI18n } from '../i18n';
import type { BotData, GeoblockInfo, WalletStatusData } from '../types';
import { fmtUsd, shortAddress } from '../utils/format';
import { getMobileStrings } from './mobileI18n';

interface MobileWalletScreenProps {
  bots: BotData[];
  vpsGeoblock?: GeoblockInfo;
  walletData: WalletStatusData | null;
  onWalletUpdated: (data: WalletStatusData) => void;
}

export const MobileWalletScreen: React.FC<MobileWalletScreenProps> = ({
  bots,
  vpsGeoblock,
  walletData,
  onWalletUpdated,
}) => {
  const { lang, t, botName } = useI18n();
  const ms = getMobileStrings(lang);
  const w = t.wallet;

  const [status, setStatus] = useState<WalletStatusData | null>(walletData);
  const [loading, setLoading] = useState(!walletData);
  const [refreshing, setRefreshing] = useState(false);

  const [addressInput, setAddressInput] = useState(walletData?.wallet_address || '');
  const [connectBusy, setConnectBusy] = useState(false);
  const [connectErr, setConnectErr] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [copiedDep, setCopiedDep] = useState(false);

  const [proxyInput, setProxyInput] = useState('');
  const [proxyBusy, setProxyBusy] = useState(false);
  const [proxyErr, setProxyErr] = useState<string | null>(null);
  const [showProxyEdit, setShowProxyEdit] = useState(false);

  const [maxTrade, setMaxTrade] = useState(String(walletData?.limits.max_trade_pct ?? 3));
  const [dailyStop, setDailyStop] = useState(String(walletData?.limits.daily_stop_loss_pct ?? 15));
  const [maxUtil, setMaxUtil] = useState(String(walletData?.limits.max_utilization_pct ?? 60));
  const [allowedStrats, setAllowedStrats] = useState<string[]>(
    walletData?.limits.allowed_strategies ?? ['poly_copy', 'poly_crypto', 'poly_sport']
  );
  const [limitsBusy, setLimitsBusy] = useState(false);
  const [limitsNotice, setLimitsNotice] = useState<string | null>(null);
  const [limitsErr, setLimitsErr] = useState<string | null>(null);

  const mapError = useCallback(
    (code: string) => {
      const errs = w.errors as Record<string, string>;
      return errs[code] || code || w.errors.generic;
    },
    [w.errors]
  );

  const syncFrom = useCallback(
    (next: WalletStatusData) => {
      setStatus(next);
      onWalletUpdated(next);
      if (next.wallet_address) setAddressInput(next.wallet_address);
      setMaxTrade(String(next.limits.max_trade_pct));
      setDailyStop(String(next.limits.daily_stop_loss_pct));
      setMaxUtil(String(next.limits.max_utilization_pct));
      setAllowedStrats(next.limits.allowed_strategies);
    },
    [onWalletUpdated]
  );

  const loadWallet = useCallback(
    async (force = false) => {
      if (force) setRefreshing(true);
      try {
        const res = await fetchWalletStatus(force);
        syncFrom(res.wallet);
      } catch {
        // ignore
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [syncFrom]
  );

  useEffect(() => {
    loadWallet(false);
  }, [loadWallet]);

  const handleConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    setConnectBusy(true);
    setConnectErr(null);
    try {
      const res = await connectWalletApi({
        wallet_address: addressInput.trim(),
        connection_mode: 'watch_only',
      });
      syncFrom(res.wallet);
    } catch (err) {
      setConnectErr(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setConnectBusy(false);
    }
  };

  const handleDisconnect = async () => {
    setConnectBusy(true);
    try {
      const res = await disconnectWalletApi();
      syncFrom(res.wallet);
      setAddressInput('');
    } finally {
      setConnectBusy(false);
    }
  };

  const handleProxyCheck = async (useInput: boolean) => {
    setProxyBusy(true);
    setProxyErr(null);
    try {
      const res = await checkWalletProxyApi(
        useInput
          ? { proxy_url: proxyInput.trim(), save_proxy: true }
          : { proxy_url: '', save_proxy: false }
      );
      syncFrom(res.wallet);
      if (useInput && res.check.ok) {
        setProxyInput('');
        setShowProxyEdit(false);
      }
      if (!res.check.ok && res.check.error) {
        setProxyErr(res.check.error);
      }
    } catch (err) {
      setProxyErr(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setProxyBusy(false);
    }
  };

  const handleSaveLimits = async (e: React.FormEvent) => {
    e.preventDefault();
    setLimitsBusy(true);
    setLimitsNotice(null);
    setLimitsErr(null);
    try {
      const res = await updateWalletLimitsApi({
        max_trade_pct: Number(maxTrade),
        daily_stop_loss_pct: Number(dailyStop),
        max_utilization_pct: Number(maxUtil),
        allowed_strategies: allowedStrats,
      });
      syncFrom(res.wallet);
      setLimitsNotice(ms.wallet.saved);
    } catch (err) {
      setLimitsErr(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setLimitsBusy(false);
    }
  };

  const toggleStrat = (id: string) => {
    setAllowedStrats((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  if (loading && !status) {
    return (
      <div className="m-card p-10 flex items-center justify-center gap-2.5 text-xs m-text-muted">
        <RefreshCw size={16} className="animate-spin" style={{ color: 'var(--m-accent)' }} />
        <span>{w.connecting}</span>
      </div>
    );
  }

  const onchain = status?.onchain;
  const readiness = status?.readiness;
  const proxyInfo = status?.proxy;
  const liveBots = status?.live_bots;
  const anyMicroLive = Boolean(liveBots?.any_micro_live);
  const liveBotModeEntries = Object.values(liveBots?.bots || {});
  const resolveLiveBotLabel = (botId: string): string => {
    const baseType = botId.startsWith('live_') ? botId.slice(5) : botId;
    return botName(baseType, botId);
  };
  const pusdBalance = onchain?.pusd_balance ?? onchain?.usdc_e_balance ?? 0;
  const eoaPusdBalance = onchain?.eoa_pusd_balance ?? 0;
  const usdcEBalance = onchain?.usdc_e_balance ?? 0;
  const depositWalletAddr = onchain?.deposit_wallet_deployed ? onchain.deposit_wallet_address || null : null;
  const hasEoaPusdRemainder = Boolean(depositWalletAddr) && eoaPusdBalance > 0.004;
  const hasUnwrappedUsdcE = onchain?.pusd_balance !== undefined && usdcEBalance > 0.004;
  const collateralOk = Boolean(onchain?.pusd_recommended_ok ?? onchain?.usdc_e_recommended_ok);
  const approvedCount = onchain?.approved_count ?? (onchain?.allowances_ok ? 8 : 0);
  const totalRequired = onchain?.total_required ?? 8;

  // Fallback to VPS geoblock when proxy status not explicitly tested yet
  const proxyStatus =
    proxyInfo?.geoblock_status ||
    (vpsGeoblock?.blocked === false
      ? 'ALLOWED'
      : vpsGeoblock?.blocked === true
        ? 'BLOCKED'
        : null);
  const proxyCountry = proxyInfo?.country || vpsGeoblock?.country || 'LV';
  const proxyIp = proxyInfo?.ip || vpsGeoblock?.ip || '—';

  const checklist = [
    { key: 'wallet', done: Boolean(readiness?.steps.wallet_connected), title: w.step1Title },
    { key: 'balances', done: Boolean(readiness?.steps.balances_ready), title: w.step2Title },
    { key: 'allowances', done: Boolean(readiness?.steps.allowances_ready), title: w.step3Title },
    { key: 'proxy', done: Boolean(readiness?.steps.proxy_ready), title: w.step4Title },
    { key: 'limits', done: Boolean(readiness?.steps.limits_ready), title: w.step5Title },
  ];

  const availableStrategies =
    bots.length > 0
      ? bots.map((b) => ({ id: b.id, label: botName(b.module_type, b.name), color: b.accent_color }))
      : [
          { id: 'poly_copy', label: botName('poly_copy', 'Копитрейдер'), color: '#3b82f6' },
          { id: 'poly_crypto', label: botName('poly_crypto', 'Крипто-опционы'), color: '#8b5cf6' },
          { id: 'poly_sport', label: botName('poly_sport', 'Спорт-Value'), color: '#f59e0b' },
        ];

  return (
    <div data-testid="mobile-wallet-screen" className="space-y-3.5">
      {/* 1. ON-CHAIN BALANCES HERO CARD */}
      <section className="m-card p-5 space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <div className="h-9 w-9 rounded-2xl m-pill-accent flex items-center justify-center shrink-0">
              <Wallet size={18} />
            </div>
            <div className="min-w-0">
              <h1 className="text-[15px] font-bold truncate">{ms.wallet.title}</h1>
              <div className="text-[11px] m-text-muted">Polygon Mainnet</div>
            </div>
          </div>

          <button
            type="button"
            data-testid="mobile-wallet-refresh-btn"
            onClick={() => loadWallet(true)}
            disabled={refreshing}
            className="px-3 py-1.5 rounded-full text-xs font-semibold m-tile inline-flex items-center gap-1.5 shrink-0 disabled:opacity-50"
          >
            <RefreshCw size={13} className={refreshing ? 'animate-spin' : ''} />
            <span>{ms.header.refresh}</span>
          </button>
        </div>

        {/* Live Status Strip when at least one visible Live bot runs MICRO_LIVE */}
        {anyMicroLive && liveBotModeEntries.length > 0 && (
          <div
            data-testid="mobile-live-hybrid-strip"
            className="p-3 rounded-2xl m-pill-pos space-y-2"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-[11px] font-extrabold tracking-wide">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                LIVE · MICRO-LIVE
              </span>
              <span className="text-[10.5px] opacity-80 font-medium">Read-only</span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5 text-[10.5px] font-bold">
              {liveBotModeEntries.map((item) => {
                const isReal = item.execution_mode === 'MICRO_LIVE' || item.execution_mode === 'LIVE';
                return (
                  <span
                    key={`m-wallet-${item.bot_id}`}
                    className={`px-2 py-0.5 rounded-full ${isReal ? 'bg-emerald-500/20' : 'm-pill-amber'}`}
                  >
                    {resolveLiveBotLabel(item.bot_id)}:{' '}
                    {item.execution_mode === 'LIVE_DRY_RUN' ? 'DRY-RUN' : item.execution_mode}
                  </span>
                );
              })}
            </div>
          </div>
        )}

        {/* Large pUSD + POL */}
        <div className="grid grid-cols-2 gap-2.5 tabular-nums">
          <div className="m-tile p-3.5 space-y-1">
            <div className="flex items-center justify-between text-[11px] m-text-muted">
              <span className="truncate">{ms.wallet.usdcBalance}</span>
              <span
                className={`h-2 w-2 rounded-full shrink-0 ${
                  collateralOk ? 'bg-emerald-500' : 'bg-amber-400'
                }`}
              />
            </div>
            <div
              data-testid="mobile-wallet-pusd"
              className="text-2xl font-extrabold tracking-tight leading-none pt-0.5"
            >
              {fmtUsd(pusdBalance)}
            </div>
            <div className="text-[10.5px] m-text-muted truncate">
              {depositWalletAddr ? 'Deposit Wallet · V2' : 'CLOB V2 · Polygon'}
            </div>
            {hasEoaPusdRemainder && (
              <div className="text-[10px] m-text-muted truncate">
                EOA pUSD: {fmtUsd(eoaPusdBalance)}
              </div>
            )}
            {hasUnwrappedUsdcE && (
              <div className="text-[10px] m-text-muted truncate">
                USDC.e: {fmtUsd(usdcEBalance)}
              </div>
            )}
          </div>

          <div className="m-tile p-3.5 space-y-1">
            <div className="flex items-center justify-between text-[11px] m-text-muted">
              <span>{ms.wallet.polBalance}</span>
              <span
                className={`h-2 w-2 rounded-full ${
                  onchain?.gas_ok ? 'bg-emerald-500' : 'bg-amber-400'
                }`}
              />
            </div>
            <div
              data-testid="mobile-wallet-pol"
              className="text-2xl font-extrabold tracking-tight leading-none pt-0.5"
            >
              {(onchain?.pol_balance ?? 0).toFixed(2)}
            </div>
            <div className="text-[10.5px] m-text-muted">POL</div>
          </div>
        </div>

        {onchain?.native_usdc_warning && (
          <div className="p-3 rounded-xl m-pill-amber text-xs flex items-start gap-2">
            <AlertTriangle size={15} className="shrink-0 mt-0.5" />
            <div>
              <div className="font-bold">
                {w.nativeUsdcWarningTitle} ({fmtUsd(onchain.usdc_native_balance)})
              </div>
              <div className="text-[11px] opacity-90 mt-0.5">{w.nativeUsdcWarningText}</div>
            </div>
          </div>
        )}

        {/* Connected address bar or Connect form */}
        {status?.wallet_address ? (
          <div className="space-y-2.5">
            <div className="p-3 rounded-2xl m-tile flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 min-w-0">
                <span className="h-2 w-2 rounded-full bg-emerald-500 shrink-0" />
                <span className="font-mono text-xs font-semibold truncate">
                  {shortAddress(status.wallet_address)}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    navigator.clipboard?.writeText(status.wallet_address || '');
                    setCopied(true);
                    setTimeout(() => setCopied(false), 1500);
                  }}
                  className="p-1 m-text-muted"
                  aria-label="Скопировать адрес"
                >
                  {copied ? <Check size={14} className="m-text-pos" /> : <Copy size={14} />}
                </button>
                <a
                  href={`https://polygonscan.com/address/${status.wallet_address}`}
                  target="_blank"
                  rel="noreferrer"
                  className="p-1 m-text-muted"
                  aria-label="PolygonScan"
                >
                  <ExternalLink size={13} />
                </a>
              </div>

              <button
                type="button"
                onClick={handleDisconnect}
                disabled={connectBusy}
                className="px-2.5 py-1 rounded-xl text-[11px] font-semibold m-pill-neg inline-flex items-center gap-1 shrink-0"
              >
                <Unlink size={11} />
                <span>{ms.wallet.disconnectWallet}</span>
              </button>
            </div>

            {depositWalletAddr && (
              <div
                data-testid="mobile-wallet-deposit-addr"
                className="px-3 py-2 rounded-2xl m-tile flex items-center justify-between gap-2 text-xs"
              >
                <span className="text-[11px] font-semibold m-text-pos shrink-0">Deposit Wallet</span>
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="font-mono text-[11.5px] font-semibold truncate">
                    {shortAddress(depositWalletAddr)}
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      navigator.clipboard?.writeText(depositWalletAddr);
                      setCopiedDep(true);
                      setTimeout(() => setCopiedDep(false), 1500);
                    }}
                    className="p-0.5 m-text-muted"
                    aria-label="Скопировать адрес Deposit Wallet"
                  >
                    {copiedDep ? <Check size={13} className="m-text-pos" /> : <Copy size={13} />}
                  </button>
                  <a
                    href={`https://polygonscan.com/address/${depositWalletAddr}`}
                    target="_blank"
                    rel="noreferrer"
                    className="p-0.5 m-text-muted"
                    aria-label="Deposit Wallet PolygonScan"
                  >
                    <ExternalLink size={12} />
                  </a>
                </div>
              </div>
            )}

            <div className="flex items-center justify-between text-xs px-1">
              <span className="m-text-muted">{w.allowancesLabel}</span>
              <span
                data-testid="mobile-wallet-allowances"
                className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold ${
                  onchain?.allowances_ok ? 'm-pill-pos' : 'm-pill-amber'
                }`}
              >
                {onchain?.allowances_ok
                  ? `${ms.wallet.allowancesOk} (${approvedCount}/${totalRequired})`
                  : `${ms.wallet.allowancesNeeded} (${approvedCount}/${totalRequired})`}
              </span>
            </div>
          </div>
        ) : (
          <form onSubmit={handleConnect} className="space-y-2.5 pt-1">
            {connectErr && <div className="p-2.5 rounded-xl m-pill-neg text-xs">{connectErr}</div>}
            <input
              type="text"
              value={addressInput}
              onChange={(e) => setAddressInput(e.target.value)}
              placeholder="0x… (Polygon address)"
              className="m-input font-mono"
            />
            <button
              type="submit"
              disabled={connectBusy || !addressInput.trim()}
              className="w-full py-3 rounded-2xl text-xs font-bold text-white bg-blue-600 disabled:opacity-50"
            >
              {connectBusy ? w.connecting : ms.wallet.connectWallet}
            </button>
          </form>
        )}
      </section>

      {/* 2. LIVE READINESS CHECKLIST (3 / 5) */}
      <section data-testid="mobile-wallet-readiness" className="m-card p-5 space-y-3.5">
        <div className="flex items-center justify-between gap-2 tabular-nums">
          <h2 className="text-[15px] font-bold">{ms.wallet.readinessTitle}</h2>
          <span
            className={`px-2.5 py-0.5 rounded-full text-xs font-extrabold ${
              readiness?.can_enable_live ? 'm-pill-pos' : 'm-pill-accent'
            }`}
          >
            {readiness?.completed_count ?? 0} / {readiness?.total_count ?? 5}
          </span>
        </div>

        <div
          className="h-2 w-full rounded-full overflow-hidden"
          style={{ backgroundColor: 'var(--m-surface-muted)' }}
        >
          <div
            className="h-full rounded-full transition-all duration-300"
            style={{
              width: `${readiness?.progress_pct ?? 0}%`,
              backgroundColor: readiness?.can_enable_live ? '#16a34a' : '#2563eb',
            }}
          />
        </div>

        <div className="space-y-2.5 pt-1">
          {checklist.map((item) => (
            <div key={item.key} className="flex items-center gap-2.5 text-xs">
              {item.done ? (
                <CheckCircle2 size={17} className="m-text-pos shrink-0" />
              ) : (
                <Circle size={17} className="m-text-muted shrink-0 opacity-50" />
              )}
              <span className={item.done ? 'font-semibold' : 'm-text-muted'}>{item.title}</span>
            </div>
          ))}
        </div>
      </section>

      {/* 3. PROXY & GEOBLOCK CARD */}
      <section className="m-card p-5 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Globe size={17} style={{ color: 'var(--m-accent)' }} />
            <h2 className="text-[15px] font-bold">{ms.wallet.proxyTitle}</h2>
          </div>

          <span
            className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-bold ${
              proxyStatus === 'ALLOWED'
                ? 'm-pill-pos'
                : proxyStatus === 'BLOCKED'
                  ? 'm-pill-neg'
                  : 'm-pill-amber'
            }`}
          >
            {proxyStatus === 'ALLOWED' ? <ShieldCheck size={12} /> : <ShieldAlert size={12} />}
            <span>
              {proxyCountry} · {proxyStatus || 'CHECK'}
            </span>
          </span>
        </div>

        <div className="flex items-center justify-between text-xs m-text-muted tabular-nums">
          <span className="font-mono truncate">{proxyIp}</span>
          {proxyInfo?.proxy_masked && <span className="truncate max-w-[160px]">{proxyInfo.proxy_masked}</span>}
        </div>

        {proxyErr && <div className="p-2.5 rounded-xl m-pill-neg text-xs">{proxyErr}</div>}

        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={proxyBusy}
            onClick={() => handleProxyCheck(false)}
            className="flex-1 py-2.5 rounded-xl text-xs font-semibold m-tile disabled:opacity-50"
          >
            {proxyBusy ? ms.wallet.proxyChecking : ms.wallet.checkProxy}
          </button>
          <button
            type="button"
            onClick={() => setShowProxyEdit((v) => !v)}
            className="px-3.5 py-2.5 rounded-xl text-xs font-semibold m-tile m-text-sec"
          >
            URL
          </button>
        </div>

        {showProxyEdit && (
          <div className="space-y-2 pt-1">
            <input
              type="text"
              value={proxyInput}
              onChange={(e) => setProxyInput(e.target.value)}
              placeholder="http://user:pass@host:port"
              className="m-input font-mono"
            />
            <button
              type="button"
              disabled={proxyBusy || !proxyInput.trim()}
              onClick={() => handleProxyCheck(true)}
              className="w-full py-2.5 rounded-xl text-xs font-bold text-white bg-blue-600 disabled:opacity-50"
            >
              {w.proxyCheckBtn}
            </button>
          </div>
        )}
      </section>

      {/* 4. LIVE RISK LIMITS FORM */}
      <section className="m-card p-5 space-y-4">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-[15px] font-bold">{ms.wallet.limitsTitle}</h2>
          <span
            className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold uppercase ${
              anyMicroLive ? 'm-pill-pos' : 'm-tile m-text-sec'
            }`}
          >
            {anyMicroLive ? 'MICRO-LIVE' : status?.trading_mode || 'paper'}
          </span>
        </div>

        {limitsNotice && (
          <div className="p-3 rounded-xl m-pill-pos text-xs font-semibold">{limitsNotice}</div>
        )}
        {limitsErr && (
          <div className="p-3 rounded-xl m-pill-neg text-xs font-semibold">{limitsErr}</div>
        )}

        <form onSubmit={handleSaveLimits} className="space-y-3">
          <div className="grid grid-cols-2 gap-2.5">
            <div>
              <label className="block text-[11.5px] font-medium m-text-muted mb-1">
                {w.maxTradeLabel}
              </label>
              <input
                type="number"
                inputMode="decimal"
                min={0.5}
                max={25}
                step="0.5"
                value={maxTrade}
                onChange={(e) => setMaxTrade(e.target.value)}
                className="m-input tabular-nums font-semibold"
              />
            </div>
            <div>
              <label className="block text-[11.5px] font-medium m-text-muted mb-1">
                {w.dailyStopLabel}
              </label>
              <input
                type="number"
                inputMode="decimal"
                min={1}
                max={50}
                step="1"
                value={dailyStop}
                onChange={(e) => setDailyStop(e.target.value)}
                className="m-input tabular-nums font-semibold"
              />
            </div>
          </div>

          <div>
            <label className="block text-[11.5px] font-medium m-text-muted mb-1">
              {w.maxUtilLabel}
            </label>
            <input
              type="number"
              inputMode="decimal"
              min={5}
              max={100}
              step="5"
              value={maxUtil}
              onChange={(e) => setMaxUtil(e.target.value)}
              className="m-input tabular-nums font-semibold"
            />
          </div>

          <div>
            <div className="text-[11.5px] font-medium m-text-muted mb-1.5">
              {w.allowedStrategiesLabel}
            </div>
            <div className="flex flex-wrap gap-1.5">
              {availableStrategies.map((s) => {
                const active = allowedStrats.includes(s.id);
                return (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => toggleStrat(s.id)}
                    className={`px-3 py-1.5 rounded-full text-xs font-semibold transition-colors ${
                      active ? 'bg-blue-600 text-white' : 'm-tile m-text-sec'
                    }`}
                  >
                    {s.label}
                  </button>
                );
              })}
            </div>
          </div>

          <button
            type="submit"
            disabled={limitsBusy}
            className="w-full py-3.5 rounded-2xl text-sm font-bold text-white bg-blue-600 disabled:opacity-50"
          >
            {limitsBusy ? ms.strategy.savingLimits : ms.wallet.saveLimits}
          </button>
        </form>
      </section>
    </div>
  );
};
