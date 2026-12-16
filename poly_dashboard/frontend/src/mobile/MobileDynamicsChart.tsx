import React, { useId, useMemo, useState } from 'react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { useI18n } from '../i18n';
import {
  computeNiceYTicks,
  formatChartYAxisTick,
  summarizeActivitySeries,
  type ChartPeriod,
  type DailyDealBarPoint,
  type ProfitCurvePoint,
  type ProfitSeriesResult,
} from '../utils/charts';
import { fmtSignedPct, fmtSignedUsd, fmtUsd } from '../utils/format';

export interface MobileDynamicsChartProps {
  title: string;
  theme: 'dark' | 'light';
  period: ChartPeriod;
  onPeriodChange: (period: ChartPeriod) => void;
  profitWindow: ProfitSeriesResult;
  activitySeries: DailyDealBarPoint[];
  height?: number;
  showTurnoverStrip?: boolean;
  testId?: string;
}

function fmtAdaptiveUsd(value: number): string {
  return fmtUsd(value, Math.abs(value) < 100 ? 2 : 0);
}

const MobileProfitTooltip: React.FC<{
  active?: boolean;
  payload?: Array<{ payload: ProfitCurvePoint }>;
  totalLabel: string;
  realizedLabel: string;
  inPlayAtTimeLabel: string;
  mtmNotRecordedLabel: string;
  showForecast: boolean;
  showActual: boolean;
}> = ({
  active,
  payload,
  totalLabel,
  realizedLabel,
  inPlayAtTimeLabel,
  mtmNotRecordedLabel,
  showForecast,
  showActual,
}) => {
  if (!active || !payload || payload.length === 0) return null;
  const pt = payload[0]?.payload;
  if (!pt) return null;

  const hasRealMtm = pt.hasMtmSnapshot && pt.mtmPnl !== null && Number.isFinite(pt.mtmPnl);

  return (
    <div
      data-testid="mobile-profit-tooltip"
      className="px-3 py-2 rounded-xl text-[11px] tabular-nums shadow-lg border"
      style={{
        backgroundColor: 'var(--m-surface)',
        borderColor: 'var(--m-border-strong)',
        color: 'var(--m-text)',
        maxWidth: 250,
      }}
    >
      <div className="text-[10.5px] font-medium m-text-muted mb-1 truncate">{pt.tooltipLabel}</div>
      <div className="space-y-1">
        {showActual && (
          <div className="flex items-center justify-between gap-3">
            <span className="flex items-center gap-1.5 m-text-sec">
              <span className="h-2 w-2 rounded-full bg-[#10b981] shrink-0" />
              <span className="truncate">{realizedLabel}:</span>
            </span>
            <span className={`font-bold ${pt.realizedPnl >= 0 ? 'm-text-pos' : 'm-text-neg'}`}>
              {fmtSignedUsd(pt.realizedPnl)}
            </span>
          </div>
        )}
        {showForecast &&
          (hasRealMtm ? (
            <div className="space-y-0.5">
              <div className="flex items-center justify-between gap-3">
                <span className="flex items-center gap-1.5 m-text-sec">
                  <span className="h-2 w-2 rounded-full bg-[#38bdf8] shrink-0" />
                  <span className="truncate">{totalLabel}:</span>
                </span>
                <span className={`font-bold ${pt.mtmPnl! >= 0 ? 'm-text-pos' : 'm-text-neg'}`}>
                  {fmtSignedUsd(pt.mtmPnl!)}
                </span>
              </div>
              {pt.unrealizedMtm !== null && Number.isFinite(pt.unrealizedMtm) && (
                <div className="pl-3.5 flex items-center justify-between gap-2 text-[10px] m-text-muted">
                  <span className="truncate">{inPlayAtTimeLabel}:</span>
                  <span className="font-semibold shrink-0">{fmtSignedUsd(pt.unrealizedMtm)}</span>
                </div>
              )}
            </div>
          ) : (
            <div className="flex items-center gap-1.5 text-[10.5px] m-text-muted italic">
              <span className="h-2 w-2 rounded-full border border-sky-400/60 shrink-0" />
              <span>{mtmNotRecordedLabel}</span>
            </div>
          ))}
      </div>
      {pt.eventNote && (
        <div
          className="mt-1.5 pt-1 border-t text-[10px] m-text-sec leading-snug line-clamp-2"
          style={{ borderColor: 'var(--m-divider)' }}
        >
          {pt.eventNote}
        </div>
      )}
    </div>
  );
};

const MobileDealsTooltip: React.FC<{
  active?: boolean;
  payload?: Array<{ payload: DailyDealBarPoint }>;
  newLabel: string;
  closedLabel: string;
  turnoverLabel: string;
}> = ({ active, payload, newLabel, closedLabel, turnoverLabel }) => {
  if (!active || !payload || payload.length === 0) return null;
  const pt = payload[0]?.payload;
  if (!pt) return null;

  return (
    <div
      className="px-3 py-2 rounded-xl text-[11px] tabular-nums shadow-lg border"
      style={{
        backgroundColor: 'var(--m-surface)',
        borderColor: 'var(--m-border-strong)',
        color: 'var(--m-text)',
        maxWidth: 210,
      }}
    >
      <div className="text-[10.5px] font-medium m-text-muted mb-1">{pt.tooltipLabel}</div>
      <div className="space-y-1">
        <div className="flex items-center justify-between gap-3">
          <span className="flex items-center gap-1.5 m-text-sec">
            <span className="h-2 w-2 rounded-full bg-[#3b82f6]" />
            <span>{newLabel}</span>
          </span>
          <span className="font-bold">{pt.buys}</span>
        </div>
        <div className="flex items-center justify-between gap-3">
          <span className="flex items-center gap-1.5 m-text-sec">
            <span className="h-2 w-2 rounded-full bg-[#10b981]" />
            <span>{closedLabel}</span>
          </span>
          <span className="font-bold">
            {pt.closes}
            {pt.wins + pt.losses > 0 ? ` (${pt.wins}W/${pt.losses}L)` : ''}
          </span>
        </div>
        {pt.turnoverUsd > 0 && (
          <div className="flex items-center justify-between gap-3 pt-1 border-t" style={{ borderColor: 'var(--m-divider)' }}>
            <span className="m-text-muted">{turnoverLabel}</span>
            <span className="font-semibold">{fmtAdaptiveUsd(pt.turnoverUsd)}</span>
          </div>
        )}
      </div>
    </div>
  );
};

export const MobileDynamicsChart: React.FC<MobileDynamicsChartProps> = ({
  title,
  theme,
  period,
  onPeriodChange,
  profitWindow,
  activitySeries,
  height = 188,
  showTurnoverStrip = false,
  testId = 'mobile-dynamics-chart',
}) => {
  const { t, formatDeals } = useI18n();
  const rawUid = useId();
  const uid = rawUid.replace(/[^a-zA-Z0-9_-]/g, '');

  const [mode, setMode] = useState<'pnl' | 'trades'>('pnl');
  const [showForecast, setShowForecast] = useState(true);
  const [showActual, setShowActual] = useState(true);

  const isDark = theme === 'dark';
  const gridColor = isDark ? 'rgba(255, 255, 255, 0.055)' : 'rgba(15, 23, 42, 0.06)';
  const axisColor = isDark ? '#7f8ea6' : '#8492a6';
  const zeroLineColor = isDark ? 'rgba(244, 63, 94, 0.45)' : 'rgba(225, 29, 72, 0.4)';

  const periodStats = useMemo(() => summarizeActivitySeries(activitySeries), [activitySeries]);
  const isEmptyPnl = !profitWindow.hasActivity;
  const isEmptyDeals = periodStats.totalDeals === 0;

  const yScale = useMemo(() => {
    if (isEmptyPnl || profitWindow.points.length === 0) return computeNiceYTicks(0, 0);
    let min = Infinity;
    let max = -Infinity;
    for (const pt of profitWindow.points) {
      if (showForecast && pt.mtmPnl !== null && Number.isFinite(pt.mtmPnl)) {
        if (pt.mtmPnl < min) min = pt.mtmPnl;
        if (pt.mtmPnl > max) max = pt.mtmPnl;
      }
      if (showActual && Number.isFinite(pt.realizedPnl)) {
        if (pt.realizedPnl < min) min = pt.realizedPnl;
        if (pt.realizedPnl > max) max = pt.realizedPnl;
      }
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) return computeNiceYTicks(0, 0);
    return computeNiceYTicks(min, max);
  }, [isEmptyPnl, profitWindow.points, showForecast, showActual]);

  const explicitXTicks = useMemo(() => {
    const pts = profitWindow.points;
    if (pts.length < 16) return undefined;
    const step = Math.max(2, Math.floor((pts.length - 1) / 4));
    const picked: string[] = [];
    for (let i = 0; i < pts.length - 1; i += step) {
      if (pts.length - 1 - i >= Math.max(2, Math.floor(step * 0.5))) {
        const lbl = pts[i].label;
        if (!picked.includes(lbl)) picked.push(lbl);
      }
    }
    const lastLabel = pts[pts.length - 1]?.label;
    if (lastLabel && !picked.includes(lastLabel)) {
      picked.push(lastLabel);
    }
    return picked;
  }, [profitWindow.points]);

  const yAxisWidth = useMemo(() => {
    const maxLen = yScale.ticks.reduce(
      (acc, v) => Math.max(acc, formatChartYAxisTick(v, yScale.decimals).length),
      3
    );
    return Math.min(54, Math.max(36, maxLen * 6.5 + 8));
  }, [yScale]);

  const periodOptions: Array<{ key: ChartPeriod; label: string }> = [
    { key: 'today', label: t.overview.periodToday },
    { key: '24h', label: t.overview.period24h },
    { key: '7d', label: t.overview.period7d },
    { key: '30d', label: t.overview.period30d },
    { key: 'all', label: t.overview.periodAll },
  ];

  const lineColor = isDark ? '#38bdf8' : '#2563eb';
  const lastIdx = profitWindow.points.length - 1;

  const renderBlueEndpointDot = (props: any) => {
    const { cx, cy, index, key, value } = props;
    if (typeof cx !== 'number' || typeof cy !== 'number' || value === null || value === undefined) {
      return <g key={key} />;
    }
    const prevVal = index > 0 ? profitWindow.points[index - 1]?.mtmPnl : null;
    const nextVal = index < lastIdx ? profitWindow.points[index + 1]?.mtmPnl : null;
    const isIsolated = prevVal === null && nextVal === null;
    if (index !== lastIdx && !isIsolated) {
      return <g key={key} />;
    }
    return (
      <circle
        key={key}
        cx={cx}
        cy={cy}
        r={3.5}
        fill={lineColor}
        stroke={isDark ? '#0b0e14' : '#ffffff'}
        strokeWidth={1.5}
      />
    );
  };

  const toggleForecast = () => {
    if (showForecast && !showActual) return;
    setShowForecast((v) => !v);
  };

  const toggleActual = () => {
    if (showActual && !showForecast) return;
    setShowActual((v) => !v);
  };

  return (
    <section data-testid={testId} className="m-card p-4 space-y-3 overflow-hidden">
      {/* Header row: Title + Delta & Mode Toggle */}
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="text-xs font-medium m-text-muted">{title}</div>
          <div className="mt-1 flex items-center gap-2 flex-wrap tabular-nums">
            {mode === 'pnl' ? (
              <>
                <span
                  data-testid={`${testId}-delta`}
                  className="text-lg font-extrabold tracking-tight leading-none"
                >
                  {fmtSignedUsd(profitWindow.periodMtmDeltaUsd)}
                </span>
                <span
                  className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold ${
                    profitWindow.periodMtmDeltaUsd > 0.004
                      ? 'm-pill-pos'
                      : profitWindow.periodMtmDeltaUsd < -0.004
                        ? 'm-pill-neg'
                        : 'm-pill-neutral'
                  }`}
                >
                  {fmtSignedPct(profitWindow.periodMtmDeltaPct)}
                </span>
              </>
            ) : (
              <span
                data-testid={`${testId}-deals-count`}
                className="text-lg font-extrabold tracking-tight leading-none"
              >
                {formatDeals(periodStats.totalDeals)}
              </span>
            )}
          </div>
        </div>

        <div className="m-segment text-[11.5px] shrink-0">
          <button
            type="button"
            data-testid={`${testId}-mode-pnl`}
            onClick={() => setMode('pnl')}
            className={`m-segment-btn px-2.5 py-1 ${mode === 'pnl' ? 'm-segment-btn-active' : ''}`}
          >
            {t.overview.tabProfit}
          </button>
          <button
            type="button"
            data-testid={`${testId}-mode-trades`}
            onClick={() => setMode('trades')}
            className={`m-segment-btn px-2.5 py-1 ${mode === 'trades' ? 'm-segment-btn-active' : ''}`}
          >
            {t.overview.tabDealsShort}
          </button>
        </div>
      </div>

      {/* Interactive Legend Chips (PnL mode) */}
      {mode === 'pnl' && (
        <div className="flex items-center gap-1.5 flex-wrap tabular-nums text-[11px]">
          <button
            type="button"
            onClick={toggleActual}
            aria-pressed={showActual}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full transition-opacity ${
              showActual ? 'm-tile opacity-100' : 'm-tile opacity-45'
            }`}
          >
            <span className="h-2 w-2 rounded-full bg-[#10b981] shrink-0" />
            <span className="m-text-muted">{t.overview.realizedSeries}:</span>
            <span
              className={`font-bold ${
                profitWindow.periodRealizedDeltaUsd >= 0 ? 'm-text-pos' : 'm-text-neg'
              }`}
            >
              {fmtSignedUsd(profitWindow.periodRealizedDeltaUsd)}
            </span>
          </button>

          <button
            type="button"
            onClick={toggleForecast}
            aria-pressed={showForecast}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full transition-opacity ${
              showForecast ? 'm-tile opacity-100' : 'm-tile opacity-45'
            }`}
          >
            <span className="h-2 w-2 rounded-full shrink-0" style={{ backgroundColor: lineColor }} />
            <span className="m-text-muted">{t.overview.totalProfitSeries}:</span>
            <span
              className={`font-bold ${
                profitWindow.periodMtmDeltaUsd >= 0 ? 'm-text-pos' : 'm-text-neg'
              }`}
            >
              {fmtSignedUsd(profitWindow.periodMtmDeltaUsd)}
            </span>
          </button>
        </div>
      )}

      {/* Chart Canvas */}
      <div className="relative w-full" style={{ height }}>
        {mode === 'pnl' ? (
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart
              data={profitWindow.points}
              margin={{ top: 8, right: 8, left: 0, bottom: 0 }}
            >
              <defs>
                <linearGradient id={`m-grad-${uid}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={lineColor} stopOpacity={isDark ? 0.28 : 0.2} />
                  <stop offset="100%" stopColor={lineColor} stopOpacity={0} />
                </linearGradient>
              </defs>

              <CartesianGrid stroke={gridColor} strokeDasharray="3 5" vertical={false} />

              <XAxis
                dataKey="label"
                ticks={explicitXTicks}
                tick={{ fill: axisColor, fontSize: 10 }}
                axisLine={false}
                tickLine={false}
                interval={explicitXTicks ? 0 : 'preserveStartEnd'}
                minTickGap={26}
                dy={4}
              />

              <YAxis
                domain={yScale.domain}
                ticks={yScale.ticks}
                tickFormatter={(v) => formatChartYAxisTick(Number(v), yScale.decimals)}
                tick={{ fill: axisColor, fontSize: 10 }}
                axisLine={false}
                tickLine={false}
                width={yAxisWidth}
              />

              <ReferenceLine y={0} stroke={zeroLineColor} strokeDasharray="4 4" strokeWidth={1} />

              <Tooltip
                allowEscapeViewBox={{ x: false, y: false }}
                cursor={{ stroke: axisColor, strokeWidth: 1, strokeDasharray: '3 3' }}
                content={
                  <MobileProfitTooltip
                    totalLabel={t.overview.tooltipMtmShort}
                    realizedLabel={t.overview.tooltipRealizedShort}
                    inPlayAtTimeLabel={t.overview.tooltipInPlayAtTime}
                    mtmNotRecordedLabel={t.overview.tooltipMtmNotRecorded}
                    showForecast={showForecast}
                    showActual={showActual}
                  />
                }
              />

              {showForecast && (
                <Area
                  type="monotone"
                  dataKey="mtmPnl"
                  connectNulls={false}
                  stroke={lineColor}
                  strokeWidth={2.4}
                  fill={`url(#m-grad-${uid})`}
                  dot={renderBlueEndpointDot}
                  activeDot={{ r: 4.5, strokeWidth: 2, stroke: isDark ? '#0b0e14' : '#ffffff' }}
                  isAnimationActive={false}
                />
              )}

              {showActual && (
                <Area
                  type="monotone"
                  dataKey="realizedPnl"
                  stroke="#10b981"
                  strokeWidth={2.1}
                  fill="none"
                  dot={false}
                  activeDot={{ r: 3.5, strokeWidth: 1.5, stroke: isDark ? '#0b0e14' : '#ffffff' }}
                  isAnimationActive={false}
                />
              )}
            </AreaChart>
          </ResponsiveContainer>
        ) : (
          <ResponsiveContainer width="100%" height="100%">
            <BarChart
              data={activitySeries}
              barGap={2}
              margin={{ top: 8, right: 8, left: 0, bottom: 0 }}
            >
              <CartesianGrid stroke={gridColor} strokeDasharray="3 5" vertical={false} />
              <XAxis
                dataKey="label"
                tick={{ fill: axisColor, fontSize: 10 }}
                axisLine={false}
                tickLine={false}
                interval="preserveStartEnd"
                minTickGap={22}
                dy={4}
              />
              <YAxis
                allowDecimals={false}
                domain={[0, (maxVal: number) => Math.max(4, Math.ceil(maxVal * 1.15))]}
                tick={{ fill: axisColor, fontSize: 10 }}
                axisLine={false}
                tickLine={false}
                width={30}
              />
              <Tooltip
                allowEscapeViewBox={{ x: false, y: false }}
                cursor={{ fill: isDark ? 'rgba(255,255,255,0.04)' : 'rgba(15,23,42,0.04)' }}
                content={
                  <MobileDealsTooltip
                    newLabel={t.overview.newDealsSeries}
                    closedLabel={t.overview.closedDealsSeries}
                    turnoverLabel={t.overview.turnoverShort}
                  />
                }
              />
              <Bar
                dataKey="buys"
                fill="#3b82f6"
                radius={[4, 4, 0, 0]}
                maxBarSize={14}
                isAnimationActive={false}
              />
              <Bar
                dataKey="closes"
                fill="#10b981"
                radius={[4, 4, 0, 0]}
                maxBarSize={14}
                isAnimationActive={false}
              />
            </BarChart>
          </ResponsiveContainer>
        )}

        {((mode === 'pnl' && isEmptyPnl) || (mode === 'trades' && isEmptyDeals)) && (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
            <span className="px-3 py-1 rounded-full text-[11px] font-medium m-tile m-text-muted">
              {t.overview.awaitingFirstDeals}
            </span>
          </div>
        )}
      </div>

      {/* Period Segmented Switcher (5 equal thumb-friendly segments) */}
      <div
        role="group"
        aria-label="Период графика"
        className="m-segment w-full grid grid-cols-5 text-[11.5px] tabular-nums"
      >
        {periodOptions.map((opt) => (
          <button
            key={opt.key}
            type="button"
            data-testid={`${testId}-period-${opt.key}`}
            onClick={() => onPeriodChange(opt.key)}
            className={`m-segment-btn py-1.5 text-center truncate px-1 ${
              period === opt.key ? 'm-segment-btn-active' : ''
            }`}
          >
            {opt.label}
          </button>
        ))}
      </div>

      {/* Turnover & W/L Strip (Strategy Detail or Deals tab) */}
      {(showTurnoverStrip || mode === 'trades') && (
        <div
          data-testid={`${testId}-turnover`}
          className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 pt-1 border-t text-[11.5px] tabular-nums m-text-muted"
          style={{ borderColor: 'var(--m-divider)' }}
        >
          <span>
            {t.overview.turnoverShort}:{' '}
            <strong style={{ color: 'var(--m-text)' }}>
              {fmtAdaptiveUsd(periodStats.turnoverUsd)}
            </strong>
          </span>
          {periodStats.payoutUsd > 0 && (
            <span>
              {t.overview.payoutsShort}:{' '}
              <strong style={{ color: 'var(--m-text)' }}>
                {fmtAdaptiveUsd(periodStats.payoutUsd)}
              </strong>
            </span>
          )}
          <span>
            {t.overview.closedCountShort}:{' '}
            <strong style={{ color: 'var(--m-text)' }}>{periodStats.closes}</strong>
            {periodStats.wins + periodStats.losses > 0 && (
              <span className="ml-1">
                (<span className="m-text-pos font-semibold">{periodStats.wins}W</span>/
                <span className="m-text-neg font-semibold">{periodStats.losses}L</span>)
              </span>
            )}
          </span>
        </div>
      )}
    </section>
  );
};
