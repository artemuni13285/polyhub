import React, { useEffect, useRef, useState } from 'react';
import { Check, ChevronDown, Globe } from 'lucide-react';
import { LANGUAGE_OPTIONS, useI18n, type LangCode } from '../i18n';

interface LanguageSwitcherProps {
  onSelectLanguage?: (code: LangCode) => void;
}

export const LanguageSwitcher: React.FC<LanguageSwitcherProps> = ({ onSelectLanguage }) => {
  const { lang, setLang } = useI18n();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDocClick);
    document.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onDocClick);
      document.removeEventListener('keydown', onEsc);
    };
  }, []);

  const current = LANGUAGE_OPTIONS.find((o) => o.code === lang) || LANGUAGE_OPTIONS[0];

  const handleChoose = (code: LangCode) => {
    setLang(code);
    onSelectLanguage?.(code);
    setOpen(false);
  };

  return (
    <div ref={ref} className="relative inline-flex items-center">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-label="Language"
        aria-expanded={open}
        className="glass-control h-9 inline-flex items-center gap-1.5 px-3 rounded-full text-xs font-semibold text-slate-800 dark:text-slate-100 backdrop-blur-xl focus:outline-none"
      >
        <Globe size={14} className="text-blue-600 dark:text-sky-400 shrink-0" />
        <span>{current.short}</span>
        <ChevronDown
          size={12}
          className={`text-slate-400 transition-transform ${open ? 'rotate-180' : ''}`}
        />
      </button>

      {open && (
        <div
          className="glass-dropdown w-44 p-1.5"
          style={{
            position: 'absolute',
            top: 'calc(100% + 8px)',
            right: 0,
            zIndex: 1000,
          }}
        >
          {LANGUAGE_OPTIONS.map((opt) => {
            const active = opt.code === lang;
            return (
              <button
                key={opt.code}
                type="button"
                onClick={() => handleChoose(opt.code)}
                className={`w-full flex items-center justify-between gap-2 px-3 py-2 rounded-xl text-xs font-medium transition-colors focus:outline-none ${
                  active
                    ? 'bg-blue-500/15 text-blue-700 dark:text-sky-300'
                    : 'text-slate-700 dark:text-slate-200 hover:bg-slate-100/80 dark:hover:bg-white/[0.08]'
                }`}
              >
                <span className="flex items-center gap-2">
                  <span className="font-mono text-[10px] opacity-70">{opt.short}</span>
                  <span>{opt.nativeName}</span>
                </span>
                {active && <Check size={13} className="shrink-0" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
};
