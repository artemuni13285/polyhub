import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildBotActivitySeries,
  buildBotProfitWindow,
  buildPeriodActivitySeries,
  buildPortfolioProfitSeries,
  buildPortfolioProfitWindow,
  computeNiceYTicks,
  formatChartBadgeUsd,
  formatChartYAxisTick,
  getTzDayStartMs,
  summarizeActivitySeries,
} from '../src/utils/charts.ts';
import {
  collectRecentClosedPositions,
  comparePositionsBySettlement,
  computeSettlementFeedSummary,
  filterPositionsByFeedTab,
  fmtClosedFeedTime,
  fmtFeedSettlementTime,
  fmtWinChancePct,
  getClosedFeedPayoutBox,
  getClosedFeedStatusMeta,
  getEntryWinChancePct,
  getOpenFeedPayoutBox,
  getPositionMtmPnl,
  getPositionWinChancePct,
  getSettlementSortGroup,
  getWinChanceTone,
  isSettlementDelayed,
  payoutBoxClasses,
  RECENT_CLOSED_FEED_LIMIT,
  shouldShowFeedSummary,
  winChanceColorClass,
} from '../src/utils/settlement.ts';
import {
  computeStrategyFinancialMetrics,
  resolveClosedPositions,
} from '../src/utils/closedPositions.ts';
import {
  humanActionLabel,
  humanSkipDescription,
  humanizeEventNote,
} from '../src/utils/humanLabels.ts';
import { fmtCompactSignedUsd, fmtSignedUsd, fmtUsd } from '../src/utils/format.ts';
import { buildScopedChartSnapshot } from '../src/utils/liveScope.ts';
import { getMobileStrings } from '../src/mobile/mobileI18n.ts';
import { ru } from '../src/i18n/ru.ts';
import { en } from '../src/i18n/en.ts';
import { fr } from '../src/i18n/fr.ts';
import { vi } from '../src/i18n/vi.ts';
import type { BotData, DashboardSnapshot, PositionItem, SettlementInfo } from '../src/types.ts';

function makeSnapshot(overrides: Partial<DashboardSnapshot> = {}): DashboardSnapshot {
  const base: DashboardSnapshot = {
    collected_at: '2026-12-12T16:31:35Z',
    summary: {
      initial_balance_usd: 6000,
      cash_usd: 4999.36,
      open_cost_usd: 1320,
      realized_equity_usd: 6319.36,
      mtm_equity_usd: 6355.63,
      realized_pnl_usd: 319.36,
      unrealized_pnl_usd: 36.27,
      total_fees_usd: 15.2,
      active_bots: 3,
      total_bots: 3,
      open_positions_count: 26,
      win_potential: {
        cost_usd: 1320,
        payout_usd: 2739,
        net_profit_usd: 1419,
        roi_pct: 107.5,
      },
      capital_allocation: [],
    },
    analytics: {
      pnl_series: [
        {
          date: '2026-12-11',
          realized_pnl_usd: 0,
          mtm_pnl_usd: 0,
          portfolio_mtm_usd: 6000,
          daily_realized_pnl_usd: 0,
          buys: 25,
          closes: 0,
          skips: 844,
          buy_volume_usd: 1320,
        },
        {
          date: '2026-12-12',
          realized_pnl_usd: 319.36,
          mtm_pnl_usd: 355.63,
          portfolio_mtm_usd: 6355.63,
          daily_realized_pnl_usd: 319.36,
          buys: 8,
          closes: 6,
          skips: 2033,
          buy_volume_usd: 347.92,
        },
      ],
      daily_activity: [],
    },
    system: {
      hostname: 'equicore-server',
      cpu_cores: 4,
      load_avg: [0.3, 0.3, 0.3],
      cpu_load_pct: 8,
      ram_total_mb: 8000,
      ram_used_mb: 3000,
      ram_used_pct: 37,
      disk_total_gb: 80,
      disk_used_gb: 20,
      disk_used_pct: 25,
      uptime_seconds: 100000,
      geoblock: { blocked: true, ip: '1.2.3.4', country: 'DE', region: 'HE' },
      containers: [],
      vertex_ai_today: {
        calls: 78,
        daily_limit: 200,
        tokens_in: 91000,
        tokens_out: 12000,
        cost_usd: 0.2,
        model: 'gemini-3-flash-preview',
      },
    },
    bots: [
      {
        id: 'poly_weather',
        name: 'Погода v2',
        subtitle: '',
        strategy_type: 'Weather Quant',
        module_type: 'poly_weather',
        icon: 'cloud-sun',
        accent_color: '#10b981',
        db_path: '',
        db_size_bytes: 0,
        container_name: 'sim_poly_weather',
        container: {},
        state: {
          initial_balance_usd: 2000,
          cash_usd: 1000,
          peak_equity_usd: 2320,
          daily_start_equity_usd: 2000,
          is_active: true,
        },
        metrics: {
          initial_balance_usd: 2000,
          cash_usd: 1000,
          open_cost_usd: 1200,
          open_mtm_value_usd: 1236.27,
          realized_equity_usd: 2319.36,
          mtm_equity_usd: 2355.63,
          realized_pnl_usd: 319.36,
          unrealized_pnl_usd: 36.27,
          open_positions_count: 25,
          closed_positions_count: 5,
          total_fees_usd: 12,
          win_potential: { cost_usd: 1200, payout_usd: 2500, net_profit_usd: 1300, roi_pct: 108 },
        },
        action_counts: {},
        daily_stats: [],
        sparkline: [],
        open_positions: [
          {
            id: 10,
            bot_id: 'poly_weather',
            bot_name: 'Погода v2',
            bot_color: '#10b981',
            condition_id: '0xopen1',
            market_label: 'London · 10°C',
            outcome: 'NO',
            token_id: 'tok10',
            shares: 100,
            cost_usd: 50,
            status: 'OPEN',
            opened_at: '2026-12-12T04:00:00Z',
            unrealized_pnl_usd: 36.27,
            win_potential: { cost_usd: 50, payout_usd: 100, net_profit_usd: 50, roi_pct: 100 },
          },
        ],
        closed_positions: [],
        details: {},
      },
    ],
    open_positions: [],
    events: [
      {
        id: 'w:1',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-11T22:26:51Z',
        action: 'BUY',
        title: 'Chicago · 38-39°F',
        outcome: 'NO',
        size_usd: 55.46,
      },
      {
        id: 'w:2',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-12T09:04:00Z', // 16:04 Tomsk!
        action: 'RESOLVE',
        title: 'Chicago · 38-39°F',
        outcome: 'NO',
        pnl_usd: -55.46,
      },
      {
        id: 'w:3',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-12T10:15:00Z', // 17:15 Tomsk
        action: 'RESOLVE',
        title: 'San Francisco · 56-57°F',
        outcome: 'NO',
        pnl_usd: 134.45,
      },
      {
        id: 'w:4',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-12T13:30:00Z', // 20:30 Tomsk
        action: 'RESOLVE',
        title: 'Wellington · 22°C',
        outcome: 'NO',
        pnl_usd: 240.37,
      },
    ],
    clob_quotes_ok: 26,
    clob_quotes_total: 26,
  };
  return { ...base, ...overrides };
}

function makePos(id: number, label: string, settlement: SettlementInfo): PositionItem {
  return {
    id,
    bot_id: id === 1 ? 'poly_copy' : 'poly_weather',
    bot_name: id === 1 ? 'Копитрейдер' : 'Погода v2',
    bot_color: id === 1 ? '#3b82f6' : '#10b981',
    condition_id: `0xc${id}`,
    market_label: label,
    outcome: 'NO',
    token_id: `tok${id}`,
    shares: 100,
    cost_usd: 50,
    status: 'OPEN',
    win_potential: { cost_usd: 50, payout_usd: 100, net_profit_usd: 50, roi_pct: 100 },
    settlement,
  };
}

test('Profit chart generates distinct scales and labels for 24h, 7d, 30d, and all', () => {
  const snap = makeSnapshot();
  const labels = { start: 'Старт', now: 'Сейчас' };

  const s24h = buildPortfolioProfitSeries(snap, labels, 'ru-RU', 'Asia/Tomsk', '24h');
  const s7d = buildPortfolioProfitSeries(snap, labels, 'ru-RU', 'Asia/Tomsk', '7d');
  const s30d = buildPortfolioProfitSeries(snap, labels, 'ru-RU', 'Asia/Tomsk', '30d');
  const sAll = buildPortfolioProfitSeries(snap, labels, 'ru-RU', 'Asia/Tomsk', 'all');

  // 7d must have strictly 7 calendar-day points, 30d strictly 30 calendar-day points
  assert.equal(s7d.length, 7);
  assert.equal(s30d.length, 30);
  assert.notEqual(s24h.length, s7d.length);
  assert.notEqual(s24h.length, s30d.length);

  // All modes terminate with live "Сейчас" point
  assert.equal(s24h[s24h.length - 1].label, 'Сейчас');
  assert.equal(s7d[s7d.length - 1].label, 'Сейчас');
  assert.equal(s30d[s30d.length - 1].label, 'Сейчас');
  assert.equal(sAll[sAll.length - 1].label, 'Сейчас');

  // 24h uses HH:mm intraday axis ticks AND captures the Chicago -$55.46 dip at 16:04 Tomsk
  assert.match(s24h[0].label, /^\d{2}:\d{2}$/);
  assert.ok(s24h.some((p) => p.label === '16:04' && p.realizedPnl < 0));

  // 7d & 30d start with $0 realized on pre-launch calendar dates and null MTM (no snapshot yet)
  assert.equal(s7d[0].realizedPnl, 0);
  assert.equal(s7d[0].mtmPnl, null);
  assert.equal(s7d[0].hasMtmSnapshot, false);
  assert.equal(s30d[0].realizedPnl, 0);
  assert.equal(s30d[0].mtmPnl, null);
  assert.notEqual(s7d[0].label, s30d[0].label);

  // 'all' (< 48h history) starts at 'Старт' and preserves the negative realized dip
  assert.equal(sAll[0].label, 'Старт');
  assert.ok(sAll.some((p) => p.realizedPnl < 0));

  // Nice Y-scale includes 0 and negative min when series goes below $0
  const allVals = s24h.flatMap((p) => (p.mtmPnl !== null ? [p.realizedPnl, p.mtmPnl] : [p.realizedPnl]));
  const minVal = Math.min(...allVals);
  const maxVal = Math.max(...allVals);
  const nice = computeNiceYTicks(minVal, maxVal);
  assert.ok(nice.ticks.includes(0));
  assert.ok(nice.domain[0] < 0);
});

test('24h window computes true 24h delta when prior history exists older than 24h', () => {
  const snap = makeSnapshot({
    collected_at: '2026-12-15T12:00:00Z',
    summary: {
      ...makeSnapshot().summary,
      realized_pnl_usd: 250,
      mtm_equity_usd: 6300,
      unrealized_pnl_usd: 50,
    },
    events: [
      {
        id: 'old:1',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-13T10:00:00Z', // 50h ago (outside 24h window)
        action: 'RESOLVE',
        title: 'Old Win',
        outcome: 'NO',
        pnl_usd: 150,
      },
      {
        id: 'recent:2',
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        timestamp: '2026-12-15T06:00:00Z', // 6h ago (inside 24h window)
        action: 'RESOLVE',
        title: 'Recent Win',
        outcome: 'NO',
        pnl_usd: 100,
      },
    ],
  });

  const w24 = buildPortfolioProfitWindow(
    snap,
    { start: 'Старт', now: 'Сейчас' },
    'ru-RU',
    'Asia/Tomsk',
    '24h'
  );
  const wAll = buildPortfolioProfitWindow(
    snap,
    { start: 'Старт', now: 'Сейчас' },
    'ru-RU',
    'Asia/Tomsk',
    'all'
  );

  // Only +$100 realized happened in the last 24h (vs +$250 all-time)
  assert.equal(w24.periodRealizedDeltaUsd, 100);
  assert.equal(wAll.periodRealizedDeltaUsd, 250);
  // History > 48h -> 'all' auto-aggregates by days
  assert.equal(wAll.points[0].label, 'Старт');
  assert.equal(wAll.points[wAll.points.length - 1].label, 'Сейчас');
});

test('Upcoming Settlements puts fresh ~00:59 above delayed 08:00 and orders in_progress ascending', () => {
  const nowMs = Date.parse('2026-12-12T16:31:35Z'); // 2026-12-12 23:31:35 Tomsk (UTC+7)

  const spursDelayed = makePos(1, 'Spurs vs. Celtics', {
    phase: 'awaiting_oracle',
    market_end_utc: '2026-12-12T01:00:00Z', // 12 Dec 08:00 Tomsk
    resolve_start_utc: '2026-12-12T01:00:00Z',
    resolve_end_utc: '2026-12-12T03:00:00Z', // 12 Dec 10:00 Tomsk (>13h overdue!)
  });

  const taipeiFresh = makePos(2, 'Taipei · 22°C', {
    phase: 'awaiting_oracle',
    market_end_utc: '2026-12-12T15:59:59Z', // 12 Dec 22:59 Tomsk
    resolve_start_utc: '2026-12-12T17:59:59Z', // 13 Dec 00:59 Tomsk
    resolve_end_utc: '2026-12-12T20:59:59Z', // 13 Dec 03:59 Tomsk (fresh!)
  });

  const londonSoon = makePos(3, 'London · 10°C', {
    phase: 'in_progress',
    market_end_utc: '2026-12-12T23:59:59Z', // 13 Dec 06:59 Tomsk
    resolve_start_utc: '2026-12-13T01:59:59Z', // 13 Dec 08:59 Tomsk
    resolve_end_utc: '2026-12-13T04:59:59Z',
  });

  const tokyoLater = makePos(4, 'Tokyo · 14°C', {
    phase: 'in_progress',
    market_end_utc: '2026-12-14T14:59:59Z', // > 24h away!
    resolve_start_utc: '2026-12-14T16:59:59Z', // 14 Dec 23:59 Tomsk
    resolve_end_utc: '2026-12-14T19:59:59Z',
  });

  const unknownPos = makePos(5, 'Unknown Market', {
    phase: 'unknown',
    market_end_utc: null,
    resolve_start_utc: null,
    resolve_end_utc: null,
  });

  assert.equal(isSettlementDelayed(spursDelayed.settlement, nowMs), true);
  assert.equal(isSettlementDelayed(taipeiFresh.settlement, nowMs), false);
  assert.equal(getSettlementSortGroup(taipeiFresh.settlement, nowMs), 0);
  assert.equal(getSettlementSortGroup(londonSoon.settlement, nowMs), 1);
  assert.equal(getSettlementSortGroup(spursDelayed.settlement, nowMs), 2);
  assert.equal(getSettlementSortGroup(unknownPos.settlement, nowMs), 3);

  const sorted = [unknownPos, tokyoLater, spursDelayed, londonSoon, taipeiFresh].sort((a, b) =>
    comparePositionsBySettlement(a, b, nowMs, 'asc')
  );

  assert.deepEqual(
    sorted.map((p) => p.id),
    [2, 3, 4, 1, 5] // Taipei fresh -> London soon -> Tokyo later -> Spurs delayed -> Unknown
  );

  // Date+time formatting rules
  const taipeiLabel = fmtFeedSettlementTime(taipeiFresh.settlement, nowMs, ru, 'ru-RU', 'Asia/Tomsk');
  const spursLabel = fmtFeedSettlementTime(spursDelayed.settlement, nowMs, ru, 'ru-RU', 'Asia/Tomsk');
  const tokyoLabel = fmtFeedSettlementTime(tokyoLater.settlement, nowMs, ru, 'ru-RU', 'Asia/Tomsk');

  assert.equal(taipeiLabel, '~00:59');
  assert.match(spursLabel, /12.*~08:00/); // explicit date + time, NEVER bare ~08:00
  assert.match(tokyoLabel, /14.*~23:59/); // >24h away -> explicit date + time

  // Yesterday delayed item shows "вчера ~08:00"
  const nextDayNowMs = Date.parse('2026-12-13T16:31:35Z');
  const spursYesterdayLabel = fmtFeedSettlementTime(
    spursDelayed.settlement,
    nextDayNowMs,
    ru,
    'ru-RU',
    'Asia/Tomsk'
  );
  assert.equal(spursYesterdayLabel, 'вчера ~08:00');
});

test('resolveClosedPositions resolves actual loss/win/manual payout, PnL, ROI, and totals', () => {
  const weatherClosed: PositionItem[] = [
    {
      id: 7,
      bot_id: 'poly_weather',
      bot_name: 'Погода v2',
      bot_color: '#10b981',
      condition_id: '0xchi',
      city: 'Chicago',
      bucket_label: '42-43°F',
      market_label: 'Chicago · 42-43°F',
      outcome: 'NO',
      side: 'NO',
      token_id: 'tok_chi',
      shares: 161.2509,
      cost_usd: 55.46,
      status: 'CLOSED',
      closed_at: '2026-12-12T09:04:23+00:00',
      win_potential: { cost_usd: 55.46, payout_usd: 161.25, net_profit_usd: 105.79, roi_pct: 190.7 },
    },
    {
      id: 2,
      bot_id: 'poly_weather',
      bot_name: 'Погода v2',
      bot_color: '#10b981',
      condition_id: '0xsf',
      city: 'San Francisco',
      bucket_label: '56-57°F',
      market_label: 'San Francisco · 56-57°F',
      outcome: 'NO',
      side: 'NO',
      token_id: 'tok_sf',
      shares: 187.6543,
      cost_usd: 53.2,
      status: 'CLOSED',
      closed_at: '2026-12-12T09:49:29+00:00',
      win_potential: { cost_usd: 53.2, payout_usd: 187.65, net_profit_usd: 134.45, roi_pct: 252.7 },
    },
  ];

  const weatherLogs = [
    {
      id: 1909,
      action: 'RESOLVE',
      city: 'Chicago',
      bucket_label: '42-43°F',
      side: 'NO',
      size_usd: 0.0,
      shares: 161.2509,
      pnl_usd: -55.46,
      timestamp: '2026-12-12T09:04:23+00:00',
    },
    {
      id: 2000,
      action: 'RESOLVE',
      city: 'San Francisco',
      bucket_label: '56-57°F',
      side: 'NO',
      size_usd: 187.6543,
      shares: 187.6543,
      pnl_usd: 134.4543,
      timestamp: '2026-12-12T09:49:29+00:00',
    },
  ];

  const res = resolveClosedPositions(weatherClosed, weatherLogs);
  const chi = res.rows.find((r) => r.position.city === 'Chicago')!;
  const sf = res.rows.find((r) => r.position.city === 'San Francisco')!;

  assert.equal(chi.kind, 'loss');
  assert.equal(chi.payoutUsd, 0);
  assert.equal(chi.realizedPnlUsd, -55.46);
  assert.equal(chi.roiPct, -100);

  assert.equal(sf.kind, 'win');
  assert.equal(sf.payoutUsd, 187.65);
  assert.equal(sf.realizedPnlUsd, 134.45);
  assert.equal(sf.roiPct, 252.7);

  assert.equal(res.totals.totalCostUsd, 108.66);
  assert.equal(res.totals.totalPayoutUsd, 187.65);
  assert.equal(res.totals.totalRealizedPnlUsd, 78.99);

  // Manual close (poly_news style with direct pnl_usd + CLOSED_MANUAL)
  const newsManual: PositionItem[] = [
    {
      id: 1,
      bot_id: 'poly_news',
      bot_name: 'Снайпер новостей',
      bot_color: '#8b5cf6',
      condition_id: '0xtsla',
      market_label: 'Tesla and SpaceX merger by 2027?',
      outcome: 'NO',
      token_id: 'tok_tsla',
      shares: 155.9454,
      cost_usd: 60.0,
      exit_price: 0.37,
      pnl_usd: -2.3002,
      status: 'CLOSED_MANUAL',
      closed_at: '2026-12-12T16:11:33+00:00',
      win_potential: { cost_usd: 60.0, payout_usd: 155.95, net_profit_usd: 95.95, roi_pct: 159.9 },
    },
  ];
  const newsRes = resolveClosedPositions(newsManual);
  assert.equal(newsRes.rows[0].kind, 'manual');
  assert.equal(newsRes.rows[0].payoutUsd, 57.7);
  assert.equal(newsRes.rows[0].realizedPnlUsd, -2.3);
  assert.equal(newsRes.rows[0].roiPct, -3.8);
});

test('Strategy financial metrics compute turnover, bankroll multiplier, yield ROI, win rate, and max drawdown', () => {
  const bot: BotData = {
    id: 'poly_weather',
    name: 'Погода v2',
    subtitle: 'Weather Quant',
    module_type: 'poly_weather',
    container_name: 'sim_poly_weather',
    accent_color: '#10b981',
    icon: 'cloud-sun',
    state: { is_active: true, pause_reason: '', updated_at: '2026-12-12T16:00:00Z' },
    metrics: {
      initial_balance_usd: 2000,
      cash_usd: 1700,
      open_cost_usd: 400,
      open_mtm_value_usd: 460,
      realized_equity_usd: 2100,
      mtm_equity_usd: 2160,
      realized_pnl_usd: 100,
      unrealized_pnl_usd: 60,
      unrealized_pnl_pct: 15,
      fees_usd: 0,
      open_positions_count: 2,
      closed_positions_count: 3,
      win_potential: { cost_usd: 400, payout_usd: 900, net_profit_usd: 500, roi_pct: 125 },
    },
    open_positions: [
      {
        id: 10,
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        condition_id: '0xo1',
        market_label: 'London · 10°C',
        outcome: 'NO',
        token_id: 'to1',
        shares: 450,
        cost_usd: 200,
        status: 'OPEN',
        win_potential: { cost_usd: 200, payout_usd: 450, net_profit_usd: 250, roi_pct: 125 },
      },
      {
        id: 11,
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        condition_id: '0xo2',
        market_label: 'Paris · 12°C',
        outcome: 'NO',
        token_id: 'to2',
        shares: 450,
        cost_usd: 200,
        status: 'OPEN',
        win_potential: { cost_usd: 200, payout_usd: 450, net_profit_usd: 250, roi_pct: 125 },
      },
    ],
    closed_positions: [
      {
        id: 1,
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        condition_id: '0xc1',
        market_label: 'Win 1',
        outcome: 'NO',
        token_id: 'tc1',
        shares: 180,
        cost_usd: 100,
        pnl_usd: 80,
        status: 'CLOSED',
        closed_at: '2026-12-12T08:00:00Z',
        win_potential: { cost_usd: 100, payout_usd: 180, net_profit_usd: 80, roi_pct: 80 },
      },
      {
        id: 2,
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        condition_id: '0xc2',
        market_label: 'Loss 1',
        outcome: 'NO',
        token_id: 'tc2',
        shares: 150,
        cost_usd: 100,
        pnl_usd: -100,
        status: 'CLOSED',
        closed_at: '2026-12-12T09:00:00Z',
        win_potential: { cost_usd: 100, payout_usd: 150, net_profit_usd: 50, roi_pct: 50 },
      },
      {
        id: 3,
        bot_id: 'poly_weather',
        bot_name: 'Погода v2',
        bot_color: '#10b981',
        condition_id: '0xc3',
        market_label: 'Win 2',
        outcome: 'NO',
        token_id: 'tc3',
        shares: 220,
        cost_usd: 100,
        pnl_usd: 120,
        status: 'CLOSED',
        closed_at: '2026-12-12T10:00:00Z',
        win_potential: { cost_usd: 100, payout_usd: 220, net_profit_usd: 120, roi_pct: 120 },
      },
    ],
    details: {},
  };

  const fin = computeStrategyFinancialMetrics(bot);
  assert.equal(fin.closedTurnoverUsd, 300);
  assert.equal(fin.openTurnoverUsd, 400);
  assert.equal(fin.totalTurnoverUsd, 700);
  assert.equal(fin.bankrollMultiplier, 0.35);
  assert.equal(fin.totalDealsCount, 5);
  assert.equal(fin.realizedPnlUsd, 100);
  assert.equal(fin.turnoverYieldPct, 33.3);
  assert.equal(fin.winsCount, 2);
  assert.equal(fin.lossesCount, 1);
  assert.equal(fin.winRatePct, 66.7);
  assert.equal(fin.avgStakeUsd, 140);
  assert.equal(fin.avgWinUsd, 100);
  assert.equal(fin.avgLossUsd, -100);
  // Peak after Win 1 = $2,080; after Loss 1 = $1,980 => DD = $100 (4.8%)
  assert.equal(fin.maxDrawdownUsd, 100);
  assert.equal(fin.maxDrawdownPct, 4.8);
});

test('Human action labels and note sanitization hide raw debug codes', () => {
  assert.equal(humanActionLabel('BUY', ru), 'Покупка');
  assert.equal(humanActionLabel('RESOLVE', ru), 'Расчёт биржи');
  assert.equal(humanActionLabel('TAKE_PROFIT', ru), 'Фиксация прибыли');
  assert.equal(humanActionLabel('SKIP_SPREAD', ru), 'Широкий спред');
  assert.equal(humanActionLabel('SKIP_SUSPECT_EDGE', ru), 'Защита от аномалий');
  assert.equal(humanActionLabel('SKIP_HORIZON', ru), 'Долгий срок (>30д)');
  assert.equal(humanActionLabel('SKIP_OPPOSITE_SIDE', ru), 'Встречная ставка');
  assert.equal(humanActionLabel('SKIP_OPPOSITE_SIDE', en), 'Opposite Side Blocked');
  assert.equal(humanActionLabel('SKIP_SKEPTIC', en), 'Rejected by AI Skeptic');
  assert.ok(humanSkipDescription('SKIP_LIQUIDITY', ru).length > 15);
  const oppNote = humanizeEventNote(
    'SKIP_OPPOSITE_SIDE',
    'opposite_position_open (existing=Celtics, incoming=Spurs, pos_id=1)',
    0,
    ru
  );
  assert.ok(oppNote.summary.includes('противоположный исход'));
  assert.ok(oppNote.techDetails?.includes('opposite_position_open'));

  const buyRaw = humanizeEventNote(
    'BUY',
    'bias=+1.46;sig_eff=1.08;spr=0.030;depth3c=$420;levels=4',
    0,
    ru
  );
  assert.equal(buyRaw.summary, '');
  assert.ok(buyRaw.techDetails?.includes('bias=+1.46'));

  const winResolve = humanizeEventNote('RESOLVE', 'resolved_binary (WIN) settlement=1.00', 134.45, ru);
  assert.equal(winResolve.summary, 'Победа по расчёту биржи');
  assert.ok(winResolve.techDetails?.includes('resolved_binary'));

  const lossResolve = humanizeEventNote('RESOLVE', 'resolved_binary (LOSS) settlement=0.00', -55.46, ru);
  assert.equal(lossResolve.summary, 'Проигрыш по расчёту биржи');

  const manualSell = humanizeEventNote('SELL', 'manual_horizon_cleanup', -2.3, ru);
  assert.equal(manualSell.summary, 'Закрыто вручную (чистка долгосрочного рынка)');
  assert.equal(manualSell.techDetails, 'manual_horizon_cleanup');
});

test('Upcoming Settlements MTM summary reconciles to exact cent on All tab and updates dynamically on 24h and Settling tabs', () => {
  const nowMs = Date.parse('2026-12-12T17:00:00Z');
  const positions: PositionItem[] = [
    // Settling right now (awaiting_oracle), positive MTM
    {
      ...makePos(1, 'Singapore · 28°C', {
        phase: 'awaiting_oracle',
        source: 'weather_station_tz',
        market_end_utc: '2026-12-12T15:59:59Z',
        resolve_start_utc: '2026-12-12T17:59:59Z',
        resolve_end_utc: '2026-12-12T20:59:59Z',
      }),
      cost_usd: 50,
      mtm_value_usd: 68.4,
      unrealized_pnl_usd: 18.4,
      win_potential: { cost_usd: 50, payout_usd: 87, net_profit_usd: 37, roi_pct: 74 },
    },
    // Settling right now (awaiting_oracle), negative MTM
    {
      ...makePos(2, 'Manila · 30°C', {
        phase: 'awaiting_oracle',
        source: 'weather_station_tz',
        market_end_utc: '2026-12-12T15:59:59Z',
        resolve_start_utc: '2026-12-12T17:59:59Z',
        resolve_end_utc: '2026-12-12T20:59:59Z',
      }),
      cost_usd: 60,
      mtm_value_usd: 36.14,
      unrealized_pnl_usd: -23.86,
      win_potential: { cost_usd: 60, payout_usd: 120, net_profit_usd: 60, roi_pct: 100 },
    },
    // In progress within 24h (ends in 5h), derived from mtm_value - cost_usd fallback
    {
      ...makePos(3, 'London · 10°C', {
        phase: 'in_progress',
        source: 'weather_station_tz',
        market_end_utc: '2026-12-12T22:00:00Z',
        resolve_start_utc: '2026-12-13T00:00:00Z',
        resolve_end_utc: '2026-12-13T03:00:00Z',
      }),
      cost_usd: 40,
      mtm_value_usd: 52.15,
      unrealized_pnl_usd: undefined,
      win_potential: { cost_usd: 40, payout_usd: 90, net_profit_usd: 50, roi_pct: 125 },
    },
    // In progress BEYOND 24h (ends in 48h) — included in All, excluded from 24h & Settling
    {
      ...makePos(4, 'Miami · 78°F', {
        phase: 'in_progress',
        source: 'weather_station_tz',
        market_end_utc: '2026-12-14T17:00:00Z',
        resolve_start_utc: '2026-12-14T19:00:00Z',
        resolve_end_utc: '2026-12-14T22:00:00Z',
      }),
      cost_usd: 55,
      mtm_value_usd: 49.55,
      unrealized_pnl_usd: -5.45,
      win_potential: { cost_usd: 55, payout_usd: 135, net_profit_usd: 80, roi_pct: 145.5 },
    },
  ];

  const allSummary = computeSettlementFeedSummary(positions, 'all', nowMs);
  const sumAllCardsMtm = Number(
    positions.reduce((acc, p) => acc + getPositionMtmPnl(p), 0).toFixed(2)
  );
  // Exact-cent reconciliation: All tab MTM === sum of cards === Floating Result KPI
  assert.equal(allSummary.count, 4);
  assert.equal(allSummary.mtmPnlUsd, sumAllCardsMtm);
  assert.equal(allSummary.mtmPnlUsd, 1.24); // 18.40 - 23.86 + 12.15 - 5.45 = +1.24
  assert.equal(allSummary.winProfitUsd, 227); // 37 + 60 + 50 + 80

  // 24h tab excludes Miami (+48h)
  const summary24h = computeSettlementFeedSummary(positions, '24h', nowMs);
  assert.equal(summary24h.count, 3);
  assert.equal(filterPositionsByFeedTab(positions, '24h', nowMs).length, 3);
  assert.equal(summary24h.mtmPnlUsd, 6.69); // 18.40 - 23.86 + 12.15 = +6.69
  assert.equal(summary24h.winProfitUsd, 147); // 37 + 60 + 50

  // Settling tab includes ONLY Singapore + Manila (awaiting_oracle)
  const summarySettling = computeSettlementFeedSummary(positions, 'settling', nowMs);
  assert.equal(summarySettling.count, 2);
  assert.equal(filterPositionsByFeedTab(positions, 'settling', nowMs).length, 2);
  assert.equal(summarySettling.mtmPnlUsd, -5.46); // 18.40 - 23.86 = -5.46
  assert.equal(summarySettling.winProfitUsd, 97); // 37 + 60

  // Summary strip is rendered ONLY on the Settling tab (hidden on All and 24h)
  assert.equal(shouldShowFeedSummary('all'), false);
  assert.equal(shouldShowFeedSummary('24h'), false);
  assert.equal(shouldShowFeedSummary('settling'), true);
});

test('In-progress deals sort strictly by displayed countdown (market_end_utc), not weather +2h oracle offset', () => {
  const nowMs = Date.parse('2026-12-12T17:35:00Z'); // 00:35 Tomsk
  // Moscow weather market ends in 3h 25m (market_end_utc = 20:59:59Z), oracle window starts +2h later (22:59:59Z)
  const moscowWeather = makePos(10, 'Moscow · -5°C', {
    phase: 'in_progress',
    source: 'weather_station_tz',
    market_end_utc: '2026-12-12T20:59:59Z',
    resolve_start_utc: '2026-12-12T22:59:59Z',
    resolve_end_utc: '2026-12-13T01:59:59Z',
  });
  // NBA game ends in 4h 25m (market_end_utc = 22:00:00Z), resolve_start_utc equals market_end_utc (22:00:00Z)
  const bucksGame = makePos(11, 'Bucks vs. Grizzlies', {
    phase: 'in_progress',
    source: 'gamma_end_date',
    market_end_utc: '2026-12-12T22:00:00Z',
    resolve_start_utc: '2026-12-12T22:00:00Z',
    resolve_end_utc: '2026-12-13T00:00:00Z',
  });
  // London weather market ends in 6h 25m
  const londonWeather = makePos(12, 'London · 10°C', {
    phase: 'in_progress',
    source: 'weather_station_tz',
    market_end_utc: '2026-12-12T23:59:59Z',
    resolve_start_utc: '2026-12-13T01:59:59Z',
    resolve_end_utc: '2026-12-13T04:59:59Z',
  });

  const sorted = [londonWeather, bucksGame, moscowWeather].sort((a, b) =>
    comparePositionsBySettlement(a, b, nowMs, 'asc')
  );

  // Must strictly follow countdown order: 3h 25m (Moscow) -> 4h 25m (Bucks) -> 6h 25m (London)
  assert.deepEqual(
    sorted.map((p) => p.id),
    [10, 11, 12]
  );
});

test('SKIP_WHALE_CAP maps to localized human labels and humanizes raw whale_open_cap notes', () => {
  assert.equal(humanActionLabel('SKIP_WHALE_CAP', ru), 'Лимит позиций кита');
  assert.equal(humanActionLabel('SKIP_WHALE_CAP', en), 'Whale Position Cap');
  assert.equal(humanActionLabel('SKIP_WHALE_CAP', fr), 'Limite par baleine');
  assert.equal(humanActionLabel('SKIP_WHALE_CAP', vi), 'Giới hạn vị thế cá voi');

  const h = humanizeEventNote('SKIP_WHALE_CAP', 'whale_open_cap (5 >= 5)', null, ru);
  assert.equal(h.summary, humanSkipDescription('SKIP_WHALE_CAP', ru));
  assert.equal(h.techDetails, 'whale_open_cap (5 >= 5)');
});

test('Crypto Options SKIP_* labels & 4-language strategy names resolve cleanly', () => {
  assert.equal(ru.strategies.poly_crypto.name, 'Крипто-опционы');
  assert.equal(en.strategies.poly_crypto.name, 'Crypto Options');
  assert.equal(fr.strategies.poly_crypto.name, 'Options Crypto');
  assert.equal(vi.strategies.poly_crypto.name, 'Quyền chọn Crypto');

  assert.equal(humanActionLabel('SKIP_SHORT_TERM', ru), 'Сверхкороткий рынок');
  assert.equal(humanActionLabel('SKIP_ASSET_CAP', ru), 'Лимит по монете');
  assert.equal(humanActionLabel('SKIP_IV_UNAVAILABLE', ru), 'Нет опционной IV');
  assert.equal(humanActionLabel('SKIP_PARSE', ru), 'Неясное условие');
  assert.equal(humanActionLabel('SKIP_ALREADY_TOUCHED', ru), 'Барьер уже пробит');
  assert.equal(humanActionLabel('SKIP_FEED_DIVERGENCE', ru), 'Расхождение цен бирж');

  const hDiv = humanizeEventNote(
    'SKIP_FEED_DIVERGENCE',
    'feed_divergence=0.812% > 0.60% (deribit=48100, binance=47710)',
    null,
    ru
  );
  assert.equal(hDiv.summary, humanSkipDescription('SKIP_FEED_DIVERGENCE', ru));
  assert.ok(hDiv.techDetails?.includes('feed_divergence'));
});

test('Server-enriched closed positions survive 500 SKIP_WHALE_CAP rows and zero-cost SELLs', () => {
  const closedPositions: PositionItem[] = [
    {
      id: 1,
      bot_id: 'poly_copy',
      bot_name: 'Копитрейдер',
      bot_color: '#38bdf8',
      condition_id: '0xc1',
      market_label: 'Spurs vs. Celtics',
      outcome: 'Celtics',
      token_id: 'tok_celtics',
      shares: 263.3333,
      entry_vwap: 0.45,
      cost_usd: 120.0,
      entry_cost_usd: 120.0,
      payout_usd: 263.33,
      realized_pnl_usd: 143.33,
      roi_pct: 119.4,
      close_status: 'win',
      status: 'CLOSED',
      opened_at: '2026-12-11T22:26:51Z',
      closed_at: '2026-12-13T04:57:43Z',
      win_potential: { payout_usd: 263.33, net_profit_usd: 143.33, roi_pct: 119.4 },
    },
    {
      id: 8,
      bot_id: 'poly_copy',
      bot_name: 'Копитрейдер',
      bot_color: '#38bdf8',
      condition_id: '0xc_g2',
      market_label: 'G2 vs THE ONE (BO3)',
      outcome: 'G2',
      token_id: 'tok_g2',
      shares: 0,
      entry_vwap: 0.42,
      cost_usd: 0,
      entry_cost_usd: 60.0,
      payout_usd: 92.38,
      realized_pnl_usd: 32.38,
      roi_pct: 54.0,
      close_status: 'sold_profit',
      status: 'CLOSED',
      opened_at: '2026-12-13T07:37:54Z',
      closed_at: '2026-12-13T08:28:56Z',
      win_potential: { payout_usd: 0, net_profit_usd: 0, roi_pct: 0 },
    },
    {
      id: 9,
      bot_id: 'poly_copy',
      bot_name: 'Копитрейдер',
      bot_color: '#38bdf8',
      condition_id: '0xc_g2',
      market_label: 'G2 vs THE ONE (BO3)',
      outcome: 'G2',
      token_id: 'tok_g2',
      shares: 0,
      entry_vwap: 0.56,
      cost_usd: 0,
      entry_cost_usd: 60.0,
      payout_usd: 42.23,
      realized_pnl_usd: -17.77,
      roi_pct: -29.6,
      close_status: 'sold_loss',
      status: 'CLOSED',
      opened_at: '2026-12-13T08:42:45Z',
      closed_at: '2026-12-13T09:07:58Z',
      win_potential: { payout_usd: 0, net_profit_usd: 0, roi_pct: 0 },
    },
  ];

  // Even if client trades_log only holds 500 SKIP_WHALE_CAP rows, server fields remain intact
  const noisyLogs = Array.from({ length: 500 }, (_, i) => ({
    id: 1000 + i,
    action: 'SKIP_WHALE_CAP',
    timestamp: '2026-12-13T10:00:00Z',
    token_id: `tok_skip_${i}`,
    pnl_usd: 0,
  }));

  const resolved = resolveClosedPositions(closedPositions, noisyLogs);
  assert.equal(resolved.totals.resolvedCount, 3);
  assert.equal(resolved.totals.totalCostUsd, 240);
  assert.equal(resolved.totals.totalPayoutUsd, 397.94);
  assert.equal(resolved.totals.totalRealizedPnlUsd, 157.94);

  const byId = new Map(resolved.rows.map((r) => [r.position.id, r]));
  assert.equal(byId.get(1)?.kind, 'win');
  assert.equal(byId.get(8)?.kind, 'sold_profit');
  assert.equal(byId.get(8)?.costUsd, 60);
  assert.equal(byId.get(9)?.kind, 'sold_loss');
  assert.equal(byId.get(9)?.costUsd, 60);

  const botStub = {
    id: 'poly_copy',
    name: 'Копитрейдер',
    subtitle: '',
    strategy_type: 'Copy Trading',
    module_type: 'poly_copy',
    icon: 'users',
    accent_color: '#38bdf8',
    db_path: '',
    db_size_bytes: 0,
    container_name: 'sim_poly_copy',
    container: {},
    state: {
      initial_balance_usd: 2000,
      cash_usd: 2157.94,
      peak_equity_usd: 2175.71,
      daily_start_equity_usd: 2000,
      is_active: true,
      pause_reason: null,
      updated_at: null,
    },
    metrics: {
      initial_balance_usd: 2000,
      cash_usd: 2157.94,
      open_positions_count: 0,
      open_cost_usd: 0,
      open_mtm_value_usd: 0,
      realized_equity_usd: 2157.94,
      mtm_equity_usd: 2157.94,
      realized_pnl_usd: 157.94,
      realized_pnl_pct: 7.9,
      unrealized_pnl_usd: 0,
      unrealized_pnl_pct: 0,
      win_potential: { payout_usd: 0, net_profit_usd: 0, roi_pct: 0 },
    },
    sparkline: [],
    action_counts: {},
    daily_stats: [],
    open_positions: [],
    closed_positions: closedPositions,
    details: { trades_log: noisyLogs },
  } as BotData;

  const fin = computeStrategyFinancialMetrics(botStub);
  assert.equal(fin.closedTurnoverUsd, 240);
  assert.equal(fin.winsCount, 2); // 1 RESOLVE win + 1 sold_profit
  assert.equal(fin.lossesCount, 1); // 1 sold_loss
  assert.equal(fin.winRatePct, 66.7);
  assert.equal(fin.avgWinUsd, 87.86); // (143.33 + 32.38) / 2
  assert.equal(fin.avgLossUsd, -17.77);
  assert.equal(fin.maxDrawdownUsd, 17.77);
});

test('Sports Value 4-language names and SKIP_CROSS_BOT_OPPOSITE / sports skip labels resolve cleanly', () => {
  assert.equal(ru.strategies.poly_sport.name, 'Спорт-Value');
  assert.equal(en.strategies.poly_sport.name, 'Sports Value');
  assert.equal(fr.strategies.poly_sport.name, 'Paris Value');
  assert.equal(vi.strategies.poly_sport.name, 'Thể thao Value');

  assert.equal(humanActionLabel('SKIP_LIVE_MATCH', ru), 'Матч уже идёт');
  assert.equal(humanActionLabel('SKIP_MATCH_AMBIGUOUS', ru), 'Неясный матч');
  assert.equal(humanActionLabel('SKIP_HIGH_VIG', ru), 'Высокая маржа линии');
  assert.equal(humanActionLabel('SKIP_CROSS_BOT_OPPOSITE', ru), 'Встречная ставка бота');
  assert.equal(humanActionLabel('SKIP_CROSS_BOT_OPPOSITE', en), 'Cross-bot opposite');
  assert.equal(humanActionLabel('SKIP_CROSS_BOT_OPPOSITE', fr), 'Pari opposé (bot)');
  assert.equal(humanActionLabel('SKIP_CROSS_BOT_OPPOSITE', vi), 'Cược ngược bot');

  const hCross = humanizeEventNote(
    'SKIP_CROSS_BOT_OPPOSITE',
    'cross_bot_opposite (poly_copy: pos_id=14, existing_outcome=Nets)',
    null,
    ru
  );
  assert.equal(hCross.summary, humanSkipDescription('SKIP_CROSS_BOT_OPPOSITE', ru));
  assert.ok(hCross.techDetails?.includes('cross_bot_opposite'));
});

test('fmtCompactSignedUsd shows 2 decimals below $10 (never +$0 on small Live stakes) and integer at >= $10', () => {
  assert.equal(fmtCompactSignedUsd(0.48), '+$0.48');
  assert.equal(fmtCompactSignedUsd(1.65), '+$1.65');
  assert.equal(fmtCompactSignedUsd(9.99), '+$9.99');
  assert.equal(fmtCompactSignedUsd(10.0), '+$10');
  assert.equal(fmtCompactSignedUsd(37.4), '+$37');
  assert.equal(fmtCompactSignedUsd(-0.45), '-$0.45');
  assert.equal(fmtCompactSignedUsd(0), '+$0.00');
});

test('Today window aligns strictly to 00:00 Asia/Tomsk (UTC+7) boundary for both portfolio and single bot', () => {
  // 2026-12-14 13:30:00Z == 2026-12-14 20:30:00+07:00 Tomsk
  // 00:00:00 Tomsk today == 2026-12-13 17:00:00Z
  assert.equal(
    new Date(getTzDayStartMs('2026-12-14', 'Asia/Tomsk')).toISOString(),
    '2026-12-13T17:00:00.000Z'
  );

  const collectedAt = '2026-12-14T13:30:00Z';
  const bot: BotData = {
    id: 'poly_copy',
    env: 'paper',
    name: 'Копитрейдер',
    subtitle: '',
    strategy_type: 'Copy Trading',
    module_type: 'poly_copy',
    icon: 'users',
    accent_color: '#38bdf8',
    db_path: '',
    db_size_bytes: 0,
    container_name: 'sim_poly_copy',
    container: {},
    state: {
      initial_balance_usd: 2000,
      cash_usd: 2024.25,
      peak_equity_usd: 2051.7,
      daily_start_equity_usd: 2040,
      is_active: true,
      pause_reason: null,
      updated_at: collectedAt,
    },
    metrics: {
      initial_balance_usd: 2000,
      cash_usd: 2024.25,
      open_positions_count: 1,
      open_cost_usd: 25,
      open_mtm_value_usd: 27.45,
      realized_equity_usd: 2049.25,
      mtm_equity_usd: 2051.7,
      realized_pnl_usd: 49.25,
      realized_pnl_pct: 2.46,
      unrealized_pnl_usd: 2.45,
      unrealized_pnl_pct: 9.8,
      win_potential: { payout_usd: 50, net_profit_usd: 25, roi_pct: 100 },
    },
    sparkline: [],
    action_counts: {},
    daily_stats: [],
    open_positions: [
      {
        id: 201,
        bot_id: 'poly_copy',
        bot_name: 'Копитрейдер',
        bot_color: '#38bdf8',
        market_label: 'Open Market',
        outcome: 'YES',
        token_id: 'tok_open',
        shares: 50,
        entry_vwap: 0.5,
        cost_usd: 25,
        unrealized_pnl_usd: 2.45,
        status: 'OPEN',
        opened_at: '2026-12-14T10:00:00Z',
        closed_at: null,
        win_potential: { payout_usd: 50, net_profit_usd: 25, roi_pct: 100 },
      },
    ],
    closed_positions: [
      {
        id: 101,
        bot_id: 'poly_copy',
        bot_name: 'Копитрейдер',
        bot_color: '#38bdf8',
        market_label: 'Yesterday 23:55 Tomsk',
        outcome: 'YES',
        token_id: 'tok_y',
        shares: 100,
        entry_vwap: 0.6,
        cost_usd: 60,
        entry_cost_usd: 60,
        payout_usd: 100,
        realized_pnl_usd: 40,
        status: 'CLOSED',
        opened_at: '2026-12-13T15:00:00Z',
        closed_at: '2026-12-13T16:55:00Z', // 23:55 Tomsk yesterday -> BEFORE today, INSIDE 24h!
        win_potential: { payout_usd: 100, net_profit_usd: 40, roi_pct: 66.7 },
      },
      {
        id: 102,
        bot_id: 'poly_copy',
        bot_name: 'Копитрейдер',
        bot_color: '#38bdf8',
        market_label: 'Today 00:05 Tomsk',
        outcome: 'YES',
        token_id: 'tok_t1',
        shares: 32.5,
        entry_vwap: 0.615,
        cost_usd: 20,
        entry_cost_usd: 20,
        payout_usd: 32.5,
        realized_pnl_usd: 12.5,
        status: 'CLOSED',
        opened_at: '2026-12-13T17:01:00Z',
        closed_at: '2026-12-13T17:05:00Z', // 00:05 Tomsk today -> INSIDE today & 24h!
        win_potential: { payout_usd: 32.5, net_profit_usd: 12.5, roi_pct: 62.5 },
      },
      {
        id: 103,
        bot_id: 'poly_copy',
        bot_name: 'Копитрейдер',
        bot_color: '#38bdf8',
        market_label: 'Today 15:00 Tomsk',
        outcome: 'NO',
        token_id: 'tok_t2',
        shares: 25,
        entry_vwap: 0.6,
        cost_usd: 15,
        entry_cost_usd: 15,
        payout_usd: 11.75,
        realized_pnl_usd: -3.25,
        status: 'CLOSED',
        opened_at: '2026-12-14T06:00:00Z',
        closed_at: '2026-12-14T08:00:00Z', // 15:00 Tomsk today -> INSIDE today & 24h!
        win_potential: { payout_usd: 25, net_profit_usd: 10, roi_pct: 66.7 },
      },
    ],
    details: {
      trades_log: [
        { id: 1, timestamp: '2026-12-13T15:00:00Z', action: 'BUY', market_question: 'Yesterday', size_usd: 60, fee_usd: 0, pnl_usd: 0 },
        { id: 2, timestamp: '2026-12-13T16:55:00Z', action: 'RESOLVE', market_question: 'Yesterday', size_usd: 100, fee_usd: 0, pnl_usd: 40 },
        { id: 3, timestamp: '2026-12-13T17:01:00Z', action: 'BUY', market_question: 'Today Win', size_usd: 20, fee_usd: 0, pnl_usd: 0 },
        { id: 4, timestamp: '2026-12-13T17:05:00Z', action: 'RESOLVE', market_question: 'Today Win', size_usd: 32.5, fee_usd: 0, pnl_usd: 12.5 },
        { id: 5, timestamp: '2026-12-14T06:00:00Z', action: 'BUY', market_question: 'Today Loss', size_usd: 15, fee_usd: 0, pnl_usd: 0 },
        { id: 6, timestamp: '2026-12-14T08:00:00Z', action: 'SELL', market_question: 'Today Loss', size_usd: 11.75, fee_usd: 0, pnl_usd: -3.25 },
        { id: 7, timestamp: '2026-12-14T10:00:00Z', action: 'BUY', market_question: 'Open', size_usd: 25, fee_usd: 0, pnl_usd: 0 },
      ],
    },
  };

  // Foreign bot event in fallbackEvents must NEVER leak into poly_copy
  const foreignEvents = [
    {
      id: 'foreign:99',
      bot_id: 'live_poly_copy',
      bot_name: 'Копитрейдер [Live]',
      bot_color: '#0ea5e9',
      timestamp: '2026-12-14T11:00:00Z',
      action: 'RESOLVE',
      title: 'Live Leak',
      subtitle: '',
      side: 'YES',
      price: 1,
      size_usd: 999,
      pnl_usd: 500,
      note: '',
    },
  ];

  const labels = { start: 'Старт', now: 'Сейчас' };
  const wToday = buildBotProfitWindow(bot, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', 'today', foreignEvents);
  const w24h = buildBotProfitWindow(bot, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', '24h', foreignEvents);
  const w7d = buildBotProfitWindow(bot, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', '7d', foreignEvents);
  const w30d = buildBotProfitWindow(bot, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', '30d', foreignEvents);
  const wAll = buildBotProfitWindow(bot, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', 'all', foreignEvents);

  // Strict 00:00 Asia/Tomsk boundary: excludes +$40 from 23:55 yesterday, includes +$12.50 - $3.25 = +$9.25
  assert.equal(wToday.hasActivity, true);
  assert.equal(wToday.baselineRealizedPnl, 40);
  assert.equal(wToday.periodRealizedDeltaUsd, 9.25);
  assert.equal(wToday.periodMtmDeltaUsd, 11.7);
  assert.equal(wToday.points[0].label, '00:00');
  assert.equal(wToday.points[0].realizedPnl, 0);
  assert.equal(wToday.points[wToday.points.length - 1].label, 'Сейчас');
  assert.equal(wToday.points[wToday.points.length - 1].mtmPnl, 11.7);

  // 24h includes yesterday's 23:55 Tomsk trade (20h35m ago)
  assert.equal(w24h.baselineRealizedPnl, 0);
  assert.equal(w24h.periodRealizedDeltaUsd, 49.25);
  assert.equal(w24h.periodMtmDeltaUsd, 51.7);

  // 7d & 30d lengths and 'all' start/end
  assert.equal(w7d.points.length, 7);
  assert.equal(w30d.points.length, 30);
  assert.equal(wAll.points[0].label, 'Старт');
  assert.equal(wAll.points[wAll.points.length - 1].label, 'Сейчас');
  assert.equal(wAll.periodRealizedDeltaUsd, 49.25);

  // Deals mode activity + turnover / payouts / W-L summary strictly per period
  const actToday = summarizeActivitySeries(
    buildBotActivitySeries(bot, collectedAt, 'ru-RU', 'Asia/Tomsk', 'today', foreignEvents)
  );
  assert.equal(actToday.buys, 3);
  assert.equal(actToday.closes, 2);
  assert.equal(actToday.wins, 1);
  assert.equal(actToday.losses, 1);
  assert.equal(actToday.turnoverUsd, 60);
  assert.equal(actToday.payoutUsd, 44.25);

  const act24h = summarizeActivitySeries(
    buildBotActivitySeries(bot, collectedAt, 'ru-RU', 'Asia/Tomsk', '24h', foreignEvents)
  );
  assert.equal(act24h.buys, 4);
  assert.equal(act24h.closes, 3);
  assert.equal(act24h.wins, 2);
  assert.equal(act24h.losses, 1);
  assert.equal(act24h.turnoverUsd, 120);
  assert.equal(act24h.payoutUsd, 144.25);

  // Portfolio-level 'today' uses the exact same midnight Tomsk logic
  const portSnap = makeSnapshot({
    collected_at: collectedAt,
    summary: {
      ...makeSnapshot().summary,
      initial_balance_usd: 2000,
      realized_pnl_usd: 49.25,
      mtm_equity_usd: 2051.7,
      unrealized_pnl_usd: 2.45,
    },
    bots: [bot],
    events: [],
  });
  const portToday = buildPortfolioProfitWindow(portSnap, labels, 'ru-RU', 'Asia/Tomsk', 'today');
  assert.equal(portToday.periodRealizedDeltaUsd, 9.25);
  assert.equal(portToday.periodMtmDeltaUsd, 11.7);
  assert.equal(portToday.points[0].label, '00:00');
  const portTodayAct = summarizeActivitySeries(
    buildPeriodActivitySeries(portSnap, 'ru-RU', 'Asia/Tomsk', 'today')
  );
  assert.equal(portTodayAct.buys, 3);
  assert.equal(portTodayAct.closes, 2);
});

test('Live ($200) cent-precision Y-ticks & badges never round small deltas to +$0, and 0-trade bot renders clean flat $0', () => {
  // Small Live $200 range (+$2.45 / -$1.20)
  const scaleLive = computeNiceYTicks(-1.2, 2.45);
  assert.equal(scaleLive.decimals, 2);
  assert.ok(scaleLive.ticks.includes(0));
  assert.ok(scaleLive.step <= 1);
  assert.equal(formatChartYAxisTick(-1, scaleLive.decimals), '-$1.00');
  assert.equal(formatChartYAxisTick(0, scaleLive.decimals), '$0');
  assert.equal(formatChartYAxisTick(2, scaleLive.decimals), '$2.00');

  // Strictly negative Live MTM (e.g. -$0.75) gets cent ticks AND headroom above $0
  const scaleNegLive = computeNiceYTicks(-0.75, 0);
  assert.equal(scaleNegLive.decimals, 2);
  assert.ok(scaleNegLive.ticks.includes(0));
  assert.ok(scaleNegLive.domain[1] > 0);
  assert.ok(scaleNegLive.domain[0] < -0.75);

  // Right-edge badge formatting: exact cents for small Live amounts, compact for large Paper
  assert.equal(formatChartBadgeUsd(2.45, 5), '+$2.45');
  assert.equal(formatChartBadgeUsd(-1.2, 5), '-$1.20');
  assert.equal(formatChartBadgeUsd(-0.75, 2), '-$0.75');
  assert.equal(formatChartBadgeUsd(0.08, 2), '+$0.08');
  assert.equal(formatChartBadgeUsd(0, 10), '$0');
  assert.equal(formatChartBadgeUsd(875.56, 1000), '+$876');

  // Empty 0-trade strategy (Sports Value with skip-only daily_stats)
  const sportBot: BotData = {
    id: 'poly_sport',
    env: 'paper',
    name: 'Спорт-Value',
    subtitle: '',
    strategy_type: 'Sports Value',
    module_type: 'poly_sport',
    icon: 'trophy',
    accent_color: '#f59e0b',
    db_path: '',
    db_size_bytes: 0,
    container_name: 'sim_poly_sport',
    container: {},
    state: {
      initial_balance_usd: 2000,
      cash_usd: 2000,
      peak_equity_usd: 2000,
      daily_start_equity_usd: 2000,
      is_active: true,
      pause_reason: null,
      updated_at: '2026-12-14T13:30:00Z',
    },
    metrics: {
      initial_balance_usd: 2000,
      cash_usd: 2000,
      open_positions_count: 0,
      open_cost_usd: 0,
      open_mtm_value_usd: 0,
      realized_equity_usd: 2000,
      mtm_equity_usd: 2000,
      realized_pnl_usd: 0,
      realized_pnl_pct: 0,
      unrealized_pnl_usd: 0,
      unrealized_pnl_pct: 0,
      win_potential: { payout_usd: 0, net_profit_usd: 0, roi_pct: 0 },
    },
    sparkline: [],
    action_counts: { SKIP_HIGH_VIG: 180 },
    daily_stats: [
      { date: '2026-12-13', buys: 0, closes: 0, skips: 80, realized_pnl_usd: 0, buy_volume_usd: 0 },
      { date: '2026-12-14', buys: 0, closes: 0, skips: 100, realized_pnl_usd: 0, buy_volume_usd: 0 },
    ],
    open_positions: [],
    closed_positions: [],
    details: { trades_log: [] },
  };

  const flatScale = computeNiceYTicks(0, 0);
  assert.deepEqual(flatScale.domain, [-10, 10]);
  assert.deepEqual(flatScale.ticks, [-10, -5, 0, 5, 10]);

  for (const period of ['today', '24h', '7d', '30d', 'all'] as const) {
    const res = buildBotProfitWindow(
      sportBot,
      '2026-12-14T13:30:00Z',
      { start: 'Старт', now: 'Сейчас' },
      'ru-RU',
      'Asia/Tomsk',
      period
    );
    assert.equal(res.hasActivity, false);
    assert.equal(res.periodMtmDeltaUsd, 0);
    assert.equal(res.periodRealizedDeltaUsd, 0);
    assert.ok(res.points.length >= 2);
    assert.ok(res.points.every((pt) => pt.mtmPnl === 0 && pt.realizedPnl === 0));
  }

  // 4-language new keys exist
  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.overview.periodToday.length > 0);
    assert.ok(dict.overview.forPeriodToday.length > 0);
    assert.ok(dict.overview.strategyDynamics.length > 0);
    assert.ok(dict.overview.awaitingFirstDeals.length > 0);
  }
});

test('Same-day launched Live bot stays strictly $0 before first trade (never projects today daily_stats backward)', () => {
  const collectedAt = '2026-12-14T13:45:00Z'; // 20:45 Tomsk
  const liveBot: BotData = {
    id: 'live_poly_copy',
    env: 'live',
    name: 'Копитрейдер [Live]',
    subtitle: '',
    strategy_type: 'Copy Trading',
    module_type: 'poly_copy',
    icon: 'users',
    accent_color: '#0ea5e9',
    db_path: '',
    db_size_bytes: 0,
    container_name: 'live_poly_copy',
    container: {},
    state: {
      initial_balance_usd: 200,
      cash_usd: 190,
      peak_equity_usd: 200,
      daily_start_equity_usd: 200,
      is_active: true,
      pause_reason: null,
      updated_at: collectedAt,
    },
    metrics: {
      initial_balance_usd: 200,
      cash_usd: 190,
      open_positions_count: 1,
      open_cost_usd: 10,
      open_mtm_value_usd: 8.48,
      realized_equity_usd: 200,
      mtm_equity_usd: 198.48,
      realized_pnl_usd: 0,
      realized_pnl_pct: 0,
      unrealized_pnl_usd: -1.52,
      unrealized_pnl_pct: -15.2,
      win_potential: { payout_usd: 20, net_profit_usd: 10, roi_pct: 100 },
    },
    sparkline: [],
    action_counts: { BUY: 1 },
    daily_stats: [
      { date: '2026-12-14', buys: 1, closes: 0, skips: 5, realized_pnl_usd: 0, buy_volume_usd: 10 },
    ],
    analytics: {
      pnl_series: [
        {
          date: '2026-12-14',
          realized_pnl_usd: 0,
          mtm_pnl_usd: -1.52,
          portfolio_mtm_usd: 198.48,
          daily_realized_pnl_usd: 0,
          buys: 1,
          closes: 0,
          skips: 5,
          buy_volume_usd: 10,
        },
      ],
      daily_activity: [
        { date: '2026-12-14', buys: 1, closes: 0, skips: 5, realized_pnl_usd: 0, buy_volume_usd: 10 },
      ],
    },
    open_positions: [
      {
        id: 1,
        bot_id: 'live_poly_copy',
        bot_name: 'Копитрейдер [Live]',
        bot_color: '#0ea5e9',
        market_label: 'Live Trade 1',
        outcome: 'YES',
        token_id: 'tok1',
        shares: 20,
        entry_vwap: 0.5,
        cost_usd: 10,
        unrealized_pnl_usd: -1.52,
        status: 'OPEN',
        opened_at: '2026-12-14T10:21:17Z', // 17:21 Tomsk!
        closed_at: null,
        win_potential: { payout_usd: 20, net_profit_usd: 10, roi_pct: 100 },
      },
    ],
    closed_positions: [],
    details: {
      trades_log: [
        { id: 1, timestamp: '2026-12-14T10:21:17Z', action: 'BUY', market_question: 'Live Trade 1', size_usd: 10, fee_usd: 0.1, pnl_usd: 0 },
      ],
    },
  };

  const wToday = buildBotProfitWindow(
    liveBot,
    collectedAt,
    { start: 'Старт', now: 'Сейчас' },
    'ru-RU',
    'Asia/Tomsk',
    'today'
  );
  const w24h = buildBotProfitWindow(
    liveBot,
    collectedAt,
    { start: 'Старт', now: 'Сейчас' },
    'ru-RU',
    'Asia/Tomsk',
    '24h'
  );

  // Morning ticks before 17:21 Tomsk (00:00, 03:00, 06:00, 09:00, 12:00, 15:00) MUST have realized=$0 and mtm=null (no fake MTM before recording!)
  const morningPts = wToday.points.filter((p) => /^(00|03|06|09|12|15):00$/.test(p.label));
  assert.ok(morningPts.length >= 5);
  assert.ok(morningPts.every((p) => p.mtmPnl === null && p.hasMtmSnapshot === false && p.realizedPnl === 0));
  assert.equal(wToday.points[wToday.points.length - 1].mtmPnl, -1.52);
  assert.equal(wToday.points[wToday.points.length - 1].hasMtmSnapshot, true);

  // In 24h, ticks before 17:21 Tomsk (e.g. 08:45, 11:45, 14:45) MUST have realized=$0 and mtm=null
  const preLaunch24h = w24h.points.filter((p) => /^(08|11|14):/.test(p.label));
  assert.ok(preLaunch24h.length >= 2);
  assert.ok(preLaunch24h.every((p) => p.mtmPnl === null && p.hasMtmSnapshot === false && p.realizedPnl === 0));
  assert.equal(w24h.points[w24h.points.length - 1].mtmPnl, -1.52);
});

test('Honest MTM curve: null before first_mtm_ts (no linear smearing), exact sharp divergence after, all 5 periods & hybrid live scoping', () => {
  const collectedAt = '2026-12-16T07:00:00Z'; // 14:00 Tomsk (UTC+7)
  const firstMtmTs = '2026-12-16T05:30:00Z'; // 12:30 Tomsk

  const microLiveCopy: BotData = {
    id: 'live_poly_copy',
    env: 'live',
    execution_mode: 'MICRO_LIVE',
    name: 'Копитрейдер [Live]',
    subtitle: '',
    strategy_type: 'Copy Trading',
    module_type: 'poly_copy',
    icon: 'users',
    accent_color: '#0ea5e9',
    db_path: '',
    db_size_bytes: 0,
    container_name: 'live_poly_copy',
    container: {},
    state: {
      initial_balance_usd: 200,
      cash_usd: 195,
      peak_equity_usd: 213.5,
      daily_start_equity_usd: 200,
      is_active: true,
      pause_reason: null,
      updated_at: collectedAt,
    },
    metrics: {
      initial_balance_usd: 200,
      cash_usd: 195,
      open_positions_count: 1,
      open_cost_usd: 15,
      open_mtm_value_usd: 10.5,
      realized_equity_usd: 210,
      mtm_equity_usd: 205.5,
      realized_pnl_usd: 10,
      realized_pnl_pct: 5,
      unrealized_pnl_usd: -4.5,
      unrealized_pnl_pct: -30,
      win_potential: { payout_usd: 30, net_profit_usd: 15, roi_pct: 100 },
    },
    sparkline: [],
    action_counts: { BUY: 2, RESOLVE: 1 },
    daily_stats: [
      { date: '2026-12-16', buys: 2, closes: 1, wins: 1, losses: 0, skips: 0, realized_pnl_usd: 10, buy_volume_usd: 25 },
    ],
    analytics: {
      pnl_series: [],
      daily_activity: [],
      mtm_history: [
        { ts_utc: '2026-12-16T05:30:00Z', realized_pnl: 10, unrealized_mtm: 3.5, total_mtm_pnl: 13.5 },
        { ts_utc: '2026-12-16T05:40:00Z', realized_pnl: 10, unrealized_mtm: -7.25, total_mtm_pnl: 2.75 },
        { ts_utc: '2026-12-16T05:50:00Z', realized_pnl: 10, unrealized_mtm: -2.0, total_mtm_pnl: 8.0 },
      ],
    },
    open_positions: [
      {
        id: 10,
        bot_id: 'live_poly_copy',
        bot_name: 'Копитрейдер [Live]',
        bot_color: '#0ea5e9',
        market_label: 'XRP Up',
        outcome: 'YES',
        token_id: 'tok_xrp',
        shares: 30,
        entry_vwap: 0.5,
        cost_usd: 15,
        unrealized_pnl_usd: -4.5,
        status: 'OPEN',
        opened_at: '2026-12-16T04:30:00Z', // 11:30 Tomsk (before first_mtm_ts!)
        closed_at: null,
        win_potential: { payout_usd: 30, net_profit_usd: 15, roi_pct: 100 },
      },
    ],
    closed_positions: [
      {
        id: 1,
        bot_id: 'live_poly_copy',
        bot_name: 'Копитрейдер [Live]',
        bot_color: '#0ea5e9',
        market_label: 'BTC Up',
        outcome: 'YES',
        token_id: 'tok_btc',
        shares: 20,
        entry_vwap: 0.5,
        cost_usd: 10,
        entry_cost_usd: 10,
        payout_usd: 20,
        realized_pnl_usd: 10,
        status: 'CLOSED',
        opened_at: '2026-12-16T03:00:00Z',
        closed_at: '2026-12-16T04:00:00Z', // 11:00 Tomsk
        win_potential: { payout_usd: 20, net_profit_usd: 10, roi_pct: 100 },
      },
    ],
    details: {
      trades_log: [
        { id: 1, timestamp: '2026-12-16T03:00:00Z', action: 'BUY', market_question: 'BTC Up', size_usd: 10, fee_usd: 0, pnl_usd: 0 },
        { id: 2, timestamp: '2026-12-16T04:00:00Z', action: 'RESOLVE', market_question: 'BTC Up', size_usd: 20, fee_usd: 0, pnl_usd: 10 },
        { id: 3, timestamp: '2026-12-16T04:30:00Z', action: 'BUY', market_question: 'XRP Up', size_usd: 15, fee_usd: 0, pnl_usd: 0 },
      ],
    },
  };

  const dryRunWeather: BotData = {
    ...microLiveCopy,
    id: 'live_poly_weather',
    execution_mode: 'LIVE_DRY_RUN',
    name: 'Погода v2 [Live]',
    module_type: 'poly_weather',
    metrics: {
      ...microLiveCopy.metrics,
      realized_pnl_usd: 80,
      unrealized_pnl_usd: 20,
      realized_equity_usd: 280,
      mtm_equity_usd: 300,
    },
    analytics: {
      pnl_series: [],
      daily_activity: [],
      mtm_history: [
        { ts_utc: '2026-12-16T05:30:00Z', realized_pnl: 80, unrealized_mtm: 20, total_mtm_pnl: 100 },
      ],
    },
  };

  const labels = { start: 'Старт', now: 'Сейчас' };

  // 1. Intraday ('today', '24h', 'all'): strict null before first_mtm_ts, exact sharp divergence after
  for (const period of ['today', '24h', 'all'] as const) {
    const res = buildBotProfitWindow(microLiveCopy, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', period);
    const prePts = res.points.filter((p) => (p.timestampUtc || '') < firstMtmTs);
    assert.ok(prePts.length >= 2, `Expected pre-MTM points in ${period}`);
    assert.ok(
      prePts.every((p) => p.mtmPnl === null && p.unrealizedMtm === null && p.hasMtmSnapshot === false),
      `Expected strictly null MTM before first_mtm_ts in ${period}`
    );

    const byTs = new Map(res.points.map((p) => [p.timestampUtc, p]));
    // 11:00 Tomsk close has realized=+10 and mtm=null (no fake shift!)
    assert.equal(byTs.get('2026-12-16T04:00:00Z')?.realizedPnl, 10);
    assert.equal(byTs.get('2026-12-16T04:00:00Z')?.mtmPnl, null);

    // 12:30, 12:40 (sharp XRP drop!), 12:50 Tomsk match exact recorded snapshots
    assert.equal(byTs.get('2026-12-16T05:30:00Z')?.mtmPnl, 13.5);
    assert.equal(byTs.get('2026-12-16T05:30:00Z')?.unrealizedMtm, 3.5);
    assert.equal(byTs.get('2026-12-16T05:40:00Z')?.mtmPnl, 2.75);
    assert.equal(byTs.get('2026-12-16T05:40:00Z')?.unrealizedMtm, -7.25);
    assert.equal(byTs.get('2026-12-16T05:40:00Z')?.realizedPnl, 10);
    assert.equal(byTs.get('2026-12-16T05:50:00Z')?.mtmPnl, 8.0);

    // Final 'Сейчас' point
    const last = res.points[res.points.length - 1];
    assert.equal(last.label, 'Сейчас');
    assert.equal(last.realizedPnl, 10);
    assert.equal(last.mtmPnl, 5.5);
    assert.equal(last.unrealizedMtm, -4.5);
    assert.equal(last.hasMtmSnapshot, true);
  }

  // 2. Multi-day ('7d', '30d'): aggregate MTM snapshots per local day (last snapshot of day + live Now)
  const botWithMultiDayMtm: BotData = {
    ...microLiveCopy,
    analytics: {
      pnl_series: [],
      daily_activity: [],
      mtm_history: [
        { ts_utc: '2026-12-14T10:00:00Z', realized_pnl: 0, unrealized_mtm: 4.0, total_mtm_pnl: 4.0 },
        { ts_utc: '2026-12-14T15:30:00Z', realized_pnl: 0, unrealized_mtm: -1.5, total_mtm_pnl: -1.5 }, // 22:30 Tomsk Dec 14
        { ts_utc: '2026-12-15T14:00:00Z', realized_pnl: 0, unrealized_mtm: 2.25, total_mtm_pnl: 2.25 }, // 21:00 Tomsk Dec 15
      ],
    },
  };
  for (const [period, expectedLen] of [
    ['7d', 7],
    ['30d', 30],
  ] as const) {
    const res = buildBotProfitWindow(botWithMultiDayMtm, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', period);
    assert.equal(res.points.length, expectedLen);
    assert.equal(res.points[0].mtmPnl, null);
    assert.equal(res.points[0].hasMtmSnapshot, false);
    assert.equal(res.points[res.points.length - 3].mtmPnl, -1.5);
    assert.equal(res.points[res.points.length - 3].unrealizedMtm, -1.5);
    assert.equal(res.points[res.points.length - 2].mtmPnl, 2.25);
    assert.equal(res.points[res.points.length - 1].label, 'Сейчас');
    assert.equal(res.points[res.points.length - 1].mtmPnl, 5.5);
  }

  // 3. Hybrid Live portfolio scoping strictly excludes LIVE_DRY_RUN live_poly_weather while preserving its own card
  const hybridSnap = makeSnapshot({
    env: 'live',
    collected_at: collectedAt,
    bots: [microLiveCopy, dryRunWeather],
    analytics: { pnl_series: [], daily_activity: [] },
    events: [],
  });
  const scopedSnap = buildScopedChartSnapshot(hybridSnap, 'live');
  assert.equal(scopedSnap.bots.length, 1);
  assert.equal(scopedSnap.bots[0].id, 'live_poly_copy');
  assert.equal(scopedSnap.analytics.mtm_history?.length, 3);
  assert.equal(scopedSnap.analytics.mtm_history?.[0].total_mtm_pnl, 13.5);

  const portToday = buildPortfolioProfitWindow(scopedSnap, labels, 'ru-RU', 'Asia/Tomsk', 'today');
  assert.equal(portToday.points[portToday.points.length - 1].mtmPnl, 5.5);

  // Weather DRY-RUN bot still shows its own MTM history on its own card
  const weatherWin = buildBotProfitWindow(dryRunWeather, collectedAt, labels, 'ru-RU', 'Asia/Tomsk', 'today');
  assert.equal(weatherWin.points[weatherWin.points.length - 1].mtmPnl, 100);

  // 4. All 4 languages & mobileI18n carry unambiguous legend & tooltip strings
  assert.equal(ru.overview.realizedSeries, 'По факту (закрытые)');
  assert.equal(ru.overview.totalProfitSeries, 'С учётом открытых (MTM)');
  assert.equal(ru.overview.tooltipInPlayAtTime, 'в игре на тот момент');
  assert.equal(ru.overview.tooltipMtmNotRecorded, 'MTM-снимок не велся');
  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.overview.realizedSeries.length > 0);
    assert.ok(dict.overview.totalProfitSeries.length > 0);
    assert.ok(dict.overview.tooltipRealizedShort.length > 0);
    assert.ok(dict.overview.tooltipMtmShort.length > 0);
    assert.ok(dict.overview.tooltipInPlayAtTime.length > 0);
    assert.ok(dict.overview.tooltipMtmNotRecorded.length > 0);
  }
  const mRu = getMobileStrings('ru');
  const mEn = getMobileStrings('en');
  assert.equal(mRu.portfolio.chartRealizedLegend, 'По факту (закрытые)');
  assert.equal(mRu.portfolio.chartMtmLegend, 'С учётом открытых (MTM)');
  assert.equal(mRu.portfolio.chartMtmNotRecorded, 'MTM-снимок не велся');
  assert.ok(mEn.portfolio.chartMtmNotRecorded.length > 0);
});

test('Trade Feed supports Open / Settling / Closed tabs, closed card status badges, and excludes hidden strategies', () => {
  const nowMs = Date.parse('2026-12-17T15:00:00Z'); // 22:00 Tomsk (UTC+7)
  const openPos: PositionItem[] = [
    {
      ...makePos(1, 'Knicks vs Pacers', {
        phase: 'awaiting_oracle',
        source: 'db_end_date',
        market_end_utc: '2026-12-17T14:00:00Z',
        resolve_start_utc: '2026-12-17T14:00:00Z',
        resolve_end_utc: '2026-12-17T16:00:00Z',
      }),
      bot_id: 'poly_copy',
      bot_name: 'Копитрейдер',
      cost_usd: 15,
      mtm_value_usd: 18,
      unrealized_pnl_usd: 3,
    },
    {
      ...makePos(2, 'BTC > $105k', {
        phase: 'in_progress',
        source: 'db_end_date',
        market_end_utc: '2026-12-18T12:00:00Z',
        resolve_start_utc: '2026-12-18T12:00:00Z',
        resolve_end_utc: '2026-12-18T14:00:00Z',
      }),
      bot_id: 'poly_crypto',
      bot_name: 'Крипто-опционы',
      cost_usd: 20,
      mtm_value_usd: 19,
      unrealized_pnl_usd: -1,
    },
  ];

  // Tab filtering: Open (2), Settling (1), Closed (0 from open_positions)
  assert.equal(filterPositionsByFeedTab(openPos, 'open', nowMs).length, 2);
  assert.equal(filterPositionsByFeedTab(openPos, 'settling', nowMs).length, 1);
  assert.equal(filterPositionsByFeedTab(openPos, 'closed', nowMs).length, 0);
  assert.equal(shouldShowFeedSummary('open'), false);
  assert.equal(shouldShowFeedSummary('settling'), true);
  assert.equal(shouldShowFeedSummary('closed'), false);

  // Recent closed collector prefers snapshot.recent_closed, excludes bots missing from visible bots, caps at 30
  const visibleCopyBot: BotData = {
    ...makeSnapshot().bots[0],
    id: 'live_poly_copy',
    name: 'Копитрейдер [Live]',
    module_type: 'poly_copy',
    accent_color: '#0ea5e9',
    closed_positions: [],
  };
  const recentFeedItems: PositionItem[] = [
    {
      id: 101,
      bot_id: 'live_poly_copy',
      bot_name: 'Копитрейдер [Live]',
      bot_color: '#0ea5e9',
      market_label: 'Lakers vs Heat O/U 221.5',
      outcome: 'Over',
      token_id: 't1',
      shares: 22.41,
      entry_vwap: 0.4962,
      cost_usd: 11.12,
      entry_cost_usd: 11.12,
      payout_usd: 22.41,
      realized_pnl_usd: 11.29,
      roi_pct: 101.5,
      close_status: 'win',
      status: 'CLOSED',
      opened_at: '2026-12-17T10:00:00Z',
      closed_at: '2026-12-17T14:30:00Z',
      win_potential: { payout_usd: 22.41, net_profit_usd: 11.29, roi_pct: 101.5 },
    },
    {
      id: 102,
      bot_id: 'live_poly_copy',
      bot_name: 'Копитрейдер [Live]',
      bot_color: '#0ea5e9',
      market_label: 'Celtics vs Nets',
      outcome: 'No',
      token_id: 't2',
      shares: 16,
      entry_vwap: 0.5,
      cost_usd: 8.0,
      entry_cost_usd: 8.0,
      payout_usd: 0.0,
      realized_pnl_usd: -8.0,
      roi_pct: -100.0,
      close_status: 'loss',
      status: 'CLOSED',
      opened_at: '2026-12-17T08:00:00Z',
      closed_at: '2026-12-17T12:15:00Z',
      win_potential: { payout_usd: 16, net_profit_usd: 8, roi_pct: 100 },
    },
    // Hidden weather item must be stripped because live_poly_weather is NOT in visible bots
    {
      id: 999,
      bot_id: 'live_poly_weather',
      bot_name: 'Погода v2 [Live]',
      bot_color: '#10b981',
      market_label: 'Chicago · 42-43°F',
      outcome: 'NO',
      token_id: 't_w',
      shares: 20,
      entry_vwap: 0.5,
      cost_usd: 10,
      entry_cost_usd: 10,
      payout_usd: 20,
      realized_pnl_usd: 10,
      close_status: 'win',
      status: 'CLOSED',
      opened_at: '2026-12-17T08:00:00Z',
      closed_at: '2026-12-17T14:50:00Z',
      win_potential: { payout_usd: 20, net_profit_usd: 10, roi_pct: 100 },
    },
  ];
  const closedRows = collectRecentClosedPositions(
    { bots: [visibleCopyBot], recent_closed: recentFeedItems },
    null,
    RECENT_CLOSED_FEED_LIMIT
  );
  assert.equal(closedRows.length, 2);
  assert.ok(closedRows.every((r) => r.position.bot_id === 'live_poly_copy'));
  assert.equal(closedRows[0].position.id, 101); // newest first
  assert.equal(closedRows[0].realizedPnlUsd, 11.29);
  assert.equal(closedRows[0].payoutUsd, 22.41);
  assert.equal(closedRows[0].kind, 'win');
  assert.equal(closedRows[1].position.id, 102);
  assert.equal(closedRows[1].realizedPnlUsd, -8.0);
  assert.equal(closedRows[1].payoutUsd, 0.0);
  assert.equal(closedRows[1].kind, 'loss');

  // Compact localized status badges (RU & EN)
  assert.equal(getClosedFeedStatusMeta('win', ru).label, 'Победа');
  assert.equal(getClosedFeedStatusMeta('loss', ru).label, 'Проигрыш');
  assert.equal(getClosedFeedStatusMeta('sold_profit', ru).label, 'Фиксация');
  assert.equal(getClosedFeedStatusMeta('sold_loss', ru).label, 'Продажа');
  assert.equal(getClosedFeedStatusMeta('win', en).label, 'Win');
  assert.equal(getClosedFeedStatusMeta('loss', en).label, 'Loss');
  assert.equal(getClosedFeedStatusMeta('sold_profit', en).label, 'Take Profit');
  assert.equal(getClosedFeedStatusMeta('sold_loss', en).label, 'Sold');

  // Timezone-formatted closed timestamp (14:30Z -> 21:30 Asia/Tomsk)
  const tsRu = fmtClosedFeedTime('2026-12-17T14:30:00Z', 'ru-RU', 'Asia/Tomsk');
  assert.match(tsRu, /17.*21:30/);

  // 4-language Trade Feed & Mobile i18n keys are compact and complete
  assert.equal(ru.feed.title, 'Лента сделок');
  assert.equal(en.feed.title, 'Trade Feed');
  assert.equal(ru.feed.filterOpen, 'Открытые');
  assert.equal(ru.feed.filterSettling, 'Расчёт');
  assert.equal(ru.feed.filterClosed, 'Закрытые');
  assert.equal(ru.feed.emptySettling, 'Нет сделок на расчёте');
  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.feed.title.length > 0 && dict.feed.title.length <= 16);
    assert.ok(dict.feed.filterOpen.length > 0);
    assert.ok(dict.feed.filterSettling.length > 0);
    assert.ok(dict.feed.filterClosed.length > 0);
    assert.ok(dict.feed.entryShort.length > 0);
    assert.ok(dict.feed.payoutShort.length > 0);
    assert.ok(dict.feed.emptySettling.length > 0);
    assert.ok(dict.feed.emptyClosed.length > 0);
  }
  const mRu = getMobileStrings('ru');
  const mEn = getMobileStrings('en');
  assert.equal(mRu.portfolio.upcomingTitle, 'Лента сделок');
  assert.equal(mEn.portfolio.upcomingTitle, 'Trade Feed');
  assert.equal(mRu.portfolio.feedTabOpen, 'Открытые');
  assert.equal(mRu.portfolio.feedTabSettling, 'Расчёт');
  assert.equal(mRu.portfolio.feedTabClosed, 'Закрытые');
  assert.equal(mRu.portfolio.noSettlingDeals, 'Нет сделок на расчёте');
});

test('Trade Feed cards compute win chance %, exact cent formatting, and green/red Profit & Payout boxes', () => {
  // 1. Current win chance % from live price + clamping + fallback to entry_price
  assert.equal(
    getPositionWinChancePct({ current_price: 0.505, entry_price: 0.47, entry_vwap: 0.47 }),
    50.5
  );
  assert.equal(
    getPositionWinChancePct({ current_price: 0.445, entry_price: 0.46, entry_vwap: 0.46 }),
    44.5
  );
  assert.equal(
    getPositionWinChancePct({ current_price: 0.615, entry_price: 0.63, entry_vwap: 0.63 }),
    61.5
  );
  // Explicit 0.0 live price must NOT fall back to entry_price
  assert.equal(
    getPositionWinChancePct({ current_price: 0, entry_price: 0.5, entry_vwap: 0.5 }),
    0
  );
  // Missing current_price + entry_fallback falls back cleanly to entry_price
  assert.equal(
    getPositionWinChancePct({
      current_price: null,
      mtm_price: 0.44,
      mtm_source: 'entry_fallback',
      entry_price: 0.44,
      entry_vwap: 0.44,
    }),
    44
  );
  // Clamping out-of-range prices
  assert.equal(getPositionWinChancePct({ current_price: 1.2, entry_vwap: 0.5 }), 100);
  assert.equal(getPositionWinChancePct({ current_price: -0.1, entry_vwap: 0.5 }), 0);

  // Formatting: 0.0% in middle, integer 0% / 100% at endpoints, integer mode for closed deals
  assert.equal(fmtWinChancePct(50.5), '50.5%');
  assert.equal(fmtWinChancePct(44.5), '44.5%');
  assert.equal(fmtWinChancePct(61.5), '61.5%');
  assert.equal(fmtWinChancePct(0), '0%');
  assert.equal(fmtWinChancePct(100), '100%');
  assert.equal(fmtWinChancePct(getEntryWinChancePct({ entry_price: 0.44, entry_vwap: 0.44 }), 'integer'), '44%');

  // Win chance color coding: >=65% green, 35-65% sky/neutral, <35% red
  assert.equal(getWinChanceTone(65), 'high');
  assert.equal(getWinChanceTone(82.4), 'high');
  assert.ok(winChanceColorClass(72).includes('emerald'));
  assert.equal(getWinChanceTone(64.9), 'mid');
  assert.equal(getWinChanceTone(50.5), 'mid');
  assert.equal(getWinChanceTone(35), 'mid');
  assert.ok(winChanceColorClass(50.5).includes('sky'));
  assert.equal(getWinChanceTone(34.9), 'low');
  assert.equal(getWinChanceTone(12), 'low');
  assert.ok(winChanceColorClass(15.5).includes('rose'));

  // 2. Open/Settling colored box: exact 2-decimal cents (NEVER round +$10.95 to +$11)
  const inPlayPacers: PositionItem = {
    ...makePos(1, 'Pacers vs Knicks', {
      phase: 'in_progress',
      source: 'gamma_api',
      market_end_utc: '2026-12-18T03:00:00Z',
    }),
    outcome: 'Pacers',
    entry_vwap: 0.46,
    entry_price: 0.46,
    current_price: 0.445,
    mtm_price: 0.445,
    mtm_source: 'clob_mid',
    cost_usd: 9.33,
    shares: 20.2826,
    potential_payout_usd: 20.28,
    unrealized_pnl_usd: -0.3,
    outcome_hint: 'in_play',
    win_potential: { payout_usd: 20.28, net_profit_usd: 10.95, roi_pct: 117.39 },
  };
  const openWinBox = getOpenFeedPayoutBox(inPlayPacers);
  assert.equal(openWinBox.tone, 'win');
  assert.equal(openWinBox.amountUsd, 10.95);
  assert.equal(openWinBox.payoutUsd, 20.28);
  assert.equal(fmtSignedUsd(openWinBox.amountUsd, 2), '+$10.95');
  assert.equal(fmtUsd(openWinBox.payoutUsd, 2), '$20.28');
  assert.ok(payoutBoxClasses(openWinBox.tone).container.includes('emerald'));

  // Likely loss on Open/Settling => RED box with -cost_usd and $0.00 payout
  const likelyLossPos: PositionItem = {
    ...inPlayPacers,
    id: 2,
    current_price: 0.02,
    mtm_price: 0.02,
    mtm_source: 'clob_mid',
    cost_usd: 9.33,
    unrealized_pnl_usd: -8.92,
    outcome_hint: 'likely_loss',
  };
  const openLossBox = getOpenFeedPayoutBox(likelyLossPos);
  assert.equal(openLossBox.tone, 'loss');
  assert.equal(openLossBox.amountUsd, -9.33);
  assert.equal(openLossBox.payoutUsd, 0);
  assert.equal(fmtSignedUsd(openLossBox.amountUsd, 2), '-$9.33');
  assert.equal(fmtUsd(openLossBox.payoutUsd, 2), '$0.00');
  assert.ok(payoutBoxClasses(openLossBox.tone).container.includes('rose'));

  // 3. Closed deal colored box: green for PnL >= 0, red for PnL < 0
  const closedWinBox = getClosedFeedPayoutBox({
    costUsd: 11.12,
    payoutUsd: 22.41,
    realizedPnlUsd: 11.29,
  });
  assert.equal(closedWinBox.tone, 'win');
  assert.equal(fmtSignedUsd(closedWinBox.amountUsd, 2), '+$11.29');
  assert.equal(fmtUsd(closedWinBox.payoutUsd, 2), '$22.41');

  const closedLossBox = getClosedFeedPayoutBox({
    costUsd: 8.0,
    payoutUsd: 0.0,
    realizedPnlUsd: -8.0,
  });
  assert.equal(closedLossBox.tone, 'loss');
  assert.equal(fmtSignedUsd(closedLossBox.amountUsd, 2), '-$8.00');
  assert.equal(fmtUsd(closedLossBox.payoutUsd, 2), '$0.00');

  const closedEarlySellLossBox = getClosedFeedPayoutBox({
    costUsd: 133.91,
    payoutUsd: 94.31,
    realizedPnlUsd: -39.6,
  });
  assert.equal(closedEarlySellLossBox.tone, 'loss');
  assert.equal(fmtSignedUsd(closedEarlySellLossBox.amountUsd, 2), '-$39.60');
  assert.equal(fmtUsd(closedEarlySellLossBox.payoutUsd, 2), '$94.31');

  // 4. Localization keys across ru / en / fr / vi and mobile
  assert.equal(ru.feed.winChanceLabel, 'Шанс');
  assert.equal(ru.feed.revenueLabel, 'выручка');
  assert.equal(en.feed.winChanceLabel, 'Win chance');
  assert.equal(en.feed.revenueLabel, 'payout');
  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.feed.winChanceLabel.length > 0);
    assert.ok(dict.feed.revenueLabel.length > 0);
  }
  assert.equal(getMobileStrings('ru').portfolio.winChance, 'Шанс');
  assert.equal(getMobileStrings('ru').portfolio.revenueShort, 'выручка');
  assert.equal(getMobileStrings('en').portfolio.winChance, 'Win chance');
  assert.equal(getMobileStrings('en').portfolio.revenueShort, 'payout');
});

test('Arbitrage (poly_arb) 4-language labels, mobile strings, SKIP_WINDOW_CLOSED / SKIP_VERTEX_REJECTED & ARB_EARLY_EXIT resolve cleanly', () => {
  assert.equal(ru.strategies.poly_arb.name, 'Арбитраж');
  assert.equal(ru.strategies.poly_arb.tag, 'Логические пары и NegRisk');
  assert.equal(en.strategies.poly_arb.name, 'Arbitrage');
  assert.equal(en.strategies.poly_arb.tag, 'Logical Pairs & NegRisk');

  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.strategies.poly_arb.name.length > 0);
    assert.ok(dict.strategies.poly_arb.tag.length > 0);
    assert.ok(dict.strategies.poly_arb.subtitle.length > 0);
    assert.ok(humanActionLabel('SKIP_WINDOW_CLOSED', dict).length > 0);
    assert.ok(humanActionLabel('SKIP_VERTEX_REJECTED', dict).length > 0);
    assert.ok(humanActionLabel('ARB_EARLY_EXIT', dict).length > 0);
    assert.ok(humanSkipDescription('SKIP_WINDOW_CLOSED', dict).length > 10);
    assert.ok(humanSkipDescription('SKIP_VERTEX_REJECTED', dict).length > 10);
  }

  const hWinClosed = humanizeEventNote(
    'SKIP_WINDOW_CLOSED',
    'recheck_3s_failed=SKIP_EDGE;init_cost=0.9720;recheck_cost=0.9940',
    null,
    ru
  );
  assert.ok(hWinClosed.summary.includes('RECHECK_3S'));
  assert.ok(hWinClosed.techDetails?.includes('recheck_3s_failed'));

  const hEarly = humanizeEventNote('ARB_EARLY_EXIT', 'ARB_EARLY_EXIT;group=arb_123', 4.5, ru);
  assert.equal(hEarly.summary, ru.actions.noteTakeProfit);
  assert.ok(getMobileStrings('ru').strategy.arbPairsSummary.length > 0);
  assert.ok(getMobileStrings('en').strategy.arbPairsSummary.length > 0);
});

test('Settlement Bonds (poly_bonds) 4-language labels, mobile strings, SKIP_DISPUTE_RISK / SKIP_NOT_CONFIRMED / SKIP_NET_ROI & BOND_DISPUTE_STOP resolve cleanly', () => {
  assert.equal(ru.strategies.poly_bonds.name, 'Пост-фактум');
  assert.equal(ru.strategies.poly_bonds.tag, 'Выкуп свершившихся исходов');
  assert.equal(en.strategies.poly_bonds.name, 'Settlement Bonds');
  assert.equal(en.strategies.poly_bonds.tag, 'Post-Factum Outcomes');

  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.strategies.poly_bonds.name.length > 0);
    assert.ok(dict.strategies.poly_bonds.tag.length > 0);
    assert.ok(dict.strategies.poly_bonds.subtitle.length > 0);
    assert.ok(humanActionLabel('SKIP_DISPUTE_RISK', dict).length > 0);
    assert.ok(humanActionLabel('SKIP_NOT_CONFIRMED', dict).length > 0);
    assert.ok(humanActionLabel('SKIP_NET_ROI', dict).length > 0);
    assert.ok(humanActionLabel('BOND_EARLY_EXIT', dict).length > 0);
    assert.ok(humanActionLabel('BOND_DISPUTE_STOP', dict).length > 0);
    assert.ok(humanSkipDescription('SKIP_DISPUTE_RISK', dict).length > 10);
    assert.ok(humanSkipDescription('SKIP_NOT_CONFIRMED', dict).length > 10);
    assert.ok(humanSkipDescription('SKIP_NET_ROI', dict).length > 10);
  }

  const hStop = humanizeEventNote('BOND_DISPUTE_STOP', 'BOND_DISPUTE_STOP;best_bid=0.8000<0.85', -13.2, ru);
  assert.equal(hStop.summary, ru.actions.noteDisputeStop);
  assert.ok(hStop.techDetails?.includes('best_bid=0.8000'));

  const hEarly = humanizeEventNote('BOND_EARLY_EXIT', 'BOND_EARLY_EXIT;net_bid=0.9980>=0.997', 2.4, ru);
  assert.equal(hEarly.summary, ru.actions.noteTakeProfit);
  assert.ok(getMobileStrings('ru').strategy.bondsVerifSummary.length > 0);
  assert.ok(getMobileStrings('en').strategy.bondsVerifSummary.length > 0);
});

test('Count Trackers (poly_trackers) 4-language labels, mobile strings, SKIP_STALE_TRACKER / SKIP_WINDOW_EDGE / SKIP_EVENT_CAP & TRACKER_TP resolve cleanly', () => {
  assert.equal(ru.strategies.poly_trackers.name, 'Трекеры');
  assert.equal(ru.strategies.poly_trackers.tag, 'Счётчики и модель Пуассона');
  assert.equal(en.strategies.poly_trackers.name, 'Count Trackers');

  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.strategies.poly_trackers.name.length > 0);
    assert.ok(dict.strategies.poly_trackers.tag.length > 0);
    assert.ok(dict.strategies.poly_trackers.subtitle.length > 0);
    assert.ok(humanActionLabel('SKIP_STALE_TRACKER', dict).length > 0);
    assert.ok(humanActionLabel('SKIP_WINDOW_EDGE', dict).length > 0);
    assert.ok(humanActionLabel('SKIP_EVENT_CAP', dict).length > 0);
    assert.ok(humanActionLabel('TRACKER_TP', dict).length > 0);
    assert.ok(humanSkipDescription('SKIP_STALE_TRACKER', dict).length > 10);
    assert.ok(humanSkipDescription('SKIP_WINDOW_EDGE', dict).length > 10);
    assert.ok(humanSkipDescription('SKIP_EVENT_CAP', dict).length > 10);
  }

  const hTp = humanizeEventNote('TRACKER_TP', 'TRACKER_TP;net_bid=0.6200;p_model_now=0.5500', 8.0, ru);
  assert.equal(hTp.summary, ru.actions.noteTakeProfit);
  assert.ok(hTp.techDetails?.includes('TRACKER_TP'));

  const hStale = humanizeEventNote('SKIP_STALE_TRACKER', 'last_sync_age_min=35.0>max=20.0', null, ru);
  assert.equal(hStale.summary, humanSkipDescription('SKIP_STALE_TRACKER', ru));
  assert.ok(hStale.techDetails?.includes('last_sync_age_min='));

  assert.ok(getMobileStrings('ru').strategy.trackersSummary.length > 0);
  assert.ok(getMobileStrings('en').strategy.trackersSummary.length > 0);
});

test('Maker Rewards (poly_maker) 4-language labels, mobile strings, REWARD_PAYOUT / MERGE / ADVERSE_UNLOAD resolve cleanly', () => {
  assert.equal(ru.strategies.poly_maker.name, 'Мейкер');
  assert.equal(en.strategies.poly_maker.name, 'Maker Rewards');

  for (const dict of [ru, en, fr, vi]) {
    assert.ok(dict.strategies.poly_maker.name.length > 0);
    assert.ok(dict.strategies.poly_maker.tag.length > 0);
    assert.ok(dict.strategies.poly_maker.subtitle.length > 0);
    assert.ok(humanActionLabel('REWARD_PAYOUT', dict).length > 0);
    assert.ok(humanActionLabel('MERGE', dict).length > 0);
    assert.ok(humanActionLabel('ADVERSE_UNLOAD', dict).length > 0);
  }

  assert.ok(getMobileStrings('ru').strategy.makerSummary.length > 0);
  assert.ok(getMobileStrings('en').strategy.makerSummary.length > 0);
  assert.ok(getMobileStrings('fr').strategy.makerSummary.length > 0);
  assert.ok(getMobileStrings('vi').strategy.makerSummary.length > 0);
});
