import React, { createContext, useCallback, useContext, useMemo, useState } from 'react';
import { en } from './en';
import { fr } from './fr';
import { ru } from './ru';
import { vi } from './vi';
import { LANGUAGE_OPTIONS, type LangCode, type TranslationDict } from './types';

export { LANGUAGE_OPTIONS };
export type { LangCode, TranslationDict };

const DICTS: Record<LangCode, TranslationDict> = { ru, en, fr, vi };

const LOCALE_MAP: Record<LangCode, string> = {
  ru: 'ru-RU',
  en: 'en-US',
  fr: 'fr-FR',
  vi: 'vi-VN',
};

export const TIMEZONE_OPTIONS: Array<{ value: string; label: string; shortLabel: string }> = [
  { value: 'Asia/Tomsk', label: 'Asia/Tomsk (UTC+7)', shortLabel: 'Томск' },
  { value: 'UTC', label: 'UTC (UTC+0)', shortLabel: 'UTC' },
  { value: 'Europe/Moscow', label: 'Europe/Moscow (UTC+3)', shortLabel: 'МСК' },
  { value: 'Europe/Paris', label: 'Europe/Paris (UTC+1)', shortLabel: 'CET' },
  { value: 'Asia/Ho_Chi_Minh', label: 'Asia/Ho_Chi_Minh (UTC+7)', shortLabel: 'ICT' },
  { value: 'America/New_York', label: 'America/New_York (UTC-5)', shortLabel: 'EST' },
];

export function isValidLang(v: unknown): v is LangCode {
  return v === 'ru' || v === 'en' || v === 'fr' || v === 'vi';
}

interface I18nContextValue {
  lang: LangCode;
  locale: string;
  timezone: string;
  t: TranslationDict;
  setLang: (next: LangCode) => void;
  setTimezone: (next: string) => void;
  formatDeals: (count: number) => string;
  botName: (moduleType: string, fallback: string) => string;
  botTag: (moduleType: string, fallback?: string) => string;
  botSubtitle: (moduleType: string, fallback?: string) => string;
  tzShort: string;
}

const I18nContext = createContext<I18nContextValue | null>(null);

export const I18nProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [lang, setLangState] = useState<LangCode>(() => {
    const saved = localStorage.getItem('polyhub-lang');
    return isValidLang(saved) ? saved : 'ru';
  });

  const [timezone, setTimezoneState] = useState<string>(() => {
    return localStorage.getItem('polyhub-tz') || 'Asia/Tomsk';
  });

  const setLang = useCallback((next: LangCode) => {
    setLangState(next);
    localStorage.setItem('polyhub-lang', next);
    document.documentElement.lang = next;
  }, []);

  const setTimezone = useCallback((next: string) => {
    const val = next || 'Asia/Tomsk';
    setTimezoneState(val);
    localStorage.setItem('polyhub-tz', val);
  }, []);

  const value = useMemo<I18nContextValue>(() => {
    const t = DICTS[lang];
    const locale = LOCALE_MAP[lang];

    const formatDeals = (count: number): string => {
      if (lang === 'ru') {
        const n = Math.abs(count) % 100;
        const n1 = n % 10;
        if (n > 10 && n < 20) return `${count} сделок`;
        if (n1 === 1) return `${count} сделка`;
        if (n1 >= 2 && n1 <= 4) return `${count} сделки`;
        return `${count} сделок`;
      }
      if (lang === 'en') return count === 1 ? '1 deal' : `${count} deals`;
      if (lang === 'fr') return count <= 1 ? `${count} op.` : `${count} op.`;
      return `${count} lệnh`;
    };

    const botName = (moduleType: string, fallback: string): string => {
      if (moduleType === 'poly_copy') return t.strategies.poly_copy.name;
      if (moduleType === 'poly_weather') return t.strategies.poly_weather.name;
      if (moduleType === 'poly_crypto') return t.strategies.poly_crypto.name;
      if (moduleType === 'poly_sport') return t.strategies.poly_sport.name;
      if (moduleType === 'poly_arb') return t.strategies.poly_arb.name;
      if (moduleType === 'poly_bonds') return t.strategies.poly_bonds.name;
      if (moduleType === 'poly_trackers') return t.strategies.poly_trackers.name;
      if (moduleType === 'poly_maker') return t.strategies.poly_maker.name;
      if (moduleType === 'poly_news') return t.strategies.poly_news.name;
      return fallback;
    };

    const botTag = (moduleType: string, fallback?: string): string => {
      if (moduleType === 'poly_copy') return t.strategies.poly_copy.tag;
      if (moduleType === 'poly_weather') return t.strategies.poly_weather.tag;
      if (moduleType === 'poly_crypto') return t.strategies.poly_crypto.tag;
      if (moduleType === 'poly_sport') return t.strategies.poly_sport.tag;
      if (moduleType === 'poly_arb') return t.strategies.poly_arb.tag;
      if (moduleType === 'poly_bonds') return t.strategies.poly_bonds.tag;
      if (moduleType === 'poly_trackers') return t.strategies.poly_trackers.tag;
      if (moduleType === 'poly_maker') return t.strategies.poly_maker.tag;
      if (moduleType === 'poly_news') return t.strategies.poly_news.tag;
      return fallback || t.strategies.generic.tag;
    };

    const botSubtitle = (moduleType: string, fallback?: string): string => {
      if (moduleType === 'poly_copy') return t.strategies.poly_copy.subtitle;
      if (moduleType === 'poly_weather') return t.strategies.poly_weather.subtitle;
      if (moduleType === 'poly_crypto') return t.strategies.poly_crypto.subtitle;
      if (moduleType === 'poly_sport') return t.strategies.poly_sport.subtitle;
      if (moduleType === 'poly_arb') return t.strategies.poly_arb.subtitle;
      if (moduleType === 'poly_bonds') return t.strategies.poly_bonds.subtitle;
      if (moduleType === 'poly_trackers') return t.strategies.poly_trackers.subtitle;
      if (moduleType === 'poly_maker') return t.strategies.poly_maker.subtitle;
      if (moduleType === 'poly_news') return t.strategies.poly_news.subtitle;
      return fallback || '';
    };

    const tzOption = TIMEZONE_OPTIONS.find((o) => o.value === timezone);
    const tzShort =
      timezone === 'Asia/Tomsk'
        ? lang === 'ru'
          ? 'Томск'
          : 'Tomsk'
        : tzOption?.shortLabel || timezone;

    return {
      lang,
      locale,
      timezone,
      t,
      setLang,
      setTimezone,
      formatDeals,
      botName,
      botTag,
      botSubtitle,
      tzShort,
    };
  }, [lang, timezone, setLang, setTimezone]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
};

export function useI18n(): I18nContextValue {
  const ctx = useContext(I18nContext);
  if (!ctx) throw new Error('useI18n must be used inside I18nProvider');
  return ctx;
}
