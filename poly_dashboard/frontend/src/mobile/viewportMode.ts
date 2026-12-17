import type { ContourEnv } from '../types';

export const MOBILE_BREAKPOINT_PX = 768;
export const VIEW_MODE_STORAGE_KEY = 'polyhub-view-mode';
export const ENV_STORAGE_KEY = 'polyhub-env';
export const THEME_STORAGE_KEY = 'polyhub-theme';

export type AppViewMode = 'mobile' | 'desktop';
export type StoredViewOverride = 'mobile' | 'desktop' | null;

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export function isMobilePath(pathname: string): boolean {
  const clean = (pathname || '/').trim();
  return clean === '/m' || clean.startsWith('/m/');
}

const KNOWN_BOT_ID_RE = /^[a-zA-Z0-9_-]{1,64}$/;

/**
 * Extracts a requested bot/strategy id from direct URLs like:
 * /bots/poly_weather, /bot/poly_weather, /strategies/poly_weather, /poly_weather,
 * /m/bot/poly_weather, ?bot=poly_weather, or #/bot/poly_weather.
 */
export function parseRequestedBotIdFromUrl(
  pathname: string,
  search: string = '',
  hash: string = ''
): string | null {
  try {
    const params = new URLSearchParams(search || '');
    const qBot = (params.get('bot') || params.get('strategy') || '').trim();
    if (qBot && KNOWN_BOT_ID_RE.test(qBot)) {
      return qBot;
    }
  } catch {
    // ignore malformed query
  }

  const candidates = [pathname || '', (hash || '').replace(/^#/, '')];
  for (const raw of candidates) {
    const clean = raw.trim().replace(/^\/+|\/+$/g, '');
    if (!clean) continue;
    const parts = clean.split('/').filter(Boolean);
    const body = parts[0] === 'm' ? parts.slice(1) : parts;
    if (body.length === 0) continue;
    if (
      body.length >= 2 &&
      ['bot', 'bots', 'strategy', 'strategies'].includes(body[0].toLowerCase()) &&
      KNOWN_BOT_ID_RE.test(body[1])
    ) {
      return body[1];
    }
    if (
      body.length === 1 &&
      /^(?:live_)?poly_[a-z0-9_]+$/i.test(body[0])
    ) {
      return body[0];
    }
  }
  return null;
}

export function parseStoredViewOverride(raw: string | null | undefined): StoredViewOverride {
  if (raw === 'desktop' || raw === 'mobile') return raw;
  return null;
}

export function resolveAppMode(params: {
  pathname: string;
  viewportWidth: number;
  storedOverride: StoredViewOverride;
}): AppViewMode {
  if (isMobilePath(params.pathname)) {
    return 'mobile';
  }
  if (params.storedOverride === 'desktop') {
    return 'desktop';
  }
  if (params.storedOverride === 'mobile') {
    return 'mobile';
  }
  return params.viewportWidth < MOBILE_BREAKPOINT_PX ? 'mobile' : 'desktop';
}

export function shouldShowReturnToMobileLink(params: {
  mode: AppViewMode;
  viewportWidth: number;
}): boolean {
  return params.mode === 'desktop' && params.viewportWidth < MOBILE_BREAKPOINT_PX;
}

export function readStoredViewOverride(storage?: StorageLike | null): StoredViewOverride {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return null;
    return parseStoredViewOverride(s.getItem(VIEW_MODE_STORAGE_KEY));
  } catch {
    return null;
  }
}

export function writeStoredViewOverride(
  override: StoredViewOverride,
  storage?: StorageLike | null
): void {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return;
    if (override === null) {
      s.removeItem(VIEW_MODE_STORAGE_KEY);
    } else {
      s.setItem(VIEW_MODE_STORAGE_KEY, override);
    }
  } catch {
    // ignore storage errors in restricted environments
  }
}

export function readStoredEnv(storage?: StorageLike | null): ContourEnv {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return 'paper';
    return s.getItem(ENV_STORAGE_KEY) === 'live' ? 'live' : 'paper';
  } catch {
    return 'paper';
  }
}

export function writeStoredEnv(env: ContourEnv, storage?: StorageLike | null): void {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return;
    s.setItem(ENV_STORAGE_KEY, env);
  } catch {
    // ignore
  }
}

export function readStoredTheme(storage?: StorageLike | null): 'dark' | 'light' {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return 'dark';
    return s.getItem(THEME_STORAGE_KEY) === 'light' ? 'light' : 'dark';
  } catch {
    return 'dark';
  }
}

export function writeStoredTheme(theme: 'dark' | 'light', storage?: StorageLike | null): void {
  try {
    const s = storage ?? (typeof localStorage !== 'undefined' ? localStorage : null);
    if (!s) return;
    s.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // ignore
  }
}
