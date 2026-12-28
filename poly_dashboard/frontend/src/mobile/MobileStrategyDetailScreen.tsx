import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Loader2,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldAlert,
  Wrench,
} from 'lucide-react';
import { fetchBotSettings, toggleCopyWhale, updateBotSettings } from '../api';
import { BotIcon } from '../components/BotIcon';
import { useI18n } from '../i18n';
import type {
  ArbPairItem,
  ArbPairsStats,
  BondVerificationItem,
  BondVerificationsStats,
  BotData,
  BotSettingField,
  BotSettingsPayload,
  ContourEnv,
  CryptoAssetExposure,
  DashboardSnapshot,
  MakerDailyRewardItem,
  MakerMarketSlot,
  MakerSummaryMetrics,
  SkipSummaryItem,
  StationBiasPayload,
  TrackerSnapshotItem,
  UnifiedEvent,
  WalletStat,
  WhaleTier,
} from '../types';
import {
  buildBotActivitySeries,
  buildBotProfitWindow,
  type ChartPeriod,
} from '../utils/charts';
import {
  computeStrategyFinancialMetrics,
  resolveClosedPositions,
  type ClosedOutcomeKind,
} from '../utils/closedPositions';
import {
  fmtBytes,
  fmtCompactSignedUsd,
  fmtInt,
  fmtPrice,
  fmtSignedPct,
  fmtSignedUsd,
  fmtTimestamp,
  fmtUsd,
  outcomeBadgeClass,
  shortAddress,
} from '../utils/format';
import { humanActionLabel } from '../utils/humanLabels';
import {
  comparePositionsBySettlement,
  fmtCountdown,
  getLivePhase,
  getPositionMtmPnl,
  getSecondsToEnd,
  isSettlementDelayed,
} from '../utils/settlement';
import { isMicroLiveBot } from '../utils/liveScope';
import { MobileDynamicsChart } from './MobileDynamicsChart';
import { getMobileStrings } from './mobileI18n';

interface MobileStrategyDetailScreenProps {
  bot: BotData;
  theme: 'dark' | 'light';
  activeEnv: ContourEnv;
  collectedAt?: string;
  snapshotEvents?: UnifiedEvent[];
  countdownNowMs: number;
  onSnapshotRefresh: () => void;
  onSnapshotUpdated: (nextSnap: DashboardSnapshot) => void;
}

type StrategySubTab = 'positions' | 'metrics' | 'whales' | 'limits';

function closedKindBadge(kind: ClosedOutcomeKind, t: ReturnType<typeof useI18n>['t']): {
  label: string;
  cls: string;
} {
  if (kind === 'win') return { label: t.botDetail.closedWin, cls: 'm-pill-pos' };
  if (kind === 'sold_profit') return { label: t.botDetail.closedSoldProfit, cls: 'm-pill-pos' };
  if (kind === 'loss') return { label: t.botDetail.closedLoss, cls: 'm-pill-neg' };
  if (kind === 'sold_loss') return { label: t.botDetail.closedSoldLoss, cls: 'm-pill-neg' };
  if (kind === 'manual') return { label: t.botDetail.closedManual, cls: 'm-pill-amber' };
  return { label: t.botDetail.closedNeutral, cls: 'm-pill-neutral' };
}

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

function effectiveTier(w: WalletStat): WhaleTier {
  if (
    w.whale_tier === 'top' ||
    w.whale_tier === 'low_sample' ||
    w.whale_tier === 'unstable' ||
    w.whale_tier === 'weak'
  ) {
    return w.whale_tier;
  }
  return 'low_sample';
}

function formatUnit(
  unit: BotSettingField['unit'],
  bs: ReturnType<typeof useI18n>['t']['botSettings'],
  hourShort: string
): string {
  if (unit === 'USD') return '$';
  if (unit === '%') return '%';
  if (unit === 'days') return bs.unitDays;
  if (unit === 'hours') return hourShort;
  if (unit === 'sec') return bs.unitSec;
  return bs.unitCount;
}

/* ---------- Mobile Whales Tab (poly_copy only) ---------- */

const MobileWhalesTab: React.FC<{
  botId: string;
  wallets: WalletStat[];
  onSnapshotUpdated: (snap: DashboardSnapshot) => void;
  onSnapshotRefresh: () => void;
}> = ({ botId, wallets, onSnapshotUpdated, onSnapshotRefresh }) => {
  const { lang, t } = useI18n();
  const ms = getMobileStrings(lang);
  const wr = t.whaleRating;

  const [filter, setFilter] = useState<'all' | 'top' | 'low_sample' | 'weak'>('all');
  const [sortBy, setSortBy] = useState<'score' | 'pnl' | 'roi'>('score');
  const [togglingAddr, setTogglingAddr] = useState<string | null>(null);
  const [optimistic, setOptimistic] = useState<Record<string, boolean>>({});
  const [toast, setToast] = useState<{ ok: boolean; text: string } | null>(null);

  const filtered = useMemo(() => {
    const base = wallets.filter((w) => {
      if (filter === 'all') return true;
      return effectiveTier(w) === filter;
    });
    return [...base].sort((a, b) => {
      if (sortBy === 'pnl') return b.realized_pnl_usd - a.realized_pnl_usd;
      if (sortBy === 'roi') return (b.roi_pct ?? -9999) - (a.roi_pct ?? -9999);
      return (b.whale_score ?? 0) - (a.whale_score ?? 0) || b.realized_pnl_usd - a.realized_pnl_usd;
    });
  }, [wallets, filter, sortBy]);

  const handleToggle = async (w: WalletStat) => {
    const addr = w.address.toLowerCase();
    const cur = optimistic[addr] ?? w.is_active;
    const next = !cur;
    setTogglingAddr(addr);
    setOptimistic((prev) => ({ ...prev, [addr]: next }));
    setToast(null);
    try {
      const res = await toggleCopyWhale(botId, addr, next);
      if (res.snapshot) onSnapshotUpdated(res.snapshot);
      else onSnapshotRefresh();
      const { name } = parseWhaleIdentity(w);
      setToast({
        ok: true,
        text: `${name}: ${next ? ms.strategy.whaleEnabled : ms.strategy.whaleDisabled}`,
      });
    } catch (err) {
      setOptimistic((prev) => ({ ...prev, [addr]: cur }));
      setToast({ ok: false, text: err instanceof Error ? err.message : t.auth.errors.generic });
    } finally {
      setTogglingAddr(null);
    }
  };

  const tierLabel = (tier: WhaleTier) => {
    if (tier === 'top') return { text: wr.tierTop, cls: 'm-pill-pos' };
    if (tier === 'weak') return { text: wr.tierWeak, cls: 'm-pill-neg' };
    if (tier === 'unstable') return { text: wr.tierUnstable, cls: 'm-pill-amber' };
    return { text: wr.tierLowSample, cls: 'm-pill-neutral' };
  };

  return (
    <div data-testid="mobile-whales-tab" className="space-y-3">
      {/* Filter chips + sort */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 overflow-x-auto m-no-scrollbar py-0.5">
          {(
            [
              { key: 'all', label: `${ms.strategy.whalesFilterAll} (${wallets.length})` },
              { key: 'top', label: ms.strategy.whalesFilterTop },
              { key: 'low_sample', label: ms.strategy.whalesFilterLowSample },
              { key: 'weak', label: ms.strategy.whalesFilterWeak },
            ] as const
          ).map((chip) => (
            <button
              key={chip.key}
              type="button"
              onClick={() => setFilter(chip.key)}
              className={`px-3 py-1.5 rounded-full text-xs font-semibold whitespace-nowrap shrink-0 transition-colors ${
                filter === chip.key ? 'bg-blue-600 text-white' : 'm-card-sm m-text-sec'
              }`}
            >
              {chip.label}
            </button>
          ))}
        </div>

        <select
          aria-label="Сортировка китов"
          value={sortBy}
          onChange={(e) => setSortBy(e.target.value as 'score' | 'pnl' | 'roi')}
          className="text-xs font-semibold px-2.5 py-1.5 rounded-xl m-card-sm shrink-0"
          style={{ color: 'var(--m-text)' }}
        >
          <option value="score">Score</option>
          <option value="pnl">PnL</option>
          <option value="roi">ROI</option>
        </select>
      </div>

      {toast && (
        <div
          className={`px-3.5 py-2.5 rounded-2xl text-xs font-semibold ${
            toast.ok ? 'm-pill-pos' : 'm-pill-neg'
          }`}
        >
          {toast.text}
        </div>
      )}

      {filtered.length === 0 ? (
        <div className="m-card p-6 text-center text-xs m-text-muted">{t.botDetail.noRecords}</div>
      ) : (
        <div className="space-y-2.5">
          {filtered.map((w, idx) => {
            const addr = w.address.toLowerCase();
            const active = optimistic[addr] ?? w.is_active;
            const busy = togglingAddr === addr;
            const { name, category } = parseWhaleIdentity(w);
            const tier = effectiveTier(w);
            const tm = tierLabel(tier);
            const score = w.whale_score ?? 45;
            const closedMkts = w.closed_markets ?? w.closed_positions_count ?? w.wins + w.losses;

            return (
              <div key={w.address} className="m-card-sm p-4 space-y-3 tabular-nums">
                <div className="flex items-start justify-between gap-2.5">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="text-[11px] font-bold m-text-muted shrink-0">#{idx + 1}</span>
                      <span className="text-sm font-bold truncate">{name}</span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10.5px] font-extrabold shrink-0 ${
                          score >= 68
                            ? 'm-pill-pos'
                            : score < 38
                              ? 'm-pill-neg'
                              : 'm-pill-amber'
                        }`}
                      >
                        {score.toFixed(0)}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 flex-wrap mt-1">
                      <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${tm.cls}`}>
                        {tm.text}
                      </span>
                      {category && (
                        <span className="px-2 py-0.5 rounded-full text-[10px] font-medium m-tile m-text-sec">
                          {category}
                        </span>
                      )}
                    </div>
                  </div>

                  {/* Toggle Switch */}
                  <button
                    type="button"
                    role="switch"
                    aria-checked={active}
                    aria-label={`${name} toggle`}
                    disabled={busy}
                    onClick={() => handleToggle(w)}
                    className="m-switch"
                    style={{
                      backgroundColor: active ? '#16a34a' : 'var(--m-border-strong)',
                      opacity: busy ? 0.6 : 1,
                    }}
                  >
                    <span
                      className="m-switch-thumb flex items-center justify-center"
                      style={{ transform: active ? 'translateX(18px)' : 'translateX(0px)' }}
                    >
                      {busy && <Loader2 size={12} className="animate-spin text-slate-600" />}
                    </span>
                  </button>
                </div>

                <div
                  className="grid grid-cols-3 gap-2 pt-2.5 border-t text-xs"
                  style={{ borderColor: 'var(--m-divider)' }}
                >
                  <div>
                    <div className="text-[10.5px] m-text-muted">{t.botDetail.realizedShort}</div>
                    <div
                      className={`font-bold mt-0.5 ${
                        w.realized_pnl_usd > 0.004
                          ? 'm-text-pos'
                          : w.realized_pnl_usd < -0.004
                            ? 'm-text-neg'
                            : 'm-text-sec'
                      }`}
                    >
                      {fmtSignedUsd(w.realized_pnl_usd)}
                    </div>
                  </div>
                  <div>
                    <div className="text-[10.5px] m-text-muted">ROI</div>
                    <div
                      className={`font-bold mt-0.5 ${
                        w.roi_pct !== null && w.roi_pct !== undefined
                          ? w.roi_pct >= 0
                            ? 'm-text-pos'
                            : 'm-text-neg'
                          : 'm-text-muted'
                      }`}
                    >
                      {w.roi_pct !== null && w.roi_pct !== undefined ? fmtSignedPct(w.roi_pct) : '—'}
                    </div>
                  </div>
                  <div className="text-right">
                    <div className="text-[10.5px] m-text-muted">W / L</div>
                    <div className="font-bold mt-0.5">
                      <span className="m-text-pos">{w.wins}W</span>/
                      <span className="m-text-neg">{w.losses}L</span>{' '}
                      <span className="text-[10px] m-text-muted">({closedMkts})</span>
                    </div>
                  </div>
                </div>

                <div className="flex items-center justify-between text-[11px] m-text-muted">
                  <span>
                    {t.botDetail.colOpen}: {w.open_positions_count} ({fmtUsd(w.open_cost_usd, 0)})
                  </span>
                  <span>
                    Slip:{' '}
                    {w.avg_buy_slippage_pct !== null && w.avg_buy_slippage_pct !== undefined
                      ? `${w.avg_buy_slippage_pct.toFixed(1)}%`
                      : '—'}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

/* ---------- Mobile Risk Limits Tab ---------- */

const MobileBotLimitsTab: React.FC<{
  bot: BotData;
  onSettingsApplied: () => void;
}> = ({ bot, onSettingsApplied }) => {
  const { lang, t } = useI18n();
  const ms = getMobileStrings(lang);
  const bs = t.botSettings;

  const [payload, setPayload] = useState<BotSettingsPayload | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [restartContainer, setRestartContainer] = useState(true);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedOk, setSavedOk] = useState(false);

  const syncDraft = useCallback((data: BotSettingsPayload) => {
    const next: Record<string, string> = {};
    for (const f of data.fields) {
      next[f.key] = f.value !== null && f.value !== undefined ? String(f.value) : '';
    }
    setDraft(next);
  }, []);

  const load = useCallback(
    async (refresh = false) => {
      setLoading(true);
      setLoadError(null);
      try {
        const data = await fetchBotSettings(bot.id, refresh);
        setPayload(data);
        syncDraft(data);
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : t.auth.errors.generic);
      } finally {
        setLoading(false);
      }
    },
    [bot.id, syncDraft, t.auth.errors.generic]
  );

  useEffect(() => {
    setSavedOk(false);
    setSaveError(null);
    load(false);
  }, [load]);

  const analysis = useMemo(() => {
    const parsedValues: Record<string, number> = {};
    const changedKeys: string[] = [];
    const fieldErrors: Record<string, string> = {};
    const riskIncreased: string[] = [];

    if (!payload) return { parsedValues, changedKeys, fieldErrors, riskIncreased };

    for (const f of payload.fields) {
      const raw = (draft[f.key] ?? '').trim();
      const num = Number(raw);
      if (raw === '' || !Number.isFinite(num) || num < f.min || num > f.max) {
        fieldErrors[f.key] = `${f.min} – ${f.max}`;
        continue;
      }
      if (f.value_type === 'int' && !Number.isInteger(num)) {
        fieldErrors[f.key] = `${f.min} – ${f.max} (int)`;
        continue;
      }
      parsedValues[f.key] = f.value_type === 'int' ? Math.round(num) : Number(num.toFixed(4));
      const orig = f.value;
      if (orig === null || orig === undefined || Math.abs(parsedValues[f.key] - orig) > 1e-6) {
        changedKeys.push(f.key);
        if (orig !== null && orig !== undefined) {
          if (
            (f.risk_direction === 'higher_is_riskier' && parsedValues[f.key] > orig) ||
            (f.risk_direction === 'lower_is_riskier' && parsedValues[f.key] < orig)
          ) {
            riskIncreased.push(f.key);
          }
        }
      }
    }
    return { parsedValues, changedKeys, fieldErrors, riskIncreased };
  }, [payload, draft]);

  const hasErrors = Object.keys(analysis.fieldErrors).length > 0;
  const canApply = analysis.changedKeys.length > 0 && !hasErrors && !saving;

  const handleApply = async () => {
    if (!payload || !canApply) return;
    setSaving(true);
    setSaveError(null);
    setSavedOk(false);
    try {
      const patch: Record<string, number> = {};
      for (const k of analysis.changedKeys) {
        patch[k] = analysis.parsedValues[k];
      }
      const res = await updateBotSettings(bot.id, {
        values: patch,
        restart_container: restartContainer,
      });
      setPayload(res);
      syncDraft(res);
      setSavedOk(true);
      setConfirmOpen(false);
      onSettingsApplied();
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : t.auth.errors.generic);
    } finally {
      setSaving(false);
    }
  };

  if (loading && !payload) {
    return (
      <div className="m-card p-8 flex items-center justify-center gap-2 text-xs m-text-muted">
        <RefreshCw size={16} className="animate-spin" style={{ color: 'var(--m-accent)' }} />
        <span>{ms.header.syncing}…</span>
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="m-card p-4 space-y-2.5 text-xs">
        <div className="m-text-neg font-medium">{loadError}</div>
        <button
          type="button"
          onClick={() => load(true)}
          className="px-3.5 py-2 rounded-xl m-tile font-semibold"
        >
          {t.overview.retry}
        </button>
      </div>
    );
  }

  if (!payload) return null;

  return (
    <div data-testid="mobile-limits-tab" className="space-y-3">
      {savedOk && (
        <div className="p-3.5 rounded-2xl m-pill-pos text-xs font-semibold flex items-center gap-2">
          <CheckCircle2 size={15} className="shrink-0" />
          <span>{bs.appliedSuccess}</span>
        </div>
      )}

      {saveError && (
        <div className="p-3.5 rounded-2xl m-pill-neg text-xs font-semibold">{saveError}</div>
      )}

      <div className="space-y-2.5">
        {payload.fields.map((field) => {
          const label = bs.fields[field.key]?.label || field.key;
          const err = analysis.fieldErrors[field.key];
          const isChanged = analysis.changedKeys.includes(field.key);
          const isRiskier = analysis.riskIncreased.includes(field.key);

          return (
            <div key={field.key} className="m-card-sm p-3.5 space-y-2">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-[13px] font-semibold leading-snug">{label}</div>
                  <div className="text-[11px] m-text-muted mt-0.5 tabular-nums">
                    {field.min} – {field.max} {formatUnit(field.unit, bs, t.time.hourShort)}
                  </div>
                </div>
                {isRiskier ? (
                  <span className="px-2 py-0.5 rounded-full text-[10px] font-bold m-pill-amber shrink-0">
                    +Риск
                  </span>
                ) : isChanged ? (
                  <span className="px-2 py-0.5 rounded-full text-[10px] font-bold m-pill-accent shrink-0">
                    Изм.
                  </span>
                ) : null}
              </div>

              <div className="relative flex items-center">
                <input
                  type="number"
                  inputMode="decimal"
                  step={field.step}
                  min={field.min}
                  max={field.max}
                  value={draft[field.key] ?? ''}
                  onChange={(e) => {
                    setSavedOk(false);
                    setDraft((prev) => ({ ...prev, [field.key]: e.target.value }));
                  }}
                  className="m-input pr-14 tabular-nums font-semibold"
                />
                <span className="absolute right-3.5 text-xs font-semibold m-text-muted pointer-events-none">
                  {formatUnit(field.unit, bs, t.time.hourShort)}
                </span>
              </div>

              {err && <div className="text-[11px] m-text-neg font-medium">{err}</div>}
            </div>
          );
        })}
      </div>

      {/* Restart container toggle + Save CTA */}
      <div className="m-card-sm p-4 space-y-3.5">
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs font-semibold m-text-sec leading-snug">
            {ms.strategy.restartAfterSave}
          </span>
          <button
            type="button"
            role="switch"
            aria-checked={restartContainer}
            onClick={() => setRestartContainer((v) => !v)}
            className="m-switch"
            style={{ backgroundColor: restartContainer ? '#2563eb' : 'var(--m-border-strong)' }}
          >
            <span
              className="m-switch-thumb"
              style={{ transform: restartContainer ? 'translateX(18px)' : 'translateX(0px)' }}
            />
          </button>
        </div>

        {analysis.riskIncreased.length > 0 && (
          <div className="p-2.5 rounded-xl m-pill-amber text-[11.5px] font-medium flex items-center gap-2">
            <ShieldAlert size={14} className="shrink-0" />
            <span>{ms.strategy.riskIncreasedWarn}</span>
          </div>
        )}

        <div className="grid grid-cols-3 gap-2">
          <button
            type="button"
            disabled={analysis.changedKeys.length === 0 || saving}
            onClick={() => syncDraft(payload)}
            className="py-3 rounded-2xl text-xs font-semibold m-tile flex items-center justify-center gap-1 disabled:opacity-45"
          >
            <RotateCcw size={13} />
            <span>{ms.strategy.resetLimits}</span>
          </button>
          <button
            type="button"
            disabled={!canApply}
            onClick={() => setConfirmOpen(true)}
            className="col-span-2 py-3 rounded-2xl text-xs font-bold text-white bg-blue-600 flex items-center justify-center gap-1.5 disabled:opacity-45"
          >
            <Save size={14} />
            <span>
              {analysis.changedKeys.length > 0
                ? `${ms.strategy.saveLimits} (${analysis.changedKeys.length})`
                : ms.strategy.noChanges}
            </span>
          </button>
        </div>
      </div>

      {/* Confirmation Sheet */}
      {confirmOpen && (
        <div className="m-sheet-backdrop" onClick={() => !saving && setConfirmOpen(false)}>
          <div className="m-sheet-panel space-y-4" onClick={(e) => e.stopPropagation()}>
            <div className="w-10 h-1 rounded-full mx-auto opacity-30" style={{ backgroundColor: 'var(--m-text-muted)' }} />
            <h3 className="text-base font-bold">{ms.strategy.confirmLimitsTitle}</h3>
            <div className="space-y-2 max-h-48 overflow-y-auto text-xs tabular-nums">
              {analysis.changedKeys.map((k) => {
                const f = payload.fields.find((item) => item.key === k);
                const lbl = bs.fields[k]?.label || k;
                return (
                  <div key={k} className="flex items-center justify-between gap-2 p-2.5 rounded-xl m-tile">
                    <span className="font-medium truncate">{lbl}</span>
                    <span className="font-bold shrink-0">
                      {f?.value ?? '—'} → {analysis.parsedValues[k]}
                    </span>
                  </div>
                );
              })}
            </div>
            <div className="grid grid-cols-2 gap-2.5">
              <button
                type="button"
                disabled={saving}
                onClick={() => setConfirmOpen(false)}
                className="py-3 rounded-2xl text-sm font-semibold m-tile"
              >
                {t.modals.cancel}
              </button>
              <button
                type="button"
                disabled={saving}
                onClick={handleApply}
                className="py-3 rounded-2xl text-sm font-bold text-white bg-blue-600 disabled:opacity-60"
              >
                {saving ? ms.strategy.savingLimits : ms.strategy.confirmLimitsApply}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

/* ---------- Main Mobile Strategy Detail Screen ---------- */

export const MobileStrategyDetailScreen: React.FC<MobileStrategyDetailScreenProps> = ({
  bot,
  theme,
  activeEnv,
  collectedAt,
  snapshotEvents,
  countdownNowMs,
  onSnapshotRefresh,
  onSnapshotUpdated,
}) => {
  const { lang, locale, timezone, t, botName, botSubtitle } = useI18n();
  const ms = getMobileStrings(lang);

  const [chartPeriod, setChartPeriod] = useState<ChartPeriod>('24h');
  const [subTab, setSubTab] = useState<StrategySubTab>('positions');
  const [posFilter, setPosFilter] = useState<'open' | 'closed'>('open');
  const [techOpen, setTechOpen] = useState(false);

  const isCopyBot = bot.module_type === 'poly_copy';
  const supportsSettings = ['poly_weather', 'poly_copy', 'poly_crypto', 'poly_sport', 'poly_news'].includes(
    bot.module_type
  );

  useEffect(() => {
    setSubTab('positions');
    setPosFilter('open');
    setTechOpen(false);
  }, [bot.id]);

  const isolatedEvents = useMemo(() => {
    if (!snapshotEvents) return undefined;
    if (bot.env && bot.env !== activeEnv) return undefined;
    return snapshotEvents.filter((ev) => ev.bot_id === bot.id);
  }, [snapshotEvents, bot.id, bot.env, activeEnv]);

  const profitWindow = useMemo(
    () =>
      buildBotProfitWindow(
        bot,
        collectedAt,
        { start: t.overview.chartStart, now: t.overview.chartNow },
        locale,
        timezone,
        chartPeriod,
        isolatedEvents
      ),
    [bot, collectedAt, t.overview.chartStart, t.overview.chartNow, locale, timezone, chartPeriod, isolatedEvents]
  );

  const activitySeries = useMemo(
    () => buildBotActivitySeries(bot, collectedAt, locale, timezone, chartPeriod, isolatedEvents),
    [bot, collectedAt, locale, timezone, chartPeriod, isolatedEvents]
  );

  const fin = useMemo(() => computeStrategyFinancialMetrics(bot), [bot]);

  const sortedOpen = useMemo(
    () =>
      [...(bot.open_positions || [])].sort((a, b) =>
        comparePositionsBySettlement(a, b, countdownNowMs, 'asc')
      ),
    [bot.open_positions, countdownNowMs]
  );

  const resolvedClosed = useMemo(
    () => resolveClosedPositions(bot.closed_positions || [], bot.details?.trades_log),
    [bot.closed_positions, bot.details?.trades_log]
  );

  const m = bot.metrics;
  const totalPnl = Number((m.mtm_equity_usd - m.initial_balance_usd).toFixed(2));
  const totalPct = m.initial_balance_usd > 0 ? (totalPnl / m.initial_balance_usd) * 100 : 0;
  const isActive = Boolean(bot.state?.is_active);
  const displayName = botName(bot.module_type, bot.name);

  const tabs: Array<{ key: StrategySubTab; label: string }> = [
    { key: 'positions', label: ms.strategy.tabPositions },
    { key: 'metrics', label: ms.strategy.tabMetrics },
    ...(isCopyBot ? [{ key: 'whales' as const, label: ms.strategy.tabWhales }] : []),
    ...(supportsSettings ? [{ key: 'limits' as const, label: ms.strategy.tabLimits }] : []),
  ];

  // Technical details (tucked in collapsible accordion)
  const skipSummary: SkipSummaryItem[] = useMemo(() => {
    if (Array.isArray(bot.details?.skip_summary) && bot.details.skip_summary.length > 0) {
      return bot.details.skip_summary;
    }
    const entries = Object.entries(bot.action_counts || {}).filter(([k, v]) =>
      k.toUpperCase().startsWith('SKIP_') && Number(v) > 0
    );
    const total = entries.reduce((s, [, v]) => s + Number(v), 0);
    return entries
      .sort((a, b) => Number(b[1]) - Number(a[1]))
      .map(([action, count]) => ({
        action,
        count: Number(count),
        pct: total > 0 ? Number(((Number(count) / total) * 100).toFixed(1)) : 0,
      }));
  }, [bot.details?.skip_summary, bot.action_counts]);

  const stationBias = bot.details?.station_bias as StationBiasPayload | undefined;
  const cryptoAssets = (bot.details?.asset_exposure || []) as CryptoAssetExposure[];
  const arbPairsStats = bot.details?.arb_pairs_stats as ArbPairsStats | undefined;
  const arbPairs = (bot.details?.arb_pairs || []) as ArbPairItem[];
  const arbScanSummary = (bot.details?.last_scan_summary || {}) as Record<string, any>;
  const bondVerifStats = bot.details?.bond_verifications_stats as BondVerificationsStats | undefined;
  const bondVerifs = (bot.details?.bond_verifications || []) as BondVerificationItem[];
  const bondScanSummary = (bot.details?.last_scan_summary || {}) as Record<string, any>;
  const trackerSnapshots = (bot.details?.tracker_snapshots || []) as TrackerSnapshotItem[];
  const makerSummary = (bot.details?.maker_summary || {}) as Partial<MakerSummaryMetrics>;
  const makerMarkets = (bot.details?.maker_markets || []) as MakerMarketSlot[];
  const makerDailyRewards = (bot.details?.maker_daily_rewards || []) as MakerDailyRewardItem[];

  return (
    <div data-testid={`mobile-strategy-detail-${bot.id}`} className="space-y-3.5">
      {/* 1. HERO BALANCE CARD */}
      <section className="m-card p-5 space-y-3.5">
        <div className="flex items-center gap-3">
          <BotIcon icon={bot.icon} color={bot.accent_color} size="md" />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 flex-wrap">
              <h1 className="text-base font-bold truncate">{displayName}</h1>
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10.5px] font-bold ${
                  isActive ? 'm-pill-pos' : 'm-pill-amber'
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    isActive ? 'bg-emerald-500 animate-pulse' : 'bg-amber-400'
                  }`}
                />
                {isActive ? t.status.active : t.status.paused}
              </span>
              {activeEnv === 'live' && isMicroLiveBot(bot) && (
                <span className="px-2 py-0.5 rounded-full text-[10px] font-bold m-pill-pos">
                  {bot.execution_mode || 'MICRO_LIVE'}
                </span>
              )}
            </div>
            <p className="text-xs m-text-muted mt-0.5 line-clamp-1">
              {botSubtitle(bot.module_type, bot.subtitle)}
            </p>
          </div>
        </div>

        {activeEnv === 'live' && !isMicroLiveBot(bot) && (
          <div
            data-testid="mobile-strategy-dryrun-banner"
            className="p-3 rounded-2xl m-pill-amber text-xs space-y-0.5"
          >
            <div className="font-bold">{ms.portfolio.dryRunBanner}</div>
            <div className="text-[11px] opacity-90 leading-snug">{ms.portfolio.dryRunBannerDesc}</div>
          </div>
        )}

        <div className="tabular-nums space-y-1.5">
          <div className="text-[32px] font-extrabold tracking-tight leading-none">
            {fmtUsd(m.mtm_equity_usd)}
          </div>
          <div className="flex items-center gap-2 flex-wrap">
            <span
              className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-bold ${
                totalPnl > 0.004
                  ? 'm-pill-pos'
                  : totalPnl < -0.004
                    ? 'm-pill-neg'
                    : 'm-pill-neutral'
              }`}
            >
              {fmtSignedUsd(totalPnl)} · {fmtSignedPct(totalPct)}
            </span>
            <span className="text-xs m-text-muted">
              {ms.portfolio.deposit} {fmtUsd(m.initial_balance_usd, 0)}
            </span>
          </div>
        </div>

        <div className="grid grid-cols-3 gap-2 pt-1 tabular-nums">
          <div className="m-tile p-2.5">
            <div className="text-[10.5px] m-text-muted">{ms.portfolio.free}</div>
            <div className="text-xs font-bold mt-0.5">{fmtUsd(m.cash_usd)}</div>
          </div>
          <div className="m-tile p-2.5">
            <div className="text-[10.5px] m-text-muted">{ms.portfolio.inDeals}</div>
            <div className="text-xs font-bold mt-0.5">{fmtUsd(m.open_cost_usd)}</div>
          </div>
          <div className="m-tile p-2.5">
            <div className="text-[10.5px] m-text-muted">{ms.portfolio.realized}</div>
            <div
              className={`text-xs font-bold mt-0.5 ${
                m.realized_pnl_usd > 0.004
                  ? 'm-text-pos'
                  : m.realized_pnl_usd < -0.004
                    ? 'm-text-neg'
                    : ''
              }`}
            >
              {fmtSignedUsd(m.realized_pnl_usd)}
            </div>
          </div>
        </div>
      </section>

      {/* 2. LARGE INTERACTIVE STRATEGY DYNAMICS CHART */}
      <MobileDynamicsChart
        title={t.overview.strategyDynamics}
        theme={theme}
        period={chartPeriod}
        onPeriodChange={setChartPeriod}
        profitWindow={profitWindow}
        activitySeries={activitySeries}
        height={212}
        showTurnoverStrip={true}
        testId="mobile-strategy-chart"
      />

      {/* 3. SEGMENTED INNER TABS */}
      <div
        role="tablist"
        className={`m-segment w-full grid text-xs ${
          tabs.length === 4 ? 'grid-cols-4' : tabs.length === 3 ? 'grid-cols-3' : 'grid-cols-2'
        }`}
      >
        {tabs.map((tab) => (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={subTab === tab.key}
            data-testid={`mobile-strategy-tab-${tab.key}`}
            onClick={() => setSubTab(tab.key)}
            className={`m-segment-btn py-2 px-1 text-center truncate ${
              subTab === tab.key ? 'm-segment-btn-active' : ''
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* 4. TAB PANELS */}
      {subTab === 'positions' && (
        <div className="space-y-2.5">
          {/* Open / Closed toggle */}
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setPosFilter('open')}
              className={`px-3.5 py-1.5 rounded-full text-xs font-semibold tabular-nums ${
                posFilter === 'open' ? 'bg-blue-600 text-white' : 'm-card-sm m-text-sec'
              }`}
            >
              {ms.strategy.openPositions} ({sortedOpen.length})
            </button>
            <button
              type="button"
              onClick={() => setPosFilter('closed')}
              className={`px-3.5 py-1.5 rounded-full text-xs font-semibold tabular-nums ${
                posFilter === 'closed' ? 'bg-blue-600 text-white' : 'm-card-sm m-text-sec'
              }`}
            >
              {ms.strategy.closedPositions} ({resolvedClosed.rows.length})
            </button>
          </div>

          {posFilter === 'open' ? (
            sortedOpen.length === 0 ? (
              <div className="m-card p-6 text-center text-xs m-text-muted">
                {ms.strategy.noOpenPositions}
              </div>
            ) : (
              <div className="space-y-2.5">
                {sortedOpen.map((pos) => {
                  const phase = getLivePhase(pos.settlement, countdownNowMs);
                  const delayed = isSettlementDelayed(pos.settlement, countdownNowMs);
                  const secToEnd = getSecondsToEnd(pos.settlement, countdownNowMs);
                  const mtmPnl = getPositionMtmPnl(pos);
                  const winNet = pos.win_potential?.net_profit_usd ?? 0;
                  const titleText =
                    pos.city && pos.bucket_label
                      ? `${pos.city} · ${pos.bucket_label}`
                      : pos.market_question || pos.question || pos.market_label;

                  const subMeta =
                    pos.source_wallet_label
                      ? `${t.table.traderPrefix}: ${pos.source_wallet_label}`
                      : pos.horizon_tag
                        ? `${pos.target_date || ''} (${pos.horizon_tag})`
                        : pos.league
                          ? `${pos.league}${pos.sharp_decimal_odds ? ` · ${pos.sharp_decimal_odds.toFixed(2)}` : ''}`
                          : pos.asset && pos.strike_label
                            ? `${pos.asset} ${pos.strike_label}`
                            : null;

                  return (
                    <div key={`open-${pos.id}`} className="m-card-sm p-4 space-y-2.5 tabular-nums">
                      <div className="flex items-start justify-between gap-2">
                        <div className="text-[13.5px] font-semibold leading-snug line-clamp-2 flex-1">
                          {titleText}
                        </div>
                        <span
                          className={`px-2 py-0.5 rounded-md text-[10.5px] font-bold shrink-0 ${outcomeBadgeClass(
                            pos.outcome
                          )}`}
                        >
                          {pos.outcome}
                        </span>
                      </div>

                      <div className="flex items-center justify-between gap-2 text-[11px] flex-wrap">
                        {subMeta ? (
                          <span className="m-text-muted truncate max-w-[60%]">{subMeta}</span>
                        ) : (
                          <span className="m-text-muted">
                            {ms.strategy.entryNow}: {fmtPrice(pos.entry_vwap)} →{' '}
                            {fmtPrice(pos.mtm_price ?? pos.entry_vwap)}
                          </span>
                        )}

                        {phase === 'awaiting_oracle' && delayed ? (
                          <span className="inline-flex items-center gap-1 font-semibold m-text-neg">
                            <AlertTriangle size={11} />
                            {t.status.settlingDelayed}
                          </span>
                        ) : phase === 'awaiting_oracle' ? (
                          <span className="inline-flex items-center gap-1 font-semibold text-amber-500">
                            <span className="h-1.5 w-1.5 rounded-full bg-amber-400 animate-pulse" />
                            {t.status.settling}
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1 font-semibold" style={{ color: 'var(--m-accent)' }}>
                            <Clock size={11} />
                            {fmtCountdown(secToEnd, t)}
                          </span>
                        )}
                      </div>

                      <div
                        className="pt-2 border-t flex items-center justify-between gap-2 text-xs"
                        style={{ borderColor: 'var(--m-divider)' }}
                      >
                        <div>
                          <span className="m-text-muted">{ms.strategy.stake}: </span>
                          <span className="font-bold">{fmtUsd(pos.cost_usd)}</span>
                        </div>
                        <div className="text-right">
                          <span
                            className={`font-bold ${
                              mtmPnl > 0.004
                                ? 'm-text-pos'
                                : mtmPnl < -0.004
                                  ? 'm-text-neg'
                                  : 'm-text-muted'
                            }`}
                          >
                            {fmtSignedUsd(mtmPnl)}
                          </span>
                          <span className="text-[11px] m-text-muted ml-2">
                            {ms.portfolio.ifWon} {fmtCompactSignedUsd(winNet)}
                          </span>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )
          ) : resolvedClosed.rows.length === 0 ? (
            <div className="m-card p-6 text-center text-xs m-text-muted">
              {ms.strategy.noClosedPositions}
            </div>
          ) : (
            <div className="space-y-2.5">
              {resolvedClosed.rows.slice(0, 50).map((row) => {
                const pos = row.position;
                const badge = closedKindBadge(row.kind, t);
                const titleText =
                  pos.city && pos.bucket_label
                    ? `${pos.city} · ${pos.bucket_label}`
                    : pos.market_question || pos.question || pos.market_label;

                return (
                  <div key={`closed-${pos.id}-${pos.closed_at}`} className="m-card-sm p-4 space-y-2 tabular-nums">
                    <div className="flex items-start justify-between gap-2">
                      <div className="text-[13.5px] font-semibold leading-snug line-clamp-2 flex-1">
                        {titleText}
                      </div>
                      <span className={`px-2 py-0.5 rounded-full text-[10.5px] font-bold shrink-0 ${badge.cls}`}>
                        {badge.label}
                      </span>
                    </div>

                    <div className="flex items-center justify-between gap-2 text-[11px] m-text-muted">
                      <span className="inline-flex items-center gap-1.5">
                        <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${outcomeBadgeClass(pos.outcome)}`}>
                          {pos.outcome}
                        </span>
                        <span>{fmtTimestamp(pos.closed_at)}</span>
                      </span>
                      <span>
                        {fmtUsd(row.costUsd)} → {row.payoutUsd !== null ? fmtUsd(row.payoutUsd) : '—'}
                      </span>
                    </div>

                    <div
                      className="pt-2 border-t flex items-center justify-between gap-2 text-xs"
                      style={{ borderColor: 'var(--m-divider)' }}
                    >
                      <span className="m-text-muted">{t.botDetail.colFactPnl}</span>
                      <div className="flex items-center gap-2">
                        <span
                          className={`font-bold ${
                            (row.realizedPnlUsd ?? 0) > 0.004
                              ? 'm-text-pos'
                              : (row.realizedPnlUsd ?? 0) < -0.004
                                ? 'm-text-neg'
                                : 'm-text-sec'
                          }`}
                        >
                          {row.realizedPnlUsd !== null ? fmtSignedUsd(row.realizedPnlUsd) : '—'}
                        </span>
                        {row.roiPct !== null && (
                          <span className="text-[11px] m-text-muted">
                            ({fmtSignedPct(row.roiPct)})
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {subTab === 'metrics' && (
        <div data-testid="mobile-metrics-tab" className="space-y-3">
          <div className="grid grid-cols-2 gap-2.5 tabular-nums">
            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.financials.turnover}</div>
              <div className="text-lg font-extrabold mt-1">
                {fmtUsd(fin.totalTurnoverUsd, fin.totalTurnoverUsd >= 100 ? 0 : 2)}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5">
                {fin.bankrollMultiplier.toFixed(2)}x · {fin.totalDealsCount} {t.financials.dealsCountWord}
              </div>
            </div>

            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.financials.yieldLabel}</div>
              <div
                className={`text-lg font-extrabold mt-1 ${
                  fin.turnoverYieldPct !== null
                    ? fin.turnoverYieldPct >= 0
                      ? 'm-text-pos'
                      : 'm-text-neg'
                    : 'm-text-muted'
                }`}
              >
                {fin.turnoverYieldPct !== null ? fmtSignedPct(fin.turnoverYieldPct) : '—'}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5">
                {t.financials.closedVolumePrefix}:{' '}
                {fmtUsd(fin.closedTurnoverUsd, fin.closedTurnoverUsd >= 100 ? 0 : 2)}
              </div>
            </div>

            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.financials.winRateLabel}</div>
              <div className="text-lg font-extrabold mt-1">
                {fin.winRatePct !== null ? `${fin.winRatePct.toFixed(0)}%` : '—'}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5">
                {fin.winsCount + fin.lossesCount > 0 ? (
                  <>
                    <span className="m-text-pos font-semibold">{fin.winsCount}W</span> /{' '}
                    <span className="m-text-neg font-semibold">{fin.lossesCount}L</span>
                  </>
                ) : (
                  t.financials.noClosedYet
                )}
              </div>
            </div>

            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.financials.avgStakeLabel}</div>
              <div className="text-lg font-extrabold mt-1">
                {fin.avgStakeUsd !== null ? fmtUsd(fin.avgStakeUsd) : '—'}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5 truncate">
                + {fin.avgWinUsd !== null ? fmtUsd(fin.avgWinUsd) : '—'} /{' '}
                {fin.avgLossUsd !== null ? fmtSignedUsd(fin.avgLossUsd) : '—'}
              </div>
            </div>

            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.financials.maxDrawdownLabel}</div>
              <div
                className={`text-lg font-extrabold mt-1 ${
                  fin.maxDrawdownUsd > 0 ? 'm-text-neg' : 'm-text-pos'
                }`}
              >
                {fin.maxDrawdownUsd > 0 ? `-${fmtUsd(fin.maxDrawdownUsd)}` : '$0.00'}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5">
                {fin.maxDrawdownUsd > 0 ? `-${fin.maxDrawdownPct.toFixed(1)}%` : t.financials.noDrawdown}
              </div>
            </div>

            <div className="m-card-sm p-3.5">
              <div className="text-[11px] m-text-muted">{t.botDetail.forecast}</div>
              <div className="text-lg font-extrabold mt-1 m-text-pos">
                {fmtCompactSignedUsd(m.win_potential.net_profit_usd)}
              </div>
              <div className="text-[11px] m-text-muted mt-0.5">
                {t.table.revenuePrefix} {fmtUsd(m.win_potential.payout_usd)}
              </div>
            </div>
          </div>

          {/* Strategy-specific compact info cards */}
          {bot.module_type === 'poly_weather' && stationBias && (
            <div className="m-card-sm p-4 space-y-2 tabular-nums">
              <div className="text-xs font-bold">{ms.strategy.calibratedAirports}</div>
              <div className="flex items-center justify-between text-xs m-text-sec">
                <span>
                  {stationBias.calibrated_count} / {stationBias.total_count} {t.botDetail.airportsMeta}{' '}
                  {stationBias.lookback_days}d
                </span>
                <span className="text-[11px] m-text-muted">
                  {fmtTimestamp(stationBias.updated_at)}
                </span>
              </div>
            </div>
          )}

          {bot.module_type === 'poly_crypto' && cryptoAssets.length > 0 && (
            <div className="m-card-sm p-4 space-y-2.5 tabular-nums">
              <div className="text-xs font-bold">{ms.strategy.cryptoAssets}</div>
              {cryptoAssets.map((a) => (
                <div key={a.asset} className="space-y-1">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-bold">{a.asset}</span>
                    <span className="m-text-sec">
                      {fmtUsd(a.cost_usd, 0)} / {fmtUsd(a.cap_usd, 0)} ({a.open_count})
                    </span>
                  </div>
                  <div className="h-1.5 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--m-surface-muted)' }}>
                    <div
                      className="h-full rounded-full bg-violet-500"
                      style={{ width: `${Math.min(100, Math.max(0, a.utilization_pct))}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          )}

          {bot.module_type === 'poly_arb' && (
            <div data-testid="mobile-arb-metrics" className="space-y-3 tabular-nums">
              <div className="m-card-sm p-4 space-y-2.5">
                <div className="text-xs font-bold">{ms.strategy.arbPairsSummary}</div>
                <div className="grid grid-cols-3 gap-2 text-xs">
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.arbNegRiskShort}</div>
                    <div className="font-bold mt-0.5 text-teal-500">
                      {fmtInt(Number(arbScanSummary.negrisk_valid_complete || 0))}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.arbConfirmedShort}</div>
                    <div className="font-bold mt-0.5 m-text-pos">
                      {fmtInt(arbPairsStats?.confirmed_active ?? 0)}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.arbRejectedShort}</div>
                    <div className="font-bold mt-0.5 m-text-sec">
                      {fmtInt(arbPairsStats?.rejected_total ?? 0)}
                    </div>
                  </div>
                </div>
              </div>

              {skipSummary.length > 0 && (
                <div className="m-card-sm p-4 space-y-2">
                  <div className="text-xs font-bold">{ms.strategy.skipsSummary}</div>
                  {skipSummary.slice(0, 6).map((item) => (
                    <div key={item.action} className="flex items-center justify-between gap-2 text-xs">
                      <span className="m-text-sec truncate">{humanActionLabel(item.action, t)}</span>
                      <span className="font-semibold shrink-0">
                        {fmtInt(item.count)} ({item.pct.toFixed(0)}%)
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {arbPairs.length > 0 && (
                <div className="m-card-sm p-4 space-y-2.5">
                  <div className="text-xs font-bold">
                    {t.botDetail.arbPairsTitle} ({arbPairsStats?.total ?? arbPairs.length})
                  </div>
                  <div className="space-y-2">
                    {arbPairs.slice(0, 8).map((pair) => {
                      const isOk = pair.strict_entailment && pair.same_oracle && pair.confidence >= 0.95;
                      return (
                        <div key={pair.id} className="m-tile p-3 space-y-1 text-[11.5px]">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-bold text-teal-500">
                              {pair.relation_type === 'IMPLICATION_A_TO_B'
                                ? 'A ⇒ B'
                                : pair.relation_type === 'IMPLICATION_B_TO_A'
                                  ? 'B ⇒ A'
                                  : pair.relation_type}
                            </span>
                            <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${isOk ? 'm-pill-pos' : 'm-pill-neutral'}`}>
                              {isOk ? `${(pair.confidence * 100).toFixed(0)}%` : t.botDetail.arbPairRejected}
                            </span>
                          </div>
                          <div className="line-clamp-1 font-medium">A: {pair.question_a}</div>
                          <div className="line-clamp-1 m-text-sec">B: {pair.question_b}</div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          {bot.module_type === 'poly_bonds' && (
            <div data-testid="mobile-bonds-metrics" className="space-y-3 tabular-nums">
              <div className="m-card-sm p-4 space-y-2.5">
                <div className="text-xs font-bold">{ms.strategy.bondsVerifSummary}</div>
                <div className="grid grid-cols-3 gap-2 text-xs">
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.bondsPrefilterShort}</div>
                    <div className="font-bold mt-0.5 text-lime-500">
                      {fmtInt(Number(bondScanSummary.prefilter_candidates || 0))}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.bondsApprovedShort}</div>
                    <div className="font-bold mt-0.5 m-text-pos">
                      {fmtInt(bondVerifStats?.approved ?? 0)}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.bondsHighRiskShort}</div>
                    <div className="font-bold mt-0.5 text-rose-500">
                      {fmtInt(bondVerifStats?.high_risk ?? 0)}
                    </div>
                  </div>
                </div>
              </div>

              {skipSummary.length > 0 && (
                <div className="m-card-sm p-4 space-y-2">
                  <div className="text-xs font-bold">{ms.strategy.skipsSummary}</div>
                  {skipSummary.slice(0, 6).map((item) => (
                    <div key={item.action} className="flex items-center justify-between gap-2 text-xs">
                      <span className="m-text-sec truncate">{humanActionLabel(item.action, t)}</span>
                      <span className="font-semibold shrink-0">
                        {fmtInt(item.count)} ({item.pct.toFixed(0)}%)
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {bondVerifs.length > 0 && (
                <div className="m-card-sm p-4 space-y-2.5">
                  <div className="text-xs font-bold">
                    {t.botDetail.bondsVerifTitle} ({bondVerifStats?.total ?? bondVerifs.length})
                  </div>
                  <div className="space-y-2">
                    {bondVerifs.slice(0, 8).map((v) => {
                      const approved =
                        v.fact_confirmed && String(v.dispute_risk).toUpperCase() === 'LOW' && v.confidence >= 0.98;
                      return (
                        <div key={v.id} className="m-tile p-3 space-y-1 text-[11.5px]">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-bold text-lime-500">
                              {v.outcome} · {v.dispute_risk}
                            </span>
                            <span
                              className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${
                                approved ? 'm-pill-pos' : 'm-pill-neutral'
                              }`}
                            >
                              {v.fact_confirmed ? `${(v.confidence * 100).toFixed(0)}%` : t.botDetail.bondsFactNo}
                            </span>
                          </div>
                          <div className="line-clamp-2 font-medium">{v.question}</div>
                          {v.source_url && v.source_url.startsWith('http') && (
                            <a
                              href={v.source_url}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-block text-[10.5px] text-sky-400 underline truncate max-w-full"
                            >
                              {v.source_url}
                            </a>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          {bot.module_type === 'poly_trackers' && (
            <div data-testid="mobile-trackers-metrics" className="space-y-3 tabular-nums">
              <div className="m-card-sm p-4 space-y-2.5">
                <div className="text-xs font-bold">{ms.strategy.trackersSummary}</div>
                <div className="grid grid-cols-3 gap-2 text-xs">
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.trackersEventsShort}</div>
                    <div className="font-bold mt-0.5 text-pink-500">
                      {fmtInt(trackerSnapshots.length)}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.trackersStaleShort}</div>
                    <div className="font-bold mt-0.5 text-amber-500">
                      {fmtInt(Number(bot.action_counts?.SKIP_STALE_TRACKER || 0) + Number(bot.action_counts?.SKIP_WINDOW_EDGE || 0))}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.trackersTpShort}</div>
                    <div className="font-bold mt-0.5 m-text-pos">
                      {fmtInt(Number(bot.action_counts?.TRACKER_TP || 0))}
                    </div>
                  </div>
                </div>
              </div>

              {skipSummary.length > 0 && (
                <div className="m-card-sm p-4 space-y-2">
                  <div className="text-xs font-bold">{ms.strategy.skipsSummary}</div>
                  {skipSummary.slice(0, 6).map((item) => (
                    <div key={item.action} className="flex items-center justify-between gap-2 text-xs">
                      <span className="m-text-sec truncate">{humanActionLabel(item.action, t)}</span>
                      <span className="font-semibold shrink-0">
                        {fmtInt(item.count)} ({item.pct.toFixed(0)}%)
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {trackerSnapshots.length > 0 && (
                <div className="m-card-sm p-4 space-y-2.5">
                  <div className="text-xs font-bold">
                    {t.botDetail.trackersTableTitle} ({trackerSnapshots.length})
                  </div>
                  <div className="space-y-2">
                    {trackerSnapshots.slice(0, 8).map((sn) => {
                      const edgePct = sn.best_edge !== null && sn.best_edge !== undefined ? sn.best_edge * 100 : null;
                      return (
                        <div key={sn.event_slug} className="m-tile p-3 space-y-1 text-[11.5px]">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-bold text-pink-500 truncate">
                              @{sn.tracker_key} · N={fmtInt(sn.current_count)}
                            </span>
                            <span
                              className={`px-2 py-0.5 rounded-full text-[10px] font-bold shrink-0 ${
                                edgePct !== null && edgePct >= 6 ? 'm-pill-pos' : 'm-pill-neutral'
                              }`}
                            >
                              {edgePct !== null ? `${edgePct >= 0 ? '+' : ''}${edgePct.toFixed(1)}%` : '—'}
                            </span>
                          </div>
                          <div className="line-clamp-1 font-medium">{sn.event_title || sn.event_slug}</div>
                          <div className="flex items-center justify-between gap-2 text-[10.5px] m-text-muted">
                            <span>
                              {sn.proj_mean.toFixed(0)} ± {sn.proj_std.toFixed(0)} (k={sn.dispersion_k.toFixed(1)})
                            </span>
                            <span className="shrink-0">
                              {sn.hours_remaining >= 48
                                ? `${(sn.hours_remaining / 24).toFixed(1)}d`
                                : `${sn.hours_remaining.toFixed(1)}h`}
                              {sn.best_bucket_label ? ` · ${sn.best_bucket_label}` : ''}
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          {bot.module_type === 'poly_maker' && (
            <div data-testid="mobile-maker-metrics" className="space-y-3 tabular-nums">
              <div className="m-card-sm p-4 space-y-2.5">
                <div className="flex items-center justify-between gap-2">
                  <div className="text-xs font-bold">{ms.strategy.makerSummary}</div>
                  <span className="text-[10px] font-bold px-2 py-0.5 rounded-full bg-cyan-500/15 text-cyan-500">
                    {fmtUsd(Number(makerSummary.est_daily_usd ?? 0))}/d · {Number(makerSummary.est_monthly_pct ?? 0).toFixed(1)}%/m
                  </span>
                </div>
                <div className="grid grid-cols-3 gap-2 text-xs">
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.makerTodayShort}</div>
                    <div className="font-bold mt-0.5 text-cyan-500">
                      ${Number(makerSummary.accrued_today_usd ?? 0).toFixed(3)}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.makerPaidShort}</div>
                    <div className="font-bold mt-0.5 m-text-pos">
                      {fmtUsd(Number(makerSummary.total_paid_rewards_usd ?? 0))}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.makerCbShort}</div>
                    <div className="font-bold mt-0.5">
                      {fmtInt(Number(makerSummary.circuit_breaker_hits ?? 0))}
                    </div>
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-2 text-xs">
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.makerAdverseShort}</div>
                    <div className={`font-bold mt-0.5 ${Number(makerSummary.total_adverse_pnl_usd ?? 0) < 0 ? 'm-text-neg' : ''}`}>
                      {fmtSignedUsd(Number(makerSummary.total_adverse_pnl_usd ?? 0))}
                    </div>
                  </div>
                  <div className="m-tile p-2.5">
                    <div className="text-[10px] m-text-muted">{ms.strategy.makerMergeShort}</div>
                    <div className={`font-bold mt-0.5 ${Number(makerSummary.total_merge_pnl_usd ?? 0) > 0 ? 'm-text-pos' : ''}`}>
                      {fmtSignedUsd(Number(makerSummary.total_merge_pnl_usd ?? 0))}
                    </div>
                  </div>
                </div>
              </div>

              {makerMarkets.length > 0 && (
                <div className="m-card-sm p-4 space-y-2">
                  <div className="text-xs font-bold">{ms.strategy.makerSlotsTitle}</div>
                  <div className="space-y-2">
                    {makerMarkets.map((mk) => (
                      <div key={mk.condition_id} className="m-tile p-2.5 text-xs space-y-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[10px] font-bold text-cyan-500">
                            {mk.tier === 'TIER_A' ? 'Tier-A' : 'Tier-B'} · {mk.status}
                          </span>
                          <span className="font-bold text-cyan-500">{fmtUsd(mk.est_daily_reward_usd)}/d</span>
                        </div>
                        <div className="line-clamp-1 font-medium">{mk.question}</div>
                        <div className="flex items-center justify-between gap-2 text-[10.5px] m-text-muted">
                          <span>
                            Mid {fmtPrice(mk.midpoint)} · {fmtInt(mk.our_yes_shares)}/{fmtInt(mk.our_no_shares)} sh (min {fmtInt(mk.rewards_min_size)})
                          </span>
                          <span className="shrink-0">
                            Inv {fmtUsd((mk.inv_yes_cost_usd || 0) + (mk.inv_no_cost_usd || 0))}
                          </span>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {makerDailyRewards.length > 0 && (
                <div className="m-card-sm p-4 space-y-2">
                  <div className="text-xs font-bold">{ms.strategy.makerDailyTitle}</div>
                  <div className="space-y-1.5">
                    {makerDailyRewards.slice(0, 7).map((dr) => (
                      <div key={dr.utc_date} className="m-tile px-3 py-2 flex items-center justify-between text-xs">
                        <div>
                          <div className="font-semibold">{dr.utc_date}</div>
                          <div className="text-[10px] m-text-muted">{dr.status}</div>
                        </div>
                        <div className="text-right">
                          <div className="font-bold text-cyan-500">${dr.accrued_usd.toFixed(4)}</div>
                          <div className="text-[10px] m-text-muted">
                            {dr.status === 'PAID' ? fmtUsd(dr.paid_usd) : dr.status === 'BURNED' ? 'burned' : 'accruing'}
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {subTab === 'whales' && isCopyBot && (
        <MobileWhalesTab
          botId={bot.id}
          wallets={bot.details?.wallets || []}
          onSnapshotUpdated={onSnapshotUpdated}
          onSnapshotRefresh={onSnapshotRefresh}
        />
      )}

      {subTab === 'limits' && (
        <MobileBotLimitsTab bot={bot} onSettingsApplied={onSnapshotRefresh} />
      )}

      {/* 5. COLLAPSIBLE TECHNICAL DETAILS ACCORDION (Hidden by default) */}
      <section className="m-card-sm overflow-hidden">
        <button
          type="button"
          data-testid="mobile-tech-accordion-btn"
          onClick={() => setTechOpen((v) => !v)}
          aria-expanded={techOpen}
          className="w-full px-4 py-3.5 flex items-center justify-between gap-2 text-left"
        >
          <span className="inline-flex items-center gap-2 text-xs font-semibold m-text-muted">
            <Wrench size={14} />
            <span>{ms.strategy.techDetails}</span>
          </span>
          {techOpen ? (
            <ChevronUp size={16} className="m-text-muted" />
          ) : (
            <ChevronDown size={16} className="m-text-muted" />
          )}
        </button>

        {techOpen && (
          <div
            data-testid="mobile-tech-accordion-body"
            className="px-4 pb-4 pt-2 border-t space-y-3 text-xs tabular-nums"
            style={{ borderColor: 'var(--m-divider)' }}
          >
            <dl className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <dt className="m-text-muted">{ms.strategy.dockerContainer}</dt>
                <dd className="font-mono font-semibold truncate">{bot.container_name}</dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="m-text-muted">{ms.strategy.containerStatus}</dt>
                <dd className="font-medium truncate">{bot.container?.status || '—'}</dd>
              </div>
              {bot.container?.mem_used_mb !== undefined && (
                <div className="flex items-center justify-between gap-2">
                  <dt className="m-text-muted">{ms.strategy.resources}</dt>
                  <dd className="font-medium">
                    RAM {bot.container.mem_used_mb.toFixed(1)} MB · CPU{' '}
                    {(bot.container.cpu_pct ?? 0).toFixed(2)}%
                  </dd>
                </div>
              )}
              <div className="flex items-center justify-between gap-2">
                <dt className="m-text-muted">{ms.strategy.database}</dt>
                <dd className="font-medium">{fmtBytes(bot.db_size_bytes)}</dd>
              </div>
              {bot.state?.updated_at && (
                <div className="flex items-center justify-between gap-2">
                  <dt className="m-text-muted">{ms.strategy.updatedAt}</dt>
                  <dd className="font-medium">{fmtTimestamp(bot.state.updated_at)}</dd>
                </div>
              )}
              {bot.state?.pause_reason && (
                <div className="flex items-center justify-between gap-2">
                  <dt className="m-text-muted">{ms.strategy.pauseReason}</dt>
                  <dd className="font-medium text-amber-500">{bot.state.pause_reason}</dd>
                </div>
              )}
            </dl>

            {/* Skips Summary */}
            <div className="pt-2 border-t space-y-1.5" style={{ borderColor: 'var(--m-divider)' }}>
              <div className="text-[11px] font-bold m-text-sec">{ms.strategy.skipsSummary}</div>
              {skipSummary.length === 0 ? (
                <div className="text-[11px] m-text-muted">{ms.strategy.noSkips}</div>
              ) : (
                <div className="space-y-1.5">
                  {skipSummary.slice(0, 8).map((item) => (
                    <div key={item.action} className="flex items-center justify-between gap-2 text-[11.5px]">
                      <span className="m-text-sec truncate">{humanActionLabel(item.action, t)}</span>
                      <span className="font-semibold shrink-0">
                        {fmtInt(item.count)} ({item.pct.toFixed(0)}%)
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
};
