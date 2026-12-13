import React, { useEffect, useState } from 'react';
import { Check, Copy, Pause, Play, Plus, X } from 'lucide-react';
import { fetchRegistry } from '../api';
import { useI18n } from '../i18n';
import type { BotData, RegistryOnboardingInfo } from '../types';

interface ConfirmToggleModalProps {
  bot: BotData | null;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: (bot: BotData, action: 'pause' | 'resume') => void;
}

export const ConfirmToggleModal: React.FC<ConfirmToggleModalProps> = ({
  bot,
  busy,
  error,
  onCancel,
  onConfirm,
}) => {
  const { t, botName } = useI18n();
  if (!bot) return null;
  const isActive = bot.state?.is_active;
  const nextAction: 'pause' | 'resume' = isActive ? 'pause' : 'resume';
  const displayName = botName(bot.module_type, bot.name);

  return (
    <div className="fixed inset-0 z-[100] flex items-center justify-center p-4 bg-slate-950/75 backdrop-blur-md">
      <div role="dialog" aria-modal="true" className="glass-card w-full max-w-md p-6 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <div
              className={`h-10 w-10 rounded-xl flex items-center justify-center border ${
                isActive
                  ? 'bg-amber-500/15 border-amber-400/30 text-amber-500'
                  : 'bg-emerald-500/15 border-emerald-400/30 text-emerald-500'
              }`}
            >
              {isActive ? <Pause size={18} /> : <Play size={18} />}
            </div>
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {displayName} — {isActive ? t.modals.pauseTitle : t.modals.resumeTitle}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {t.modals.toggleSubtitle}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onCancel}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-white focus:outline-none"
          >
            <X size={16} />
          </button>
        </div>

        <p className="mt-4 text-xs leading-relaxed text-slate-600 dark:text-slate-300">
          {isActive ? t.modals.pauseBody : t.modals.resumeBody}
        </p>

        {error && (
          <div className="mt-3 p-2.5 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-600 dark:text-rose-300">
            {error}
          </div>
        )}

        <div className="mt-6 flex items-center justify-end gap-2.5">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="px-4 py-2 rounded-xl text-xs font-medium bg-slate-200/70 dark:bg-white/[0.08] text-slate-700 dark:text-slate-200"
          >
            {t.modals.cancel}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onConfirm(bot, nextAction)}
            className={`px-4 py-2 rounded-xl text-xs font-semibold text-white transition-all disabled:opacity-60 ${
              isActive
                ? 'bg-amber-600 hover:bg-amber-500'
                : 'bg-emerald-600 hover:bg-emerald-500'
            }`}
          >
            {busy
              ? t.modals.applying
              : isActive
                ? t.modals.confirmPause
                : t.modals.confirmResume}
          </button>
        </div>
      </div>
    </div>
  );
};

interface AddBotModalProps {
  open: boolean;
  onClose: () => void;
}

export const AddBotModal: React.FC<AddBotModalProps> = ({ open, onClose }) => {
  const { t } = useI18n();
  const [info, setInfo] = useState<RegistryOnboardingInfo | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (open && !info) {
      fetchRegistry()
        .then(setInfo)
        .catch(() => {});
    }
  }, [open, info]);

  if (!open) return null;

  const templateJson = JSON.stringify(
    info?.template || {
      id: 'avito_radar',
      name: 'Avito Radar',
      subtitle: 'Classifieds monitor',
      strategy_type: 'Classifieds Sniper',
      module_type: 'generic',
      icon: 'radar',
      accent_color: '#f59e0b',
      db_path: '/root/sim_bots/avito_radar/data/avito_radar.db',
      container_name: 'sim_avito_radar',
      enabled: true,
    },
    null,
    2
  );

  const handleCopy = () => {
    navigator.clipboard?.writeText(templateJson);
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div className="fixed inset-0 z-[100] flex items-center justify-center p-4 bg-slate-950/75 backdrop-blur-md">
      <div
        role="dialog"
        aria-modal="true"
        className="glass-card w-full max-w-2xl max-h-[90vh] overflow-y-auto p-6 shadow-2xl space-y-5"
      >
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="h-10 w-10 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-500 dark:text-sky-400 flex items-center justify-center">
              <Plus size={19} />
            </div>
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {t.modals.addBotTitle}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {t.modals.addBotSubtitle}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-white focus:outline-none"
          >
            <X size={17} />
          </button>
        </div>

        {info?.supported_module_types && (
          <div>
            <div className="text-xs font-semibold text-slate-800 dark:text-slate-100 mb-2">
              {t.modals.supportedModules}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
              {info.supported_module_types.map((m) => (
                <div
                  key={m.type}
                  className="p-2.5 rounded-xl bg-slate-100/75 dark:bg-white/[0.045] border border-slate-200/80 dark:border-white/10"
                >
                  <div className="font-mono font-semibold text-blue-600 dark:text-sky-400">
                    {m.type}
                  </div>
                  <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                    {m.description}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        <div>
          <div className="flex items-center justify-between mb-1.5">
            <span className="text-xs font-semibold text-slate-800 dark:text-slate-100">
              {t.modals.templateLabel}
            </span>
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium bg-blue-500/15 hover:bg-blue-500/25 text-blue-600 dark:text-sky-300 border border-blue-400/30 transition-colors"
            >
              {copied ? <Check size={13} /> : <Copy size={13} />}
              {copied ? t.modals.copied : t.modals.copyJson}
            </button>
          </div>
          <pre className="p-4 rounded-xl bg-slate-950/90 text-slate-100 font-mono text-[11px] overflow-x-auto border border-white/10 leading-relaxed">
            {templateJson}
          </pre>
        </div>

        <div className="flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-xl text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white"
          >
            {t.modals.gotIt}
          </button>
        </div>
      </div>
    </div>
  );
};
