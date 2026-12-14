import React from 'react';
import { Pause, Play, X } from 'lucide-react';
import { useI18n } from '../i18n';
import type { BotData } from '../types';

interface MobileConfirmSheetProps {
  bot: BotData | null;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: (bot: BotData, action: 'pause' | 'resume') => void;
}

export const MobileConfirmSheet: React.FC<MobileConfirmSheetProps> = ({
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
  const name = botName(bot.module_type, bot.name);

  return (
    <div
      className="m-sheet-backdrop"
      onClick={() => {
        if (!busy) onCancel();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        className="m-sheet-panel space-y-4"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drag handle */}
        <div className="w-10 h-1 rounded-full mx-auto opacity-30" style={{ backgroundColor: 'var(--m-text-muted)' }} />

        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <div
              className={`h-11 w-11 rounded-2xl flex items-center justify-center shrink-0 ${
                isActive ? 'm-pill-amber' : 'm-pill-pos'
              }`}
            >
              {isActive ? <Pause size={20} /> : <Play size={20} />}
            </div>
            <div>
              <h3 className="text-base font-bold leading-snug">
                {name} — {isActive ? t.modals.pauseTitle : t.modals.resumeTitle}
              </h3>
              <p className="text-xs m-text-muted mt-0.5">{t.modals.toggleSubtitle}</p>
            </div>
          </div>

          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="p-2 rounded-full m-tile m-text-muted"
            aria-label="Закрыть"
          >
            <X size={16} />
          </button>
        </div>

        <p className="text-[13px] leading-relaxed m-text-sec">
          {isActive ? t.modals.pauseBody : t.modals.resumeBody}
        </p>

        {error && (
          <div className="p-3 rounded-xl m-pill-neg text-xs font-medium">{error}</div>
        )}

        <div className="grid grid-cols-2 gap-2.5 pt-1">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="py-3 rounded-2xl text-sm font-semibold m-tile"
          >
            {t.modals.cancel}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onConfirm(bot, nextAction)}
            className={`py-3 rounded-2xl text-sm font-semibold text-white transition-opacity disabled:opacity-60 ${
              isActive ? 'bg-amber-600' : 'bg-emerald-600'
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
