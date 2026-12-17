import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  ENV_STORAGE_KEY,
  MOBILE_BREAKPOINT_PX,
  THEME_STORAGE_KEY,
  VIEW_MODE_STORAGE_KEY,
  isMobilePath,
  parseRequestedBotIdFromUrl,
  readStoredEnv,
  readStoredTheme,
  readStoredViewOverride,
  resolveAppMode,
  shouldShowReturnToMobileLink,
  writeStoredEnv,
  writeStoredTheme,
  writeStoredViewOverride,
  type StorageLike,
} from '../src/mobile/viewportMode.ts';

function createMemoryStorage(): StorageLike {
  const store = new Map<string, string>();
  return {
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
    },
    removeItem(key: string) {
      store.delete(key);
    },
  };
}

test('Desktop viewport (>= 768px) renders strictly Desktop without mobile return link', () => {
  for (const width of [768, 1024, 1280, 1440, 1920]) {
    const mode = resolveAppMode({
      pathname: '/',
      viewportWidth: width,
      storedOverride: null,
    });
    assert.equal(mode, 'desktop', `Expected desktop at ${width}px`);
    assert.equal(
      shouldShowReturnToMobileLink({ mode, viewportWidth: width }),
      false,
      `Desktop at ${width}px must not render return-to-mobile pill`
    );
  }
});

test('Mobile viewport (< 768px) automatically mounts isolated MobileApp', () => {
  assert.equal(MOBILE_BREAKPOINT_PX, 768);
  for (const width of [320, 375, 390, 414, 767]) {
    const mode = resolveAppMode({
      pathname: '/',
      viewportWidth: width,
      storedOverride: null,
    });
    assert.equal(mode, 'mobile', `Expected mobile at ${width}px`);
  }
});

test('Direct /m route always mounts MobileApp even on desktop viewports', () => {
  assert.equal(isMobilePath('/m'), true);
  assert.equal(isMobilePath('/m/portfolio'), true);
  assert.equal(isMobilePath('/'), false);
  assert.equal(isMobilePath('/markets'), false);

  assert.equal(
    resolveAppMode({ pathname: '/m', viewportWidth: 1440, storedOverride: null }),
    'mobile'
  );
  assert.equal(
    resolveAppMode({ pathname: '/m', viewportWidth: 1280, storedOverride: 'desktop' }),
    'mobile'
  );
});

test('Manual localStorage view-mode override switches cleanly between Desktop and Mobile', () => {
  const storage = createMemoryStorage();
  assert.equal(readStoredViewOverride(storage), null);

  // User on 390px phone taps "Открыть ПК-версию"
  writeStoredViewOverride('desktop', storage);
  assert.equal(storage.getItem(VIEW_MODE_STORAGE_KEY), 'desktop');
  const overrideDesktop = readStoredViewOverride(storage);
  assert.equal(overrideDesktop, 'desktop');

  const phoneInDesktopMode = resolveAppMode({
    pathname: '/',
    viewportWidth: 390,
    storedOverride: overrideDesktop,
  });
  assert.equal(phoneInDesktopMode, 'desktop');
  assert.equal(
    shouldShowReturnToMobileLink({ mode: phoneInDesktopMode, viewportWidth: 390 }),
    true,
    'Phone forced into Desktop mode must show return-to-mobile button'
  );

  // User taps "Мобильная версия" to return
  writeStoredViewOverride('mobile', storage);
  assert.equal(readStoredViewOverride(storage), 'mobile');
  assert.equal(
    resolveAppMode({ pathname: '/', viewportWidth: 1280, storedOverride: 'mobile' }),
    'mobile'
  );

  // Resetting override restores auto viewport detection
  writeStoredViewOverride(null, storage);
  assert.equal(readStoredViewOverride(storage), null);
  assert.equal(
    resolveAppMode({ pathname: '/', viewportWidth: 1280, storedOverride: null }),
    'desktop'
  );
});

test('Contour env (paper|live) and theme stay 100% synchronized via shared localStorage keys', () => {
  const storage = createMemoryStorage();
  assert.equal(ENV_STORAGE_KEY, 'polyhub-env');
  assert.equal(THEME_STORAGE_KEY, 'polyhub-theme');

  assert.equal(readStoredEnv(storage), 'paper');
  writeStoredEnv('live', storage);
  assert.equal(storage.getItem('polyhub-env'), 'live');
  assert.equal(readStoredEnv(storage), 'live');

  writeStoredEnv('paper', storage);
  assert.equal(readStoredEnv(storage), 'paper');

  assert.equal(readStoredTheme(storage), 'dark');
  writeStoredTheme('light', storage);
  assert.equal(storage.getItem('polyhub-theme'), 'light');
  assert.equal(readStoredTheme(storage), 'light');
});

test('Mobile CSS is strictly scoped under .mobile-app so zero styles can leak to Desktop', () => {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const cssPath = path.resolve(__dirname, '../src/mobile/mobile.css');
  const rawCss = fs.readFileSync(cssPath, 'utf-8');

  // Strip block comments and @keyframes blocks
  const stripped = rawCss
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/@keyframes\s+m-[^{]+\{[\s\S]*?\n\}/g, '');

  const selectorMatches = Array.from(stripped.matchAll(/([^{}]+)\{/g));
  assert.ok(selectorMatches.length > 10, 'Expected mobile CSS rules to be present');

  for (const m of selectorMatches) {
    const selectorGroup = m[1].trim();
    if (!selectorGroup || selectorGroup.startsWith('@')) continue;
    for (const sel of selectorGroup.split(',')) {
      const clean = sel.trim();
      assert.ok(
        clean.startsWith('.mobile-app') || clean.startsWith('.dark .mobile-app'),
        `Unscoped mobile CSS selector detected: "${clean}"`
      );
    }
  }
});

test('PWA manifest.json and index.html safe-area / Apple meta tags are valid', () => {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const publicDir = path.resolve(__dirname, '../public');
  const manifestPath = path.join(publicDir, 'manifest.json');
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));

  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.start_url, '/');
  assert.ok(Array.isArray(manifest.icons));

  const sizes = manifest.icons.map((i: { sizes: string }) => i.sizes);
  assert.ok(sizes.includes('192x192'), 'manifest.json must include 192x192 icon');
  assert.ok(sizes.includes('512x512'), 'manifest.json must include 512x512 icon');

  for (const icon of manifest.icons as Array<{ src: string }>) {
    const file = path.join(publicDir, icon.src.replace(/^\//, ''));
    assert.ok(fs.existsSync(file), `Referenced icon missing: ${icon.src}`);
  }
  assert.ok(fs.existsSync(path.join(publicDir, 'apple-touch-icon.png')));

  const indexHtml = fs.readFileSync(path.resolve(__dirname, '../index.html'), 'utf-8');
  assert.ok(indexHtml.includes('viewport-fit=cover'));
  assert.ok(indexHtml.includes('apple-mobile-web-app-capable'));
  assert.ok(indexHtml.includes('manifest.json'));
  assert.ok(indexHtml.includes('apple-touch-icon.png'));
});

test('Direct legacy strategy URLs parse cleanly so hidden Weather v2 redirects to Overview without 404/crash', () => {
  assert.equal(parseRequestedBotIdFromUrl('/bots/poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/bot/live_poly_weather'), 'live_poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/strategies/poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/m/bot/poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/m/strategies/live_poly_weather'), 'live_poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/', '?bot=poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/', '', '#/bot/poly_weather'), 'poly_weather');
  assert.equal(parseRequestedBotIdFromUrl('/'), null);
  assert.equal(parseRequestedBotIdFromUrl('/m'), null);
});

test('Desktop and Mobile Trade Feed components render Open/Settling/Closed tabs and zero hardcoded Weather v2 wallet badges', () => {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const feedSrc = fs.readFileSync(
    path.resolve(__dirname, '../src/components/UpcomingSettlementsFeed.tsx'),
    'utf-8'
  );
  assert.ok(feedSrc.includes("key: 'open'"));
  assert.ok(feedSrc.includes("key: 'settling'"));
  assert.ok(feedSrc.includes("key: 'closed'"));
  assert.ok(!feedSrc.includes("key: '24h'"));
  assert.ok(feedSrc.includes('feed-closed-card'));
  assert.ok(feedSrc.includes('feed-card-win-chance'));
  assert.ok(feedSrc.includes('feed-card-payout-box'));
  assert.ok(feedSrc.includes('feed-closed-payout-box'));
  assert.ok(!feedSrc.includes('fmtCompactSignedUsd'));
  assert.ok(!feedSrc.includes('t.feed.ifWonPrefix'));

  const mobilePortSrc = fs.readFileSync(
    path.resolve(__dirname, '../src/mobile/MobilePortfolioScreen.tsx'),
    'utf-8'
  );
  assert.ok(mobilePortSrc.includes('mobile-feed-tab-${tab.key}'));
  assert.ok(mobilePortSrc.includes("key: 'open'"));
  assert.ok(mobilePortSrc.includes("key: 'settling'"));
  assert.ok(mobilePortSrc.includes("key: 'closed'"));
  assert.ok(mobilePortSrc.includes('mobile-feed-closed-card'));
  assert.ok(mobilePortSrc.includes('mobile-feed-win-chance'));
  assert.ok(mobilePortSrc.includes('mobile-feed-payout-box'));
  assert.ok(mobilePortSrc.includes('mobile-feed-closed-payout-box'));
  assert.ok(!mobilePortSrc.includes('fmtCompactSignedUsd'));

  const walletSrc = fs.readFileSync(
    path.resolve(__dirname, '../src/components/WalletScreen.tsx'),
    'utf-8'
  );
  const mobileWalletSrc = fs.readFileSync(
    path.resolve(__dirname, '../src/mobile/MobileWalletScreen.tsx'),
    'utf-8'
  );
  assert.ok(!walletSrc.includes('live_poly_weather'));
  assert.ok(!mobileWalletSrc.includes('live_poly_weather'));
});
