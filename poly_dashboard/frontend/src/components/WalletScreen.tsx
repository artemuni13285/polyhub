import React, { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Circle,
  Copy,
  ExternalLink,
  Globe,
  KeyRound,
  Lock,
  RefreshCw,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Unlink,
  Wallet,
  X,
} from 'lucide-react';
import {
  checkWalletProxyApi,
  connectWalletApi,
  deleteWalletCredentialsApi,
  disconnectWalletApi,
  fetchWalletStatus,
  saveWalletCredentialsApi,
  updateWalletLimitsApi,
} from '../api';
import { useI18n } from '../i18n';
import type { BotData, GeoblockInfo, WalletStatusData } from '../types';
import { fmtUsd, shortAddress } from '../utils/format';
import { GlassTooltip } from './GlassTooltip';

interface WalletScreenProps {
  bots: BotData[];
  vpsGeoblock?: GeoblockInfo;
  walletData: WalletStatusData | null;
  onWalletUpdated: (data: WalletStatusData) => void;
  onOpenBotSettings?: (botId: string) => void;
}

declare global {
  interface Window {
    ethereum?: {
      request: (args: { method: string; params?: unknown[] }) => Promise<any>;
    };
  }
}

const MAX_UINT256_HEX = 'f'.repeat(64);

function encodeApproveCalldata(spender: string): string {
  // approve(address,uint256) selector: 0x095ea7b3
  const paddedSpender = spender.toLowerCase().replace(/^0x/, '').padStart(64, '0');
  return `0x095ea7b3${paddedSpender}${MAX_UINT256_HEX}`;
}

export const WalletScreen: React.FC<WalletScreenProps> = ({
  bots,
  vpsGeoblock,
  walletData,
  onWalletUpdated,
  onOpenBotSettings,
}) => {
  const { t, botName } = useI18n();
  const w = t.wallet;

  const [status, setStatus] = useState<WalletStatusData | null>(walletData);
  const [loading, setLoading] = useState<boolean>(!walletData);
  const [refreshing, setRefreshing] = useState<boolean>(false);

  // Connect state
  const [connectTab, setConnectTab] = useState<'web3' | 'address'>('address');
  const [addressInput, setAddressInput] = useState<string>(walletData?.wallet_address || '');
  const [connectBusy, setConnectBusy] = useState<boolean>(false);
  const [connectError, setConnectError] = useState<string | null>(null);
  const [web3ChainHex, setWeb3ChainHex] = useState<string | null>(null);
  const [copiedAddr, setCopiedAddr] = useState<boolean>(false);
  const [copiedDepAddr, setCopiedDepAddr] = useState<boolean>(false);
  const [approveBusy, setApproveBusy] = useState<boolean>(false);

  // Proxy state
  const [proxyInput, setProxyInput] = useState<string>('');
  const [proxyBusy, setProxyBusy] = useState<boolean>(false);
  const [proxyError, setProxyError] = useState<string | null>(null);

  // Limits state (percentage-based auto-compounding guardrails)
  const [maxTrade, setMaxTrade] = useState<string>('3');
  const [dailyStop, setDailyStop] = useState<string>('15');
  const [maxUtil, setMaxUtil] = useState<string>('60');
  const [allowedStrats, setAllowedStrats] = useState<string[]>([
    'poly_copy',
    'poly_crypto',
    'poly_sport',
  ]);
  const [limitsBusy, setLimitsBusy] = useState<boolean>(false);
  const [limitsNotice, setLimitsNotice] = useState<string | null>(null);
  const [limitsError, setLimitsError] = useState<string | null>(null);

  // Trading mode modal state
  const [pendingLiveMode, setPendingLiveMode] = useState<'micro_live' | 'live' | null>(null);
  const [confirmChecked, setConfirmChecked] = useState<boolean>(false);
  const [modeBusy, setModeBusy] = useState<boolean>(false);
  const [modeError, setModeError] = useState<string | null>(null);

  // Encrypted CLOB API credentials state
  const [apiKey, setApiKey] = useState<string>('');
  const [apiSecret, setApiSecret] = useState<string>('');
  const [apiPassphrase, setApiPassphrase] = useState<string>('');
  const [credBusy, setCredBusy] = useState<boolean>(false);
  const [credNotice, setCredNotice] = useState<string | null>(null);
  const [credError, setCredError] = useState<string | null>(null);

  const hasWeb3 = typeof window !== 'undefined' && Boolean(window.ethereum);

  const mapError = useCallback(
    (code: string): string => {
      const errs = w.errors as Record<string, string>;
      return errs[code] || code || w.errors.generic;
    },
    [w.errors]
  );

  const syncFromStatus = useCallback(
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

  const loadStatus = useCallback(
    async (force = false) => {
      if (force) setRefreshing(true);
      try {
        const res = await fetchWalletStatus(force);
        syncFromStatus(res.wallet);
      } catch {
        // handled cleanly
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [syncFromStatus]
  );

  useEffect(() => {
    loadStatus(false);
    if (hasWeb3 && window.ethereum) {
      window.ethereum
        .request({ method: 'eth_chainId' })
        .then((cid) => setWeb3ChainHex(String(cid).toLowerCase()))
        .catch(() => {});
    }
  }, [loadStatus, hasWeb3]);

  const handleConnectAddress = async (e: React.FormEvent) => {
    e.preventDefault();
    setConnectError(null);
    setConnectBusy(true);
    try {
      const res = await connectWalletApi({
        wallet_address: addressInput.trim(),
        connection_mode: 'watch_only',
      });
      syncFromStatus(res.wallet);
    } catch (err) {
      setConnectError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setConnectBusy(false);
    }
  };

  const handleConnectWeb3 = async () => {
    setConnectError(null);
    if (!window.ethereum) {
      setConnectError(w.noWeb3Detected);
      return;
    }
    setConnectBusy(true);
    try {
      const accounts: string[] = await window.ethereum.request({ method: 'eth_requestAccounts' });
      const cid = await window.ethereum.request({ method: 'eth_chainId' });
      setWeb3ChainHex(String(cid).toLowerCase());
      if (!accounts || !accounts[0]) {
        throw new Error('invalid_wallet_address');
      }
      const res = await connectWalletApi({
        wallet_address: accounts[0],
        connection_mode: 'metamask',
      });
      syncFromStatus(res.wallet);
    } catch (err) {
      setConnectError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setConnectBusy(false);
    }
  };

  const handleSwitchToPolygon = async () => {
    if (!window.ethereum) return;
    setConnectError(null);
    try {
      await window.ethereum.request({
        method: 'wallet_switchEthereumChain',
        params: [{ chainId: '0x89' }],
      });
      setWeb3ChainHex('0x89');
    } catch (switchErr: any) {
      if (switchErr?.code === 4902) {
        try {
          await window.ethereum.request({
            method: 'wallet_addEthereumChain',
            params: [
              {
                chainId: '0x89',
                chainName: 'Polygon Mainnet',
                nativeCurrency: { name: 'POL', symbol: 'POL', decimals: 18 },
                rpcUrls: ['https://polygon-bor-rpc.publicnode.com'],
                blockExplorerUrls: ['https://polygonscan.com'],
              },
            ],
          });
          setWeb3ChainHex('0x89');
        } catch (addErr) {
          setConnectError(addErr instanceof Error ? addErr.message : w.errors.generic);
        }
      } else {
        setConnectError(switchErr instanceof Error ? switchErr.message : w.errors.generic);
      }
    }
  };

  const handleApproveInMetaMask = async () => {
    if (!window.ethereum || !status?.wallet_address) return;
    setApproveBusy(true);
    setConnectError(null);
    try {
      if (web3ChainHex !== '0x89') {
        await handleSwitchToPolygon();
      }
      const spenders: string[] = [];
      if (status.onchain?.allowances_v2 && status.onchain.allowances_v2.length > 0) {
        for (const item of status.onchain.allowances_v2) {
          if (!item.pusd_ok) spenders.push(item.address);
        }
      } else {
        if (!status.onchain?.allowance_ctf_ok) spenders.push(status.contracts.ctf_exchange);
        if (!status.onchain?.allowance_negrisk_ok) spenders.push(status.contracts.neg_risk_exchange);
      }
      const tokenContract = status.contracts.pusd || status.contracts.usdc_e;
      for (const spender of spenders) {
        await window.ethereum.request({
          method: 'eth_sendTransaction',
          params: [
            {
              from: status.wallet_address,
              to: tokenContract,
              data: encodeApproveCalldata(spender),
            },
          ],
        });
      }
      await loadStatus(true);
    } catch (err) {
      setConnectError(err instanceof Error ? err.message : w.errors.generic);
    } finally {
      setApproveBusy(false);
    }
  };

  const handleDisconnect = async () => {
    setConnectBusy(true);
    setConnectError(null);
    try {
      const res = await disconnectWalletApi();
      syncFromStatus(res.wallet);
      setAddressInput('');
    } finally {
      setConnectBusy(false);
    }
  };

  const handleCheckProxy = async (mode: 'input' | 'current' | 'clear') => {
    setProxyBusy(true);
    setProxyError(null);
    try {
      const payload =
        mode === 'clear'
          ? { clear_proxy: true }
          : mode === 'current'
            ? { proxy_url: '', save_proxy: false }
            : { proxy_url: proxyInput.trim(), save_proxy: true };
      const res = await checkWalletProxyApi(payload);
      syncFromStatus(res.wallet);
      if (mode === 'input' && res.check.ok) setProxyInput('');
      if (!res.check.ok && res.check.error) {
        setProxyError(res.check.error);
      }
    } catch (err) {
      setProxyError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setProxyBusy(false);
    }
  };

  const handleSaveLimits = async (e: React.FormEvent) => {
    e.preventDefault();
    setLimitsBusy(true);
    setLimitsNotice(null);
    setLimitsError(null);
    try {
      const res = await updateWalletLimitsApi({
        max_trade_pct: Number(maxTrade),
        daily_stop_loss_pct: Number(dailyStop),
        max_utilization_pct: Number(maxUtil),
        allowed_strategies: allowedStrats,
      });
      syncFromStatus(res.wallet);
      setLimitsNotice(w.limitsSaved);
    } catch (err) {
      setLimitsError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setLimitsBusy(false);
    }
  };

  const handleSelectMode = async (target: 'paper' | 'micro_live' | 'live') => {
    setModeError(null);
    if (!status) return;
    if (target === status.trading_mode) return;
    if (target === 'paper') {
      setModeBusy(true);
      try {
        const res = await updateWalletLimitsApi({ trading_mode: 'paper' });
        syncFromStatus(res.wallet);
      } catch (err) {
        setModeError(mapError(err instanceof Error ? err.message : 'generic'));
      } finally {
        setModeBusy(false);
      }
      return;
    }
    if (!status.readiness.can_enable_live) {
      setModeError(w.modeLockedHint);
      return;
    }
    setConfirmChecked(false);
    setPendingLiveMode(target);
  };

  const handleConfirmLiveMode = async () => {
    if (!pendingLiveMode || !confirmChecked) return;
    setModeBusy(true);
    setModeError(null);
    try {
      const res = await updateWalletLimitsApi({
        trading_mode: pendingLiveMode,
        confirm_live: true,
      });
      syncFromStatus(res.wallet);
      setPendingLiveMode(null);
    } catch (err) {
      setModeError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setModeBusy(false);
    }
  };

  const handleSaveCredentials = async (e: React.FormEvent) => {
    e.preventDefault();
    setCredBusy(true);
    setCredNotice(null);
    setCredError(null);
    try {
      const res = await saveWalletCredentialsApi({
        api_key: apiKey,
        api_secret: apiSecret,
        api_passphrase: apiPassphrase,
      });
      syncFromStatus(res.wallet);
      setApiKey('');
      setApiSecret('');
      setApiPassphrase('');
      setCredNotice(w.clobSavedSuccess);
    } catch (err) {
      setCredError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setCredBusy(false);
    }
  };

  const handleDeleteCredentials = async () => {
    setCredBusy(true);
    setCredNotice(null);
    setCredError(null);
    try {
      const res = await deleteWalletCredentialsApi();
      syncFromStatus(res.wallet);
    } finally {
      setCredBusy(false);
    }
  };

  const toggleStrategy = (botId: string) => {
    setAllowedStrats((prev) =>
      prev.includes(botId) ? prev.filter((id) => id !== botId) : [...prev, botId]
    );
  };

  if (loading && !status) {
    return (
      <div className="glass-card p-12 flex items-center justify-center gap-3 text-sm text-slate-600 dark:text-slate-300">
        <RefreshCw size={18} className="animate-spin text-blue-500" />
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
  const v2Tooltip =
    onchain?.allowances_v2 && onchain.allowances_v2.length > 0
      ? onchain.allowances_v2
          .map(
            (item) =>
              `${item.label}: pUSD ${item.pusd_ok ? 'OK' : '—'}, CTF ${item.ctf_approved ? 'OK' : '—'}`
          )
          .join(' | ')
      : `${w.ctfLabel} / ${w.negRiskLabel}`;

  const checklistItems = [
    { key: 'wallet_connected', done: Boolean(readiness?.steps.wallet_connected), title: w.step1Title, desc: w.step1Desc },
    { key: 'balances_ready', done: Boolean(readiness?.steps.balances_ready), title: w.step2Title, desc: w.step2Desc },
    { key: 'allowances_ready', done: Boolean(readiness?.steps.allowances_ready), title: w.step3Title, desc: w.step3Desc },
    { key: 'proxy_ready', done: Boolean(readiness?.steps.proxy_ready), title: w.step4Title, desc: w.step4Desc },
    { key: 'limits_ready', done: Boolean(readiness?.steps.limits_ready), title: w.step5Title, desc: w.step5Desc },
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
    <div className="space-y-6">
      {/* Safety / Live Status Banner */}
      <div
        data-testid="wallet-status-banner"
        className={`glass-card px-5 py-4 flex flex-col md:flex-row md:items-center md:justify-between gap-3 ${
          anyMicroLive ? 'border-emerald-500/35 bg-emerald-500/[0.05]' : 'border-emerald-500/20'
        }`}
      >
        <div className="flex items-start gap-3 min-w-0">
          <div className="h-9 w-9 rounded-xl bg-emerald-500/15 border border-emerald-500/25 text-emerald-600 dark:text-emerald-400 flex items-center justify-center shrink-0">
            <ShieldCheck size={18} />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-bold text-slate-900 dark:text-white">{w.title}</h2>
              {anyMicroLive && (
                <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-emerald-500/20 text-emerald-700 dark:text-emerald-200 border border-emerald-400/40">
                  <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
                  LIVE · MICRO-LIVE
                </span>
              )}
            </div>
            <p className="text-xs text-slate-600 dark:text-slate-300 mt-0.5 leading-relaxed">
              {anyMicroLive ? w.liveActiveNotice : w.paperSafetyNotice}
            </p>
          </div>
        </div>

        {anyMicroLive && liveBotModeEntries.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 text-[11px] font-semibold shrink-0">
            {liveBotModeEntries.map((item) => {
              const isReal = item.execution_mode === 'MICRO_LIVE' || item.execution_mode === 'LIVE';
              return (
                <span
                  key={`wallet-banner-${item.bot_id}`}
                  className={`px-2.5 py-1 rounded-full border ${
                    isReal
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/35'
                      : 'bg-amber-500/15 text-amber-800 dark:text-amber-200 border-amber-400/35'
                  }`}
                >
                  {resolveLiveBotLabel(item.bot_id)}:{' '}
                  {item.execution_mode === 'LIVE_DRY_RUN' ? 'DRY-RUN' : item.execution_mode}
                </span>
              );
            })}
          </div>
        )}
      </div>

      {/* Main 2-Column Layout */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-6 items-start">
        {/* LEFT COLUMN: Wallet Connection, Proxy/Geoblock, Risk Limits */}
        <div className="xl:col-span-7 space-y-6">
          {/* BLOCK A: Polygon Wallet Connection & Live Balances */}
          <section className="glass-card p-6 space-y-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="flex items-center gap-3 min-w-0">
                <div className="h-10 w-10 rounded-xl bg-blue-500/15 border border-blue-500/25 text-blue-600 dark:text-sky-400 flex items-center justify-center shrink-0">
                  <Wallet size={19} />
                </div>
                <div className="min-w-0">
                  <h3 className="text-base font-bold text-slate-900 dark:text-white">
                    {w.connectCardTitle}
                  </h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                    {w.connectCardSubtitle}
                  </p>
                </div>
              </div>

              {status?.wallet_address && (
                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={() => loadStatus(true)}
                    disabled={refreshing}
                    className="glass-control inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 focus:outline-none disabled:opacity-50"
                  >
                    <RefreshCw size={13} className={refreshing ? 'animate-spin text-blue-500' : ''} />
                    <span>{w.refreshBalance}</span>
                  </button>
                  <button
                    type="button"
                    onClick={handleDisconnect}
                    disabled={connectBusy}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium bg-rose-500/15 hover:bg-rose-500/25 border border-rose-400/25 text-rose-700 dark:text-rose-300 transition-colors focus:outline-none"
                  >
                    <Unlink size={13} />
                    <span>{w.disconnectBtn}</span>
                  </button>
                </div>
              )}
            </div>

            {connectError && (
              <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/30 text-xs text-rose-700 dark:text-rose-200">
                {connectError}
              </div>
            )}

            {/* Connected Wallet Summary + Live On-Chain Balances */}
            {status?.wallet_address ? (
              <div className="space-y-4">
                <div className="p-3.5 rounded-2xl bg-slate-100/75 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10 space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-2.5 min-w-0">
                      <span className="h-2.5 w-2.5 rounded-full bg-emerald-400 shrink-0" />
                      <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">EOA</span>
                      <span className="font-mono text-sm font-semibold text-slate-900 dark:text-white">
                        {shortAddress(status.wallet_address)}
                      </span>
                      <button
                        type="button"
                        onClick={() => {
                          navigator.clipboard?.writeText(status.wallet_address || '');
                          setCopiedAddr(true);
                          setTimeout(() => setCopiedAddr(false), 1600);
                        }}
                        className="p-1 rounded-lg text-slate-400 hover:text-blue-500 transition-colors focus:outline-none"
                        title={status.wallet_address}
                      >
                        {copiedAddr ? <Check size={14} className="text-emerald-500" /> : <Copy size={14} />}
                      </button>
                      <a
                        href={`https://polygonscan.com/address/${status.wallet_address}`}
                        target="_blank"
                        rel="noreferrer"
                        className="p-1 rounded-lg text-slate-400 hover:text-blue-500 transition-colors"
                        title="PolygonScan"
                      >
                        <ExternalLink size={13} />
                      </a>
                    </div>

                    <div className="flex items-center gap-2">
                      <span className="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25">
                        {w.connectedBadge}
                      </span>
                      <span className="px-2.5 py-0.5 rounded-full text-[11px] font-medium bg-blue-500/15 text-blue-700 dark:text-sky-300 border border-blue-500/25">
                        {status.connection_mode === 'metamask'
                          ? w.metamaskBadge
                          : status.connection_mode === 'bot_subwallet'
                            ? w.subwalletBadge
                            : w.watchOnlyBadge}
                      </span>
                    </div>
                  </div>

                  {depositWalletAddr && (
                    <div
                      data-testid="wallet-deposit-address"
                      className="pt-2 border-t border-slate-200/70 dark:border-white/10 flex flex-wrap items-center justify-between gap-2 text-xs"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="px-2 py-0.5 rounded-md text-[10.5px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25">
                          Deposit Wallet (CLOB V2)
                        </span>
                        <span className="font-mono text-xs font-semibold text-slate-800 dark:text-slate-100">
                          {shortAddress(depositWalletAddr)}
                        </span>
                        <button
                          type="button"
                          onClick={() => {
                            navigator.clipboard?.writeText(depositWalletAddr);
                            setCopiedDepAddr(true);
                            setTimeout(() => setCopiedDepAddr(false), 1600);
                          }}
                          className="p-1 rounded-lg text-slate-400 hover:text-blue-500 transition-colors focus:outline-none"
                          title={depositWalletAddr}
                        >
                          {copiedDepAddr ? <Check size={13} className="text-emerald-500" /> : <Copy size={13} />}
                        </button>
                        <a
                          href={`https://polygonscan.com/address/${depositWalletAddr}`}
                          target="_blank"
                          rel="noreferrer"
                          className="p-1 rounded-lg text-slate-400 hover:text-blue-500 transition-colors"
                          title="Deposit Wallet on PolygonScan"
                        >
                          <ExternalLink size={12} />
                        </a>
                      </div>
                      {onchain?.deposit_wallet_owner_match && (
                        <span className="text-[11px] font-medium text-emerald-600 dark:text-emerald-400">
                          EOA Sole Owner · POLY_1271
                        </span>
                      )}
                    </div>
                  )}
                </div>

                {/* Native USDC Warning if present */}
                {onchain?.native_usdc_warning && (
                  <div className="p-3.5 rounded-xl bg-amber-500/15 border border-amber-400/35 flex items-start gap-2.5 text-xs text-amber-800 dark:text-amber-200">
                    <AlertTriangle size={16} className="shrink-0 mt-0.5 text-amber-500" />
                    <div>
                      <div className="font-bold">
                        {w.nativeUsdcWarningTitle} ({fmtUsd(onchain.usdc_native_balance)})
                      </div>
                      <p className="mt-0.5 opacity-90 leading-relaxed">{w.nativeUsdcWarningText}</p>
                    </div>
                  </div>
                )}

                {/* RPC Error if unreachable */}
                {onchain && !onchain.ok && (
                  <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/30 text-xs text-rose-700 dark:text-rose-200">
                    {w.rpcErrorPrefix}: {onchain.error}
                  </div>
                )}

                {/* 3 Live On-Chain Metric Tiles */}
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5 tabular-nums">
                  {/* pUSD (CLOB V2) */}
                  <div className="p-4 rounded-2xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10">
                    <div className="flex items-center justify-between gap-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span className="flex items-center gap-1 font-medium">
                        {w.usdcELabel}
                        <GlassTooltip
                          text={`${w.usdcESub} (${status.contracts.pusd || status.contracts.usdc_e})`}
                        />
                      </span>
                      <span
                        className={`h-2 w-2 rounded-full ${
                          collateralOk ? 'bg-emerald-400' : 'bg-amber-400'
                        }`}
                      />
                    </div>
                    <div
                      data-testid="wallet-pusd-balance"
                      className="text-xl font-bold text-slate-900 dark:text-white mt-2"
                    >
                      {fmtUsd(pusdBalance)}
                    </div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                      {depositWalletAddr ? 'Deposit Wallet · CLOB V2' : w.usdcESub}
                    </div>
                    {hasEoaPusdRemainder && (
                      <div className="text-[10.5px] text-slate-500 dark:text-slate-400 mt-0.5">
                        EOA pUSD: <span className="font-semibold">{fmtUsd(eoaPusdBalance)}</span>
                      </div>
                    )}
                    {hasUnwrappedUsdcE && (
                      <div className="text-[10.5px] text-slate-500 dark:text-slate-400 mt-0.5">
                        USDC.e: <span className="font-semibold">{fmtUsd(usdcEBalance)}</span>
                      </div>
                    )}
                  </div>

                  {/* POL Gas */}
                  <div className="p-4 rounded-2xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10">
                    <div className="flex items-center justify-between gap-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span className="font-medium">{w.polGasLabel}</span>
                      <span
                        className={`h-2 w-2 rounded-full ${
                          onchain?.gas_ok ? 'bg-emerald-400' : 'bg-amber-400'
                        }`}
                      />
                    </div>
                    <div
                      data-testid="wallet-pol-balance"
                      className="text-xl font-bold text-slate-900 dark:text-white mt-2"
                    >
                      {(onchain?.pol_balance ?? 0).toFixed(4)} <span className="text-xs font-semibold opacity-70">POL</span>
                    </div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 truncate">
                      {w.polGasSub}
                    </div>
                  </div>

                  {/* Allowances V2/V3 (8/8) */}
                  <div className="p-4 rounded-2xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10">
                    <div className="flex items-center justify-between gap-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span className="flex items-center gap-1 font-medium">
                        {w.allowancesLabel}
                        <GlassTooltip text={v2Tooltip} />
                      </span>
                      <span
                        className={`h-2 w-2 rounded-full ${
                          onchain?.allowances_ok ? 'bg-emerald-400' : 'bg-amber-400'
                        }`}
                      />
                    </div>
                    <div
                      data-testid="wallet-allowances-status"
                      className={`text-sm font-bold mt-2 ${
                        onchain?.allowances_ok
                          ? 'text-emerald-600 dark:text-emerald-400'
                          : 'text-amber-600 dark:text-amber-300'
                      }`}
                    >
                      {onchain?.allowances_ok
                        ? `${w.allowanceOk} (${approvedCount}/${totalRequired})`
                        : `${w.allowanceNeeded} (${approvedCount}/${totalRequired})`}
                    </div>
                    <div className="mt-1.5 flex items-center gap-1.5 text-[10.5px] flex-wrap">
                      <span
                        className={
                          onchain?.allowance_ctf_ok
                            ? 'text-emerald-600 dark:text-emerald-400 font-semibold'
                            : 'text-slate-400'
                        }
                      >
                        V2/V3: {onchain?.allowance_ctf_ok ? 'OK' : '—'}
                      </span>
                      <span className="text-slate-400">·</span>
                      <span
                        className={
                          onchain?.allowance_negrisk_ok
                            ? 'text-emerald-600 dark:text-emerald-400 font-semibold'
                            : 'text-slate-400'
                        }
                      >
                        NegRisk: {onchain?.allowance_negrisk_ok ? 'OK' : '—'}
                      </span>
                    </div>
                  </div>
                </div>

                {/* MetaMask Network Switch / Approve shortcut when connected via Web3 */}
                {status.connection_mode === 'metamask' && hasWeb3 && (
                  <div className="flex flex-wrap items-center gap-2.5">
                    {web3ChainHex && web3ChainHex !== '0x89' && (
                      <button
                        type="button"
                        onClick={handleSwitchToPolygon}
                        className="px-3.5 py-2 rounded-xl text-xs font-semibold bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/35 text-amber-700 dark:text-amber-200 transition-colors focus:outline-none"
                      >
                        {w.switchPolygonBtn}
                      </button>
                    )}
                    {!onchain?.allowances_ok && (
                      <button
                        type="button"
                        disabled={approveBusy}
                        onClick={handleApproveInMetaMask}
                        className="px-3.5 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors disabled:opacity-50 focus:outline-none"
                      >
                        {w.approveMetaMaskBtn}
                      </button>
                    )}
                  </div>
                )}
              </div>
            ) : null}

            {/* Connection Switcher (always accessible so user can connect or swap address) */}
            <div className="pt-2 border-t border-slate-200/60 dark:border-white/10 space-y-4">
              <div className="inline-flex items-center p-0.5 rounded-xl bg-slate-200/70 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs">
                <button
                  type="button"
                  onClick={() => {
                    setConnectTab('web3');
                    setConnectError(null);
                  }}
                  className={`px-3.5 py-1.5 rounded-[10px] font-medium transition-all focus:outline-none ${
                    connectTab === 'web3'
                      ? 'bg-white dark:bg-white/[0.12] text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  {w.tabWeb3}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setConnectTab('address');
                    setConnectError(null);
                  }}
                  className={`px-3.5 py-1.5 rounded-[10px] font-medium transition-all focus:outline-none ${
                    connectTab === 'address'
                      ? 'bg-white dark:bg-white/[0.12] text-slate-900 dark:text-white shadow-sm'
                      : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                  }`}
                >
                  {w.tabAddress}
                </button>
              </div>

              {connectTab === 'web3' ? (
                <div className="space-y-3">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <button
                      type="button"
                      disabled={connectBusy}
                      onClick={handleConnectWeb3}
                      className="px-4 py-2.5 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 shadow-md transition-all disabled:opacity-60 focus:outline-none"
                    >
                      {connectBusy ? w.connecting : w.connectWeb3Btn}
                    </button>
                    {hasWeb3 && web3ChainHex && web3ChainHex !== '0x89' && (
                      <button
                        type="button"
                        onClick={handleSwitchToPolygon}
                        className="glass-control px-3.5 py-2.5 rounded-xl text-xs font-semibold text-slate-800 dark:text-slate-100 focus:outline-none"
                      >
                        {w.switchPolygonBtn}
                      </button>
                    )}
                  </div>
                  {!hasWeb3 && (
                    <p className="text-xs text-slate-500 dark:text-slate-400 leading-relaxed">
                      {w.noWeb3Detected}
                    </p>
                  )}
                </div>
              ) : (
                <form onSubmit={handleConnectAddress} className="space-y-3">
                  <label className="block text-xs font-medium text-slate-700 dark:text-slate-200">
                    {w.addressLabel}
                  </label>
                  <div className="flex flex-col sm:flex-row gap-2.5">
                    <input
                      type="text"
                      required
                      value={addressInput}
                      onChange={(e) => setAddressInput(e.target.value)}
                      placeholder={w.addressPlaceholder}
                      className="glass-input flex-1 px-3.5 py-2.5 rounded-xl text-xs font-mono text-slate-900 dark:text-white placeholder:text-slate-400"
                    />
                    <button
                      type="submit"
                      disabled={connectBusy}
                      className="px-4 py-2.5 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors disabled:opacity-60 shrink-0 focus:outline-none"
                    >
                      {connectBusy ? w.connecting : w.connectAddressBtn}
                    </button>
                  </div>
                </form>
              )}
            </div>
          </section>

          {/* BLOCK B2: Proxy & Polymarket Geoblock Checker */}
          <section className="glass-card p-6 space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div className="flex items-center gap-3">
                <div className="h-9 w-9 rounded-xl bg-sky-500/15 border border-sky-500/25 text-sky-600 dark:text-sky-400 flex items-center justify-center shrink-0">
                  <Globe size={17} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-slate-900 dark:text-white">
                    {w.proxyCardTitle}
                  </h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                    {w.proxyCardSubtitle}
                  </p>
                </div>
              </div>

              {proxyInfo?.geoblock_status && (
                <span
                  className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-semibold border shrink-0 ${
                    proxyInfo.geoblock_status === 'ALLOWED'
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25'
                      : proxyInfo.geoblock_status === 'BLOCKED'
                        ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/25'
                        : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/25'
                  }`}
                >
                  {proxyInfo.geoblock_status === 'ALLOWED' ? (
                    <ShieldCheck size={12} />
                  ) : (
                    <ShieldAlert size={12} />
                  )}
                  <span>
                    {proxyInfo.geoblock_status === 'ALLOWED'
                      ? w.proxyAllowed
                      : proxyInfo.geoblock_status === 'BLOCKED'
                        ? w.proxyBlocked
                        : w.proxyError}
                  </span>
                </span>
              )}
            </div>

            {proxyError && (
              <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/30 text-xs text-rose-700 dark:text-rose-200">
                {proxyError}
              </div>
            )}

            <div className="space-y-2.5">
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-200">
                {w.proxyInputLabel}
              </label>
              <div className="flex flex-col sm:flex-row gap-2.5">
                <input
                  type="text"
                  value={proxyInput}
                  onChange={(e) => setProxyInput(e.target.value)}
                  placeholder={w.proxyInputPlaceholder}
                  className="glass-input flex-1 px-3.5 py-2.5 rounded-xl text-xs font-mono text-slate-900 dark:text-white placeholder:text-slate-400"
                />
                <button
                  type="button"
                  disabled={proxyBusy || !proxyInput.trim()}
                  onClick={() => handleCheckProxy('input')}
                  className="px-4 py-2.5 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors disabled:opacity-50 shrink-0 focus:outline-none"
                >
                  {proxyBusy ? w.proxyChecking : w.proxyCheckBtn}
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={proxyBusy}
                  onClick={() => handleCheckProxy('current')}
                  className="glass-control px-3 py-1.5 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 disabled:opacity-50 focus:outline-none"
                >
                  {w.proxyCheckCurrentBtn}
                </button>
                {proxyInfo?.configured && (
                  <button
                    type="button"
                    disabled={proxyBusy}
                    onClick={() => handleCheckProxy('clear')}
                    className="px-3 py-1.5 rounded-xl text-xs font-medium text-rose-600 dark:text-rose-300 hover:bg-rose-500/15 transition-colors focus:outline-none"
                  >
                    {w.proxyClearBtn}
                  </button>
                )}
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs tabular-nums">
              <div className="p-3 rounded-xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10">
                <div className="text-[11px] text-slate-500 dark:text-slate-400">
                  {w.proxySavedLabel}
                </div>
                <div className="font-mono font-semibold text-slate-900 dark:text-white mt-0.5 truncate">
                  {proxyInfo?.proxy_masked || 'Direct (no proxy)'}
                </div>
                {proxyInfo?.ip && (
                  <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                    IP: {proxyInfo.ip} · {proxyInfo.country || '?'}
                    {proxyInfo.region ? ` / ${proxyInfo.region}` : ''}
                  </div>
                )}
              </div>

              {vpsGeoblock?.ip && (
                <div className="p-3 rounded-xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/10">
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">
                    {w.vpsGeoRefLabel}
                  </div>
                  <div className="font-mono font-semibold text-slate-900 dark:text-white mt-0.5">
                    {vpsGeoblock.ip}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                    {vpsGeoblock.country || '?'} ·{' '}
                    <span
                      className={
                        vpsGeoblock.blocked === false
                          ? 'text-emerald-600 dark:text-emerald-400 font-semibold'
                          : 'text-amber-600 dark:text-amber-300 font-semibold'
                      }
                    >
                      {vpsGeoblock.blocked === false ? 'ALLOWED' : 'BLOCKED'}
                    </span>
                  </div>
                </div>
              )}
            </div>
          </section>

          {/* BLOCK C1: Risk Guardrails & Allowed Strategies */}
          <form onSubmit={handleSaveLimits} className="glass-card p-6 space-y-5">
            <div className="flex items-center gap-3">
              <div className="h-9 w-9 rounded-xl bg-violet-500/15 border border-violet-500/25 text-violet-600 dark:text-violet-400 flex items-center justify-center shrink-0">
                <Shield size={17} />
              </div>
              <div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {w.limitsTitle}
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                  {w.limitsSubtitle}
                </p>
              </div>
            </div>

            {limitsNotice && (
              <div className="p-3 rounded-xl bg-emerald-500/15 border border-emerald-400/30 text-xs text-emerald-700 dark:text-emerald-300 flex items-center gap-2">
                <CheckCircle2 size={15} />
                <span>{limitsNotice}</span>
              </div>
            )}

            {limitsError && (
              <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/30 text-xs text-rose-700 dark:text-rose-200">
                {limitsError}
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 tabular-nums">
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {w.maxTradeLabel}
                </label>
                <input
                  type="number"
                  min={0.5}
                  max={25}
                  step="0.5"
                  required
                  value={maxTrade}
                  onChange={(e) => setMaxTrade(e.target.value)}
                  className="glass-input w-full px-3.5 py-2.5 rounded-xl text-sm font-semibold text-slate-900 dark:text-white"
                />
              </div>

              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {w.dailyStopLabel}
                </label>
                <input
                  type="number"
                  min={1}
                  max={50}
                  step="1"
                  required
                  value={dailyStop}
                  onChange={(e) => setDailyStop(e.target.value)}
                  className="glass-input w-full px-3.5 py-2.5 rounded-xl text-sm font-semibold text-slate-900 dark:text-white"
                />
              </div>

              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {w.maxUtilLabel}
                </label>
                <input
                  type="number"
                  min={5}
                  max={100}
                  step="5"
                  required
                  value={maxUtil}
                  onChange={(e) => setMaxUtil(e.target.value)}
                  className="glass-input w-full px-3.5 py-2.5 rounded-xl text-sm font-semibold text-slate-900 dark:text-white"
                />
              </div>
            </div>

            <div>
              <div className="text-xs font-medium text-slate-700 dark:text-slate-200 mb-2">
                {w.allowedStrategiesLabel}
              </div>
              <div className="flex flex-wrap gap-2.5">
                {availableStrategies.map((st) => {
                  const checked = allowedStrats.includes(st.id);
                  return (
                    <div
                      key={st.id}
                      className={`inline-flex items-center gap-2 pl-3.5 pr-2 py-1.5 rounded-xl text-xs font-medium border transition-all ${
                        checked
                          ? 'bg-blue-500/15 border-blue-500/35 text-slate-900 dark:text-white'
                          : 'bg-slate-100/60 dark:bg-white/[0.04] border-slate-200/80 dark:border-white/10 text-slate-500 dark:text-slate-400'
                      }`}
                    >
                      <label className="inline-flex items-center gap-2 cursor-pointer select-none">
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleStrategy(st.id)}
                          className="rounded border-slate-400 text-blue-600 focus:ring-blue-500"
                        />
                        <span
                          className="h-2 w-2 rounded-full"
                          style={{ backgroundColor: st.color }}
                        />
                        <span>{st.label}</span>
                      </label>
                      {onOpenBotSettings && (
                        <button
                          type="button"
                          onClick={() => onOpenBotSettings(st.id)}
                          className="ml-1 px-2 py-0.5 rounded-lg text-[10.5px] font-semibold text-blue-600 dark:text-sky-300 hover:bg-blue-500/15 transition-colors focus:outline-none"
                        >
                          {t.botSettings.walletQuickLink}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="flex justify-end">
              <button
                type="submit"
                disabled={limitsBusy}
                className="px-5 py-2.5 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors disabled:opacity-60 focus:outline-none"
              >
                {limitsBusy ? w.savingLimits : w.saveLimitsBtn}
              </button>
            </div>
          </form>
        </div>

        {/* RIGHT COLUMN: 5-Step Readiness Checklist, Trading Mode Gate, Sub-wallet Info + CLOB Vault */}
        <div className="xl:col-span-5 space-y-6">
          {/* BLOCK B1: 5-Step Readiness Checklist */}
          <section className="glass-card p-6 space-y-4">
            <div className="flex items-center justify-between gap-2">
              <div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {w.checklistTitle}
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                  {w.checklistSubtitle}
                </p>
              </div>
              <span
                data-testid="wallet-readiness-count"
                className={`tabular-nums px-2.5 py-1 rounded-full text-xs font-bold border shrink-0 ${
                  readiness?.can_enable_live
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/25'
                    : 'bg-blue-500/15 text-blue-700 dark:text-sky-300 border-blue-500/25'
                }`}
              >
                {readiness?.completed_count ?? 0} / {readiness?.total_count ?? 5}
              </span>
            </div>

            <div className="h-2 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-blue-500 to-emerald-400 transition-all duration-500"
                style={{ width: `${Math.max(4, readiness?.progress_pct ?? 0)}%` }}
              />
            </div>

            <div className="space-y-2.5">
              {checklistItems.map((item, idx) => (
                <div
                  key={item.key}
                  className={`p-3 rounded-xl border flex items-start gap-3 text-xs transition-colors ${
                    item.done
                      ? 'bg-emerald-500/[0.08] border-emerald-500/25'
                      : 'bg-slate-100/60 dark:bg-white/[0.03] border-slate-200/80 dark:border-white/[0.08]'
                  }`}
                >
                  <div className="mt-0.5 shrink-0">
                    {item.done ? (
                      <CheckCircle2 size={16} className="text-emerald-500" />
                    ) : (
                      <Circle size={16} className="text-slate-400 dark:text-slate-500" />
                    )}
                  </div>
                  <div className="min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-white">
                      {idx + 1}. {item.title}
                    </div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 leading-snug">
                      {item.desc}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </section>

          {/* BLOCK C2: Trading Mode Switcher */}
          <section className="glass-card p-6 space-y-4">
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {w.modeCardTitle}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                {w.modeCardSubtitle}
              </p>
            </div>

            {anyMicroLive && liveBotModeEntries.length > 0 && (
              <div className="p-3 rounded-xl bg-emerald-500/10 border border-emerald-400/30 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <span className="font-bold text-emerald-700 dark:text-emerald-300">
                  VPS: LIVE · MICRO-LIVE
                </span>
                <div className="flex flex-wrap items-center gap-1.5 font-semibold">
                  {liveBotModeEntries.map((item) => {
                    const isReal = item.execution_mode === 'MICRO_LIVE' || item.execution_mode === 'LIVE';
                    return (
                      <span
                        key={`wallet-mode-${item.bot_id}`}
                        className={`px-2 py-0.5 rounded-full ${
                          isReal
                            ? 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-200'
                            : 'bg-amber-500/20 text-amber-800 dark:text-amber-200'
                        }`}
                      >
                        {resolveLiveBotLabel(item.bot_id)}:{' '}
                        {item.execution_mode === 'LIVE_DRY_RUN' ? 'DRY-RUN' : item.execution_mode}
                      </span>
                    );
                  })}
                </div>
              </div>
            )}

            {modeError && (
              <div className="p-3 rounded-xl bg-amber-500/15 border border-amber-400/35 text-xs text-amber-800 dark:text-amber-200">
                {modeError}
              </div>
            )}

            <div className="space-y-2.5">
              {(
                [
                  {
                    id: 'paper' as const,
                    title: w.modePaperTitle,
                    desc: w.modePaperDesc,
                    locked: false,
                  },
                  {
                    id: 'micro_live' as const,
                    title: w.modeMicroTitle,
                    desc: w.modeMicroDesc,
                    locked: !readiness?.can_enable_live,
                  },
                  {
                    id: 'live' as const,
                    title: w.modeFullTitle,
                    desc: w.modeFullDesc,
                    locked: !readiness?.can_enable_live,
                  },
                ] as const
              ).map((m) => {
                const active = status?.trading_mode === m.id;
                return (
                  <button
                    key={m.id}
                    type="button"
                    disabled={modeBusy}
                    onClick={() => handleSelectMode(m.id)}
                    className={`w-full text-left p-3.5 rounded-2xl border transition-all flex items-start justify-between gap-3 focus:outline-none ${
                      active
                        ? 'bg-emerald-500/15 border-emerald-500/35'
                        : m.locked
                          ? 'bg-slate-100/50 dark:bg-white/[0.025] border-slate-200/70 dark:border-white/[0.07] opacity-75 hover:opacity-95'
                          : 'bg-slate-100/70 dark:bg-white/[0.04] border-slate-200/80 dark:border-white/10 hover:border-blue-400/45'
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 text-xs font-bold text-slate-900 dark:text-white">
                        <span>{m.title}</span>
                        {active && (
                          <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/20 text-emerald-700 dark:text-emerald-300">
                            {w.modeActiveBadge}
                          </span>
                        )}
                      </div>
                      <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                        {m.desc}
                      </p>
                    </div>
                    {m.locked && !active && (
                      <Lock size={14} className="text-slate-400 shrink-0 mt-0.5" />
                    )}
                  </button>
                );
              })}
            </div>

            {!readiness?.can_enable_live && (
              <p className="text-[11px] text-amber-700 dark:text-amber-300/90 leading-relaxed">
                {w.modeLockedHint}
              </p>
            )}

            <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed pt-2 border-t border-slate-200/60 dark:border-white/10">
              {w.modeDeployNote}
            </p>
          </section>

          {/* BLOCK C3: Sub-Wallet Security Note + Encrypted CLOB API Credentials */}
          <section className="glass-card p-6 space-y-5">
            <div className="space-y-2.5">
              <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                {w.subwalletWhyTitle}
              </h3>
              <ul className="space-y-2 text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                {w.subwalletWhyBullets.map((b) => (
                  <li key={b} className="flex items-start gap-2">
                    <span className="h-1.5 w-1.5 rounded-full bg-blue-500 mt-1.5 shrink-0" />
                    <span>{b}</span>
                  </li>
                ))}
              </ul>
            </div>

            <form
              onSubmit={handleSaveCredentials}
              className="pt-4 border-t border-slate-200/60 dark:border-white/10 space-y-3.5"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="flex items-center gap-2">
                  <KeyRound size={15} className="text-sky-500 shrink-0" />
                  <div>
                    <h4 className="text-xs font-bold text-slate-900 dark:text-white">
                      {w.clobTitle}
                    </h4>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                      {w.clobSubtitle}
                    </p>
                  </div>
                </div>
                {status?.credentials.configured && (
                  <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25 shrink-0">
                    <Lock size={10} />
                    {w.clobSavedBadge} ({status.credentials.api_key_preview})
                  </span>
                )}
              </div>

              {credNotice && (
                <div className="p-2.5 rounded-xl bg-emerald-500/15 border border-emerald-400/30 text-xs text-emerald-700 dark:text-emerald-300">
                  {credNotice}
                </div>
              )}

              {credError && (
                <div className="p-2.5 rounded-xl bg-rose-500/15 border border-rose-400/30 text-xs text-rose-700 dark:text-rose-200">
                  {credError}
                </div>
              )}

              <div className="space-y-2.5">
                <input
                  type="password"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder={w.clobApiKey}
                  autoComplete="off"
                  className="glass-input w-full px-3.5 py-2 rounded-xl text-xs text-slate-900 dark:text-white placeholder:text-slate-400"
                />
                <input
                  type="password"
                  value={apiSecret}
                  onChange={(e) => setApiSecret(e.target.value)}
                  placeholder={w.clobApiSecret}
                  autoComplete="off"
                  className="glass-input w-full px-3.5 py-2 rounded-xl text-xs text-slate-900 dark:text-white placeholder:text-slate-400"
                />
                <input
                  type="password"
                  value={apiPassphrase}
                  onChange={(e) => setApiPassphrase(e.target.value)}
                  placeholder={w.clobApiPassphrase}
                  autoComplete="off"
                  className="glass-input w-full px-3.5 py-2 rounded-xl text-xs text-slate-900 dark:text-white placeholder:text-slate-400"
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <button
                  type="submit"
                  disabled={credBusy}
                  className="glass-control px-3.5 py-2 rounded-xl text-xs font-semibold text-slate-900 dark:text-white disabled:opacity-50 focus:outline-none"
                >
                  {w.clobSaveBtn}
                </button>
                {status?.credentials.configured && (
                  <button
                    type="button"
                    disabled={credBusy}
                    onClick={handleDeleteCredentials}
                    className="inline-flex items-center gap-1 px-3 py-2 rounded-xl text-xs font-medium text-rose-600 dark:text-rose-300 hover:bg-rose-500/15 transition-colors focus:outline-none"
                  >
                    <Trash2 size={13} />
                    <span>{w.clobClearBtn}</span>
                  </button>
                )}
              </div>

              <p className="text-[10.5px] text-slate-500 dark:text-slate-400 leading-relaxed">
                {w.clobEncryptedNote}
              </p>
            </form>
          </section>
        </div>
      </div>

      {/* Live Mode Explicit Confirmation Modal */}
      {pendingLiveMode && (
        <div className="!mt-0 fixed inset-0 z-[100] flex items-center justify-center p-4 bg-slate-950/75 backdrop-blur-md">
          <div
            role="dialog"
            aria-modal="true"
            className="glass-card w-full max-w-md p-6 shadow-2xl space-y-4"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex items-center gap-2.5">
                <div className="h-9 w-9 rounded-xl bg-amber-500/15 border border-amber-400/30 text-amber-500 flex items-center justify-center">
                  <ShieldAlert size={18} />
                </div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {w.confirmModalTitle}
                </h3>
              </div>
              <button
                type="button"
                onClick={() => setPendingLiveMode(null)}
                className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-white focus:outline-none"
              >
                <X size={16} />
              </button>
            </div>

            <p className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
              {w.confirmModalBody}{' '}
              <strong className="text-slate-900 dark:text-white">
                {pendingLiveMode === 'micro_live' ? w.modeMicroTitle : w.modeFullTitle}
              </strong>
              .
            </p>

            <label className="flex items-start gap-2.5 p-3 rounded-xl bg-slate-100/70 dark:bg-white/[0.05] border border-slate-200/80 dark:border-white/10 text-xs text-slate-700 dark:text-slate-200 cursor-pointer">
              <input
                type="checkbox"
                checked={confirmChecked}
                onChange={(e) => setConfirmChecked(e.target.checked)}
                className="mt-0.5 rounded border-slate-400 text-blue-600 focus:ring-blue-500"
              />
              <span>{w.confirmModalChecklist}</span>
            </label>

            <div className="flex items-center justify-end gap-2.5 pt-1">
              <button
                type="button"
                onClick={() => setPendingLiveMode(null)}
                className="px-4 py-2 rounded-xl text-xs font-medium bg-slate-200/70 dark:bg-white/[0.08] text-slate-700 dark:text-slate-200"
              >
                {t.modals.cancel}
              </button>
              <button
                type="button"
                disabled={!confirmChecked || modeBusy}
                onClick={handleConfirmLiveMode}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
              >
                {w.confirmModalBtn}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
