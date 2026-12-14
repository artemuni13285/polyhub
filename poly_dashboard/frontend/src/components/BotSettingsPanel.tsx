import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  CheckCircle2,
  History,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldAlert,
  SlidersHorizontal,
  X,
} from 'lucide-react';
import { fetchBotSettings, updateBotSettings } from '../api';
import { useI18n } from '../i18n';
import type { BotData, BotSettingField, BotSettingsPayload } from '../types';
import { fmtTimestamp, fmtUsd } from '../utils/format';
import { GlassTooltip } from './GlassTooltip';

interface BotSettingsPanelProps {
  bot: BotData;
  onRequestToggleBot: (bot: BotData) => void;
  onSettingsApplied?: () => void;
}

function formatFieldUnit(
  unit: BotSettingField['unit'],
  unitDays: string,
  unitCount: string,
  unitHours: string,
  unitSec: string
): string {
  if (unit === 'USD') return '$';
  if (unit === '%') return '%';
  if (unit === 'days') return unitDays;
  if (unit === 'hours') return unitHours;
  if (unit === 'sec') return unitSec;
  return unitCount;
}

function formatFieldVal(
  val: number | null | undefined,
  field: BotSettingField,
  unitDays: string,
  unitCount: string,
  unitHours: string,
  unitSec: string
): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  const numStr = field.value_type === 'int' ? String(Math.round(val)) : String(Number(val.toFixed(2)));
  if (field.unit === 'USD') return `$${numStr}`;
  if (field.unit === '%') return `${numStr}%`;
  if (field.unit === 'days') return `${numStr} ${unitDays}`;
  if (field.unit === 'hours') return `${numStr} ${unitHours}`;
  if (field.unit === 'sec') return `${numStr} ${unitSec}`;
  return `${numStr} ${unitCount}`;
}

export const BotSettingsPanel: React.FC<BotSettingsPanelProps> = ({
  bot,
  onRequestToggleBot,
  onSettingsApplied,
}) => {
  const { t, botName } = useI18n();
  const bs = t.botSettings;
  const isActive = bot.state?.is_active;

  const [payload, setPayload] = useState<BotSettingsPayload | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState<boolean>(true);
  const [reloading, setReloading] = useState<boolean>(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [restartContainer, setRestartContainer] = useState<boolean>(true);
  const [confirmOpen, setConfirmOpen] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [appliedInfo, setAppliedInfo] = useState<{
    backupPath?: string;
    restarted?: boolean;
    restartMessage?: string;
  } | null>(null);

  const syncDraftFromPayload = useCallback((data: BotSettingsPayload) => {
    const next: Record<string, string> = {};
    for (const f of data.fields) {
      next[f.key] = f.value !== null && f.value !== undefined ? String(f.value) : '';
    }
    setDraft(next);
  }, []);

  const loadSettings = useCallback(
    async (refresh = false) => {
      if (refresh) setReloading(true);
      else setLoading(true);
      setLoadError(null);
      try {
        const data = await fetchBotSettings(bot.id, refresh);
        setPayload(data);
        syncDraftFromPayload(data);
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : t.auth.errors.generic);
      } finally {
        setLoading(false);
        setReloading(false);
      }
    },
    [bot.id, syncDraftFromPayload, t.auth.errors.generic]
  );

  useEffect(() => {
    setAppliedInfo(null);
    setSaveError(null);
    loadSettings(false);
  }, [loadSettings]);

  const parsedAnalysis = useMemo(() => {
    if (!payload) {
      return {
        parsedValues: {} as Record<string, number>,
        changedKeys: [] as string[],
        fieldErrors: {} as Record<string, string>,
        crossError: null as string | null,
        riskIncreasedKeys: [] as string[],
      };
    }

    const parsedValues: Record<string, number> = {};
    const changedKeys: string[] = [];
    const fieldErrors: Record<string, string> = {};
    const riskIncreasedKeys: string[] = [];

    for (const f of payload.fields) {
      const raw = (draft[f.key] ?? '').trim();
      if (raw === '') {
        fieldErrors[f.key] = `${bs.rangeHint}: ${f.min} – ${f.max}`;
        continue;
      }
      const num = Number(raw);
      if (!Number.isFinite(num)) {
        fieldErrors[f.key] = `${bs.rangeHint}: ${f.min} – ${f.max}`;
        continue;
      }
      if (f.value_type === 'int' && !Number.isInteger(num)) {
        fieldErrors[f.key] = `${bs.rangeHint}: ${f.min} – ${f.max} (int)`;
        continue;
      }
      if (num < f.min || num > f.max) {
        fieldErrors[f.key] = `${bs.rangeHint}: ${f.min} – ${f.max}`;
        continue;
      }

      parsedValues[f.key] = f.value_type === 'int' ? Math.round(num) : Number(num.toFixed(4));
      const orig = f.value;
      const isChanged = orig === null || orig === undefined || Math.abs(parsedValues[f.key] - orig) > 1e-6;
      if (isChanged) {
        changedKeys.push(f.key);
        if (orig !== null && orig !== undefined) {
          if (f.risk_direction === 'higher_is_riskier' && parsedValues[f.key] > orig) {
            riskIncreasedKeys.push(f.key);
          } else if (f.risk_direction === 'lower_is_riskier' && parsedValues[f.key] < orig) {
            riskIncreasedKeys.push(f.key);
          }
        }
      }
    }

    let crossError: string | null = null;
    if (
      parsedValues.max_position_usd !== undefined &&
      parsedValues.max_total_exposure_usd !== undefined &&
      parsedValues.max_position_usd > parsedValues.max_total_exposure_usd
    ) {
      crossError = 'max_position_usd ≤ max_total_exposure_usd';
    } else if (
      parsedValues.max_position_usd !== undefined &&
      parsedValues.max_market_exposure_usd !== undefined &&
      parsedValues.max_position_usd > parsedValues.max_market_exposure_usd
    ) {
      crossError = 'max_position_usd ≤ max_market_exposure_usd';
    } else if (
      parsedValues.max_market_exposure_usd !== undefined &&
      parsedValues.max_total_exposure_usd !== undefined &&
      parsedValues.max_market_exposure_usd > parsedValues.max_total_exposure_usd
    ) {
      crossError = 'max_market_exposure_usd ≤ max_total_exposure_usd';
    } else if (
      parsedValues.max_position_usd !== undefined &&
      parsedValues.max_usd_per_market !== undefined &&
      parsedValues.max_position_usd > parsedValues.max_usd_per_market
    ) {
      crossError = 'max_position_usd ≤ max_usd_per_market';
    } else if (
      parsedValues.max_usd_per_market !== undefined &&
      parsedValues.max_total_exposure_usd !== undefined &&
      parsedValues.max_usd_per_market > parsedValues.max_total_exposure_usd
    ) {
      crossError = 'max_usd_per_market ≤ max_total_exposure_usd';
    } else if (
      parsedValues.confirmed_min_net_edge_pct !== undefined &&
      parsedValues.catalyst_min_net_edge_pct !== undefined &&
      parsedValues.confirmed_min_net_edge_pct > parsedValues.catalyst_min_net_edge_pct
    ) {
      crossError = 'confirmed_min_net_edge_pct ≤ catalyst_min_net_edge_pct';
    } else if (parsedValues.max_trade_usd !== undefined) {
      for (const capKey of ['max_exposure_btc_usd', 'max_exposure_eth_usd', 'max_exposure_sol_usd']) {
        if (parsedValues[capKey] !== undefined && parsedValues.max_trade_usd > parsedValues[capKey]) {
          crossError = `max_trade_usd ≤ ${capKey}`;
          break;
        }
      }
    }
    if (
      !crossError &&
      parsedValues.kill_switch_daily_loss_pct !== undefined &&
      parsedValues.kill_switch_max_drawdown_pct !== undefined &&
      parsedValues.kill_switch_daily_loss_pct > parsedValues.kill_switch_max_drawdown_pct
    ) {
      crossError = 'kill_switch_daily_loss_pct ≤ kill_switch_max_drawdown_pct';
    }

    return { parsedValues, changedKeys, fieldErrors, crossError, riskIncreasedKeys };
  }, [payload, draft, bs.rangeHint]);

  const hasValidationErrors =
    Object.keys(parsedAnalysis.fieldErrors).length > 0 || Boolean(parsedAnalysis.crossError);
  const canApply = parsedAnalysis.changedKeys.length > 0 && !hasValidationErrors && !saving;

  const handleReset = () => {
    if (!payload) return;
    syncDraftFromPayload(payload);
    setSaveError(null);
  };

  const handleConfirmApply = async () => {
    if (!payload || !canApply) return;
    setSaving(true);
    setSaveError(null);
    try {
      const patchValues: Record<string, number> = {};
      for (const k of parsedAnalysis.changedKeys) {
        patchValues[k] = parsedAnalysis.parsedValues[k];
      }
      const res = await updateBotSettings(bot.id, {
        values: patchValues,
        restart_container: restartContainer,
      });
      setPayload(res);
      syncDraftFromPayload(res);
      setAppliedInfo({
        backupPath: res.backup_path,
        restarted: res.restarted,
        restartMessage: res.restart_message,
      });
      setConfirmOpen(false);
      onSettingsApplied?.();
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : t.auth.errors.generic);
    } finally {
      setSaving(false);
    }
  };

  const fieldLabel = (key: string) => bs.fields[key]?.label || key;
  const fieldTip = (key: string) => bs.fields[key]?.tip || '';
  const depositUsd = payload?.initial_balance_usd || bot.metrics?.initial_balance_usd || 2000;

  return (
    <div className="space-y-6">
      {/* Main Settings Form Card */}
      <section className="glass-card p-6 space-y-5">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div className="flex items-start gap-3">
            <div className="h-10 w-10 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center shrink-0">
              <SlidersHorizontal size={18} />
            </div>
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {bs.panelTitle}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 leading-relaxed">
                {bs.panelSubtitle}
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={() => loadSettings(true)}
            disabled={loading || reloading}
            className="glass-control self-start sm:self-center inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 focus:outline-none disabled:opacity-50 shrink-0"
          >
            <RefreshCw size={13} className={reloading ? 'animate-spin text-blue-500' : ''} />
            <span>{bs.reloadBtn}</span>
          </button>
        </div>

        {/* Strategy Pause / Resume Control Strip */}
        <div className="p-4 rounded-2xl bg-white/50 dark:bg-white/[0.04] border border-slate-200/75 dark:border-white/10 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div className="space-y-0.5">
            <div className="flex items-center gap-2 text-xs font-semibold text-slate-900 dark:text-white">
              <span
                className={`h-2 w-2 rounded-full ${
                  isActive ? 'bg-emerald-400 animate-pulse' : 'bg-amber-400'
                }`}
              />
              <span>{bs.botStateTitle}</span>
              <span
                className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                  isActive
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/30'
                    : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-400/30'
                }`}
              >
                {isActive ? t.status.active : t.status.paused}
              </span>
            </div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              {isActive ? bs.botStateActiveDesc : bs.botStatePausedDesc}
            </p>
          </div>

          <button
            type="button"
            onClick={() => onRequestToggleBot(bot)}
            className={`self-start sm:self-center inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold border transition-colors focus:outline-none shrink-0 ${
              isActive
                ? 'bg-amber-500/15 hover:bg-amber-500/25 text-amber-700 dark:text-amber-300 border-amber-400/30'
                : 'bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-700 dark:text-emerald-300 border-emerald-400/30'
            }`}
          >
            {isActive ? <Pause size={14} /> : <Play size={14} />}
            <span>{isActive ? t.botDetail.pauseBtn : t.botDetail.resumeBtn}</span>
          </button>
        </div>

        {/* Success / Error Alerts */}
        {appliedInfo && (
          <div className="p-4 rounded-2xl bg-emerald-500/15 border border-emerald-400/35 text-xs text-emerald-800 dark:text-emerald-200 flex items-start gap-2.5">
            <CheckCircle2 size={16} className="shrink-0 mt-0.5 text-emerald-500" />
            <div className="space-y-1 min-w-0">
              <div className="font-bold">{bs.appliedSuccess}</div>
              <div>{appliedInfo.restarted ? bs.restartedOk : bs.restartedSkipped}</div>
              {appliedInfo.backupPath && (
                <div className="text-[11px] font-mono opacity-80 truncate">
                  {bs.backupCreatedLabel}: {appliedInfo.backupPath}
                </div>
              )}
            </div>
          </div>
        )}

        {loadError && (
          <div className="p-4 rounded-2xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200 flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <AlertTriangle size={15} className="shrink-0" />
              <span>{loadError}</span>
            </div>
            <button
              type="button"
              onClick={() => loadSettings(true)}
              className="px-2.5 py-1 rounded-lg bg-rose-500/20 hover:bg-rose-500/30 font-semibold"
            >
              {t.overview.retry}
            </button>
          </div>
        )}

        {loading && !payload ? (
          <div className="py-10 flex items-center justify-center gap-2.5 text-xs text-slate-500 dark:text-slate-400">
            <RefreshCw size={15} className="animate-spin text-blue-500" />
            <span>{bs.loading}</span>
          </div>
        ) : payload ? (
          <>
            {/* Fields Grid */}
            <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 tabular-nums">
              {payload.fields.map((field) => {
                const rawVal = draft[field.key] ?? '';
                const errMsg = parsedAnalysis.fieldErrors[field.key];
                const isChanged = parsedAnalysis.changedKeys.includes(field.key);
                const isRiskier = parsedAnalysis.riskIncreasedKeys.includes(field.key);
                const numVal = Number(rawVal);
                const showDepositPct =
                  field.unit === 'USD' &&
                  depositUsd > 0 &&
                  Number.isFinite(numVal) &&
                  (field.key === 'max_total_exposure_usd' ||
                    field.key === 'max_position_usd' ||
                    field.key === 'max_trade_usd' ||
                    field.key === 'max_exposure_btc_usd' ||
                    field.key === 'max_exposure_eth_usd' ||
                    field.key === 'max_exposure_sol_usd' ||
                    field.key === 'min_cash_reserve_usd');
                const pctOfDeposit = showDepositPct ? (numVal / depositUsd) * 100 : null;
                const unitBadge = formatFieldUnit(field.unit, bs.unitDays, bs.unitCount, t.time.hourShort, bs.unitSec || 'сек');

                return (
                  <div
                    key={field.key}
                    className={`p-4 rounded-2xl border transition-colors ${
                      errMsg
                        ? 'bg-rose-500/10 border-rose-400/40'
                        : isRiskier
                          ? 'bg-amber-500/10 border-amber-400/35'
                          : isChanged
                            ? 'bg-blue-500/10 border-blue-400/35'
                            : 'bg-white/50 dark:bg-white/[0.04] border-slate-200/75 dark:border-white/10'
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2 mb-2">
                      <label
                        htmlFor={`setting-${bot.id}-${field.key}`}
                        className="text-xs font-semibold text-slate-800 dark:text-slate-100 leading-snug flex items-center gap-1.5"
                      >
                        <span>{fieldLabel(field.key)}</span>
                        {fieldTip(field.key) && <GlassTooltip text={fieldTip(field.key)} />}
                      </label>
                      {isChanged && (
                        <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-blue-500/15 text-blue-700 dark:text-sky-300 shrink-0">
                          {formatFieldVal(field.value, field, bs.unitDays, bs.unitCount, t.time.hourShort, bs.unitSec || 'сек')} →
                        </span>
                      )}
                    </div>

                    <div className="relative">
                      <input
                        id={`setting-${bot.id}-${field.key}`}
                        type="number"
                        min={field.min}
                        max={field.max}
                        step={field.step}
                        value={rawVal}
                        onChange={(e) => {
                          setDraft((prev) => ({ ...prev, [field.key]: e.target.value }));
                          setSaveError(null);
                        }}
                        className="glass-input w-full pr-12 pl-3.5 py-2 rounded-xl text-sm font-bold text-slate-900 dark:text-white"
                      />
                      <span className="absolute right-3 top-1/2 -translate-y-1/2 text-xs font-semibold text-slate-400 pointer-events-none">
                        {unitBadge}
                      </span>
                    </div>

                    <div className="mt-2 flex items-center justify-between gap-2 text-[11px]">
                      {errMsg ? (
                        <span className="text-rose-600 dark:text-rose-400 font-medium">{errMsg}</span>
                      ) : (
                        <span className="text-slate-500 dark:text-slate-400">
                          {bs.rangeHint}: {field.min}–{field.max}
                          {field.unit === '%' ? '%' : field.unit === 'USD' ? '$' : ''}
                        </span>
                      )}
                      {pctOfDeposit !== null && !errMsg && (
                        <span className="text-slate-500 dark:text-slate-300 font-medium">
                          {pctOfDeposit.toFixed(0)}% {bs.ofDepositPct}
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            {parsedAnalysis.crossError && (
              <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200 flex items-center gap-2">
                <AlertTriangle size={14} className="shrink-0" />
                <span>{parsedAnalysis.crossError}</span>
              </div>
            )}

            {/* Risk Increase Warning */}
            {parsedAnalysis.riskIncreasedKeys.length > 0 && (
              <div className="p-4 rounded-2xl bg-amber-500/15 border border-amber-400/35 text-xs text-amber-800 dark:text-amber-200 flex items-start gap-2.5">
                <ShieldAlert size={16} className="shrink-0 mt-0.5 text-amber-500" />
                <div>
                  <div className="font-bold">{bs.riskWarningTitle}</div>
                  <p className="mt-0.5 opacity-90 leading-relaxed">{bs.riskWarningText}</p>
                </div>
              </div>
            )}

            {/* Restart Checkbox + Save Actions */}
            <div className="pt-4 border-t border-slate-200/60 dark:border-white/10 flex flex-col lg:flex-row lg:items-center justify-between gap-4">
              <label className="flex items-start gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={restartContainer}
                  onChange={(e) => setRestartContainer(e.target.checked)}
                  className="mt-0.5 rounded border-slate-400 text-blue-600 focus:ring-blue-500"
                />
                <div className="text-xs">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">
                    {bs.restartCheckboxLabel}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400">
                    {bs.restartCheckboxHint}
                  </div>
                </div>
              </label>

              <div className="flex flex-wrap items-center gap-2.5 shrink-0">
                {parsedAnalysis.changedKeys.length === 0 ? (
                  <span className="text-[11px] text-slate-400 dark:text-slate-500">
                    {bs.noChangesHint}
                  </span>
                ) : (
                  <button
                    type="button"
                    onClick={handleReset}
                    disabled={saving}
                    className="glass-control inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 focus:outline-none"
                  >
                    <RotateCcw size={13} />
                    <span>{bs.resetBtn}</span>
                  </button>
                )}

                <button
                  type="button"
                  disabled={!canApply}
                  onClick={() => {
                    setSaveError(null);
                    setConfirmOpen(true);
                  }}
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 transition-colors disabled:opacity-45 disabled:cursor-not-allowed focus:outline-none shadow-sm"
                >
                  <Save size={14} />
                  <span>{saving ? bs.applyingBtn : bs.applyBtn}</span>
                </button>
              </div>
            </div>

            {/* Footer technical meta */}
            <div className="text-[11px] text-slate-400 dark:text-slate-500 flex flex-wrap items-center gap-x-4 gap-y-1 font-mono">
              <span>{payload.config_path}</span>
              <span>Docker: {payload.container_name}</span>
              <span>
                {t.overview.deposit}: {fmtUsd(depositUsd, 0)}
              </span>
            </div>
          </>
        ) : null}
      </section>

      {/* Audit History Card */}
      {payload && (
        <section className="glass-card p-5 space-y-3">
          <div className="flex items-center gap-2">
            <History size={15} className="text-slate-400" />
            <h4 className="text-sm font-bold text-slate-900 dark:text-white">{bs.auditTitle}</h4>
          </div>

          {payload.audit_log.length === 0 ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">{bs.auditEmpty}</p>
          ) : (
            <div className="divide-y divide-slate-200/50 dark:divide-white/[0.07] text-xs">
              {payload.audit_log.map((entry) => (
                <div
                  key={entry.id}
                  className="py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2"
                >
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-[11px] text-slate-400 tabular-nums">
                        {fmtTimestamp(entry.created_at)}
                      </span>
                      <span className="font-semibold text-slate-800 dark:text-slate-100">
                        {entry.user_label}
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                          entry.restarted
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/25'
                            : 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border-slate-400/25'
                        }`}
                      >
                        {entry.restarted ? bs.auditRestartedBadge : bs.auditNoRestartBadge}
                      </span>
                    </div>
                    <div className="flex flex-wrap gap-1.5 text-[11px] tabular-nums">
                      {Object.entries(entry.changes).map(([k, diff]) => (
                        <span
                          key={k}
                          className="px-2 py-0.5 rounded-md bg-slate-100/80 dark:bg-white/[0.06] text-slate-700 dark:text-slate-200"
                        >
                          {fieldLabel(k)}: <span className="opacity-65">{diff.old ?? '—'}</span> →{' '}
                          <strong>{diff.new}</strong>
                        </span>
                      ))}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Confirmation Modal (Portal to document.body) */}
      {confirmOpen &&
        payload &&
        createPortal(
          <div className="fixed inset-0 z-[9990] flex items-center justify-center p-4 bg-slate-950/70 backdrop-blur-md">
            <div className="glass-card w-full max-w-lg p-6 space-y-4 shadow-2xl border border-white/15">
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-center gap-3">
                  <div className="h-10 w-10 rounded-xl bg-blue-500/20 border border-blue-400/35 text-blue-500 dark:text-sky-300 flex items-center justify-center shrink-0">
                    <SlidersHorizontal size={18} />
                  </div>
                  <div>
                    <h3 className="text-base font-bold text-slate-900 dark:text-white">
                      {bs.confirmTitle}
                    </h3>
                    <p className="text-xs text-slate-500 dark:text-slate-400">
                      {botName(bot.module_type, bot.name)} · {payload.container_name}
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => !saving && setConfirmOpen(false)}
                  className="p-1.5 rounded-lg text-slate-400 hover:text-slate-800 dark:hover:text-white"
                >
                  <X size={16} />
                </button>
              </div>

              <p className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                {bs.confirmSubtitle}
              </p>

              <div className="p-3.5 rounded-2xl bg-slate-100/80 dark:bg-white/[0.05] border border-slate-200/80 dark:border-white/10 space-y-2 tabular-nums">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  {bs.confirmChangesLabel}
                </div>
                {parsedAnalysis.changedKeys.map((key) => {
                  const f = payload.fields.find((x) => x.key === key)!;
                  const newVal = parsedAnalysis.parsedValues[key];
                  return (
                    <div
                      key={key}
                      className="flex items-center justify-between gap-2 text-xs py-1 border-b last:border-b-0 border-slate-200/50 dark:border-white/[0.06]"
                    >
                      <span className="text-slate-700 dark:text-slate-200 font-medium">
                        {fieldLabel(key)}
                      </span>
                      <span className="font-mono">
                        <span className="text-slate-400">
                          {formatFieldVal(f.value, f, bs.unitDays, bs.unitCount, t.time.hourShort, bs.unitSec || 'сек')}
                        </span>{' '}
                        →{' '}
                        <strong className="text-blue-600 dark:text-sky-300">
                          {formatFieldVal(newVal, f, bs.unitDays, bs.unitCount, t.time.hourShort, bs.unitSec || 'сек')}
                        </strong>
                      </span>
                    </div>
                  );
                })}
              </div>

              <div className="text-xs text-slate-600 dark:text-slate-300">
                {restartContainer ? (
                  <span>
                    {bs.confirmRestartNote}{' '}
                    <code className="font-mono font-semibold text-slate-900 dark:text-white">
                      {payload.container_name}
                    </code>
                    .
                  </span>
                ) : (
                  <span>{bs.confirmNoRestartNote}</span>
                )}
              </div>

              {saveError && (
                <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200">
                  {saveError}
                </div>
              )}

              <div className="flex items-center justify-end gap-2.5 pt-2">
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => setConfirmOpen(false)}
                  className="glass-control px-4 py-2 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200"
                >
                  {t.modals.cancel}
                </button>
                <button
                  type="button"
                  disabled={saving}
                  onClick={handleConfirmApply}
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-60"
                >
                  {saving ? <RefreshCw size={13} className="animate-spin" /> : <Save size={13} />}
                  <span>{saving ? bs.applyingBtn : bs.confirmSubmitBtn}</span>
                </button>
              </div>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
