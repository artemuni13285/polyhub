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
