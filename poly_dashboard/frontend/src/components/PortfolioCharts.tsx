import React, { useId, useMemo, useState } from 'react';
import { ArrowDownRight, ArrowUpRight } from 'lucide-react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Customized,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { useI18n } from '../i18n';
import type { BotData } from '../types';
import {
  computeNiceYTicks,
  formatChartBadgeUsd,
  formatChartYAxisTick,
  summarizeActivitySeries,
  type ChartPeriod,
  type DailyDealBarPoint,
  type ProfitCurvePoint,
  type ProfitSeriesResult,
  type StrategySparkSeries,
} from '../utils/charts';
import { fmtSignedPct, fmtSignedUsd, fmtUsd, pnlColorClass } from '../utils/format';

/* ============================================================================
   1. MAIN PORTFOLIO / STRATEGY PROFIT CHART
      - Adaptive round Y-axis ticks (cents for Live $200, clean dollars for Paper)
      - Ultra-delicate 2D dashed grid + highlighted $0 reference line
      - Crisp 2-layer neon curves (diffused halo below + razor-sharp 3px core above)
      - Right-edge live value pill badges with automatic collision avoidance
      - Clean horizontal $0 empty state for bots awaiting first deals
   ============================================================================ */

interface PortfolioProfitChartProps {
  data: ProfitCurvePoint[];
  theme: 'dark' | 'light';
  totalProfitLabel: string;
  realizedLabel: string;
  inPlayAtTimeLabel?: string;
  mtmNotRecordedLabel?: string;
  showForecast?: boolean;
  showActual?: boolean;
  isEmpty?: boolean;
  emptyLabel?: string;
}

const ProfitGlassTooltip: React.FC<{
  active?: boolean;
  payload?: Array<{ payload: ProfitCurvePoint; dataKey?: string; type?: string }>;
  totalProfitLabel: string;
  realizedLabel: string;
  inPlayAtTimeLabel: string;
  mtmNotRecordedLabel: string;
  showForecast: boolean;
  showActual: boolean;
}> = ({
  active,
  payload,
  totalProfitLabel,
  realizedLabel,
  inPlayAtTimeLabel,
  mtmNotRecordedLabel,
  showForecast,
  showActual,
}) => {
  if (!active || !payload || payload.length === 0) return null;
  const visibleEntry = payload.find((entry) => entry.type !== 'none') ?? payload[0];
  const pt = visibleEntry?.payload;
  if (!pt) return null;

  const hasRealMtm = pt.hasMtmSnapshot && pt.mtmPnl !== null && Number.isFinite(pt.mtmPnl);

  return (
    <div
      data-testid="profit-tooltip"
      className="glass-dropdown px-3.5 py-2.5 text-xs tabular-nums min-w-[228px] max-w-[300px]"
    >
      <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400 mb-2">
        {pt.tooltipLabel}
      </div>
      <div className="space-y-1.5">
        {showActual && (
          <div
            data-testid="profit-tooltip-row"
            data-series="actual"
            className="flex items-center justify-between gap-4"
          >
            <span className="text-slate-600 dark:text-slate-300 flex items-center gap-1.5">
              <span className="h-2 w-2 rounded-full bg-[#34d399] shrink-0" />
              <span>{realizedLabel}:</span>
            </span>
            <span
              className={`font-semibold ${
                pt.realizedPnl >= 0
                  ? 'text-emerald-600 dark:text-emerald-400'
                  : 'text-rose-600 dark:text-rose-400'
              }`}
            >
              {fmtSignedUsd(pt.realizedPnl)}
            </span>
          </div>
        )}

        {showForecast &&
          (hasRealMtm ? (
            <div data-testid="profit-tooltip-row" data-series="forecast" className="space-y-0.5">
              <div className="flex items-center justify-between gap-4">
                <span className="text-slate-600 dark:text-slate-300 flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-full bg-[#38bdf8] shrink-0" />
                  <span>{totalProfitLabel}:</span>
                </span>
                <span
                  className={`font-semibold ${
                    pt.mtmPnl! >= 0
                      ? 'text-blue-600 dark:text-sky-300'
                      : 'text-rose-600 dark:text-rose-400'
                  }`}
                >
                  {fmtSignedUsd(pt.mtmPnl!)}
                </span>
              </div>
              {pt.unrealizedMtm !== null && Number.isFinite(pt.unrealizedMtm) && (
                <div
                  data-testid="profit-tooltip-unrealized"
                  className="pl-3.5 flex items-center justify-between gap-3 text-[10.5px] text-slate-500 dark:text-slate-400"
                >
                  <span>{inPlayAtTimeLabel}:</span>
                  <span
                    className={`font-medium ${
                      pt.unrealizedMtm > 0.004
                        ? 'text-sky-600 dark:text-sky-300/90'
                        : pt.unrealizedMtm < -0.004
                          ? 'text-rose-600 dark:text-rose-400/90'
                          : 'text-slate-500 dark:text-slate-400'
                    }`}
                  >
                    {fmtSignedUsd(pt.unrealizedMtm)}
                  </span>
                </div>
              )}
            </div>
          ) : (
            <div
              data-testid="profit-tooltip-mtm-missing"
              className="flex items-center gap-1.5 text-[11px] text-slate-400 dark:text-slate-400/80 italic"
            >
              <span className="h-2 w-2 rounded-full border border-sky-400/60 shrink-0" />
              <span>{mtmNotRecordedLabel}</span>
            </div>
          ))}
      </div>
      {pt.eventNote && (
        <div className="mt-2 pt-1.5 border-t border-slate-200/70 dark:border-white/10 text-[10.5px] font-medium text-slate-600 dark:text-slate-300 leading-snug">
          {pt.eventNote}
        </div>
      )}
    </div>
  );
};

interface RightEndBadgesProps {
  data: ProfitCurvePoint[];
  isDark: boolean;
  showForecast: boolean;
  showActual: boolean;
  chartSpan: number;
  isEmpty?: boolean;
  offset?: { left: number; top: number; width: number; height: number };
  yAxisMap?: Record<string, { scale?: (val: number) => number }>;
}

const RightEndValueBadges: React.FC<RightEndBadgesProps> = ({
  data,
  isDark,
  showForecast,
  showActual,
  chartSpan,
  isEmpty = false,
  offset,
  yAxisMap,
}) => {
  if (!data.length || !offset || !yAxisMap) return null;
  const firstYAxis = Object.values(yAxisMap)[0];
  const yScale = firstYAxis?.scale;
  if (typeof yScale !== 'function') return null;

  const last = data[data.length - 1];
  const endX = offset.left + offset.width;

  const hasBlueVal = showForecast && last.mtmPnl !== null && Number.isFinite(last.mtmPnl);
  const rawBlueY = hasBlueVal ? yScale(last.mtmPnl!) : null;
  const rawGreenY = showActual ? yScale(last.realizedPnl) : null;

  const pillX = endX + 12;
  const pillH = 22;

  if (isEmpty) {
    const zeroY = yScale(0);
    if (!Number.isFinite(zeroY)) return null;
    const pillW = 50;
    return (
      <g className="pointer-events-none">
        <circle
          cx={endX}
          cy={zeroY}
          r={4}
          fill={isDark ? '#fb7185' : '#e11d48'}
          stroke={isDark ? '#f8fafc' : '#ffffff'}
          strokeWidth={1.5}
        />
        <rect
          x={pillX}
          y={zeroY - pillH / 2}
          width={pillW}
          height={pillH}
          rx={11}
          fill={isDark ? 'rgba(30, 41, 59, 0.86)' : 'rgba(248, 250, 252, 0.96)'}
          stroke={isDark ? 'rgba(244, 63, 94, 0.45)' : 'rgba(225, 29, 72, 0.35)'}
          strokeWidth={1}
        />
        <text
          x={pillX + pillW / 2}
          y={zeroY + 0.5}
          textAnchor="middle"
          dominantBaseline="central"
          fill={isDark ? '#fda4af' : '#be123c'}
          fontSize={11}
          fontWeight={700}
          style={{ fontVariantNumeric: 'tabular-nums' }}
        >
          $0
        </text>
      </g>
    );
  }

  const validBlue = rawBlueY !== null && Number.isFinite(rawBlueY);
  const validGreen = rawGreenY !== null && Number.isFinite(rawGreenY);
  if (!validBlue && !validGreen) return null;

  const minGap = 26;
  const minY = offset.top + 11;
  const maxY = offset.top + offset.height - 11;

  let blueY = validBlue ? Math.max(minY, Math.min(maxY, rawBlueY!)) : null;
  let greenY = validGreen ? Math.max(minY, Math.min(maxY, rawGreenY!)) : null;

  if (blueY !== null && greenY !== null && Math.abs(blueY - greenY) < minGap) {
    const mid = (blueY + greenY) / 2;
    if (blueY <= greenY) {
      blueY = mid - minGap / 2;
      greenY = mid + minGap / 2;
    } else {
      greenY = mid - minGap / 2;
      blueY = mid + minGap / 2;
    }
    blueY = Math.max(minY, Math.min(maxY, blueY));
    greenY = Math.max(minY, Math.min(maxY, greenY));
    if (Math.abs(blueY - greenY) < minGap) {
      if (blueY <= greenY) {
        greenY = Math.min(maxY, blueY + minGap);
        blueY = Math.max(minY, greenY - minGap);
      } else {
        blueY = Math.min(maxY, greenY + minGap);
        greenY = Math.max(minY, blueY - minGap);
      }
    }
  }

  const pills = [
    ...(validBlue && blueY !== null
      ? [
          {
            key: 'blue',
            dotY: rawBlueY!,
            pillY: blueY,
            label: formatChartBadgeUsd(last.mtmPnl!, chartSpan),
            dotColor: isDark ? '#38bdf8' : '#2563eb',
            haloColor: '#38bdf8',
            fill: isDark ? 'rgba(14, 24, 48, 0.86)' : 'rgba(239, 246, 255, 0.94)',
            stroke: isDark ? 'rgba(56, 189, 248, 0.45)' : 'rgba(59, 130, 246, 0.42)',
            textColor: isDark ? '#7dd3fc' : '#1d4ed8',
          },
        ]
      : []),
    ...(validGreen && greenY !== null
      ? [
          {
            key: 'green',
            dotY: rawGreenY!,
            pillY: greenY,
            label: formatChartBadgeUsd(last.realizedPnl, chartSpan),
            dotColor: isDark ? '#34d399' : '#059669',
            haloColor: '#10b981',
            fill: isDark ? 'rgba(10, 32, 30, 0.86)' : 'rgba(236, 253, 245, 0.94)',
            stroke: isDark ? 'rgba(52, 211, 153, 0.45)' : 'rgba(16, 185, 129, 0.42)',
            textColor: isDark ? '#6ee7b7' : '#047857',
          },
        ]
      : []),
  ];

  return (
    <g className="pointer-events-none">
      {pills.map((p) => {
        const pillW = Math.max(54, p.label.length * 7.2 + 16);
        return (
          <g key={p.key}>
            {/* Subtle connector if collision avoidance shifted the badge */}
            {Math.abs(p.pillY - p.dotY) > 3 && (
              <line
                x1={endX + 5}
                y1={p.dotY}
                x2={pillX}
                y2={p.pillY}
                stroke={p.stroke}
                strokeWidth={1}
                strokeDasharray="2 2"
              />
            )}
            {/* Soft endpoint aura + crisp center dot */}
            <circle cx={endX} cy={p.dotY} r={8.5} fill={p.haloColor} opacity={isDark ? 0.25 : 0.16} />
            <circle
              cx={endX}
              cy={p.dotY}
              r={4}
              fill={p.dotColor}
              stroke={isDark ? '#f8fafc' : '#ffffff'}
              strokeWidth={1.6}
            />
            {/* Compact tabular pill badge */}
            <rect
              x={pillX}
              y={p.pillY - pillH / 2}
              width={pillW}
              height={pillH}
              rx={11}
              fill={p.fill}
              stroke={p.stroke}
              strokeWidth={1}
            />
            <text
              x={pillX + pillW / 2}
              y={p.pillY + 0.5}
              textAnchor="middle"
              dominantBaseline="central"
              fill={p.textColor}
              fontSize={11}
              fontWeight={700}
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {p.label}
            </text>
          </g>
        );
      })}
    </g>
  );
};

export const PortfolioProfitChart: React.FC<PortfolioProfitChartProps> = ({
  data,
  theme,
  totalProfitLabel,
  realizedLabel,
  inPlayAtTimeLabel = 'в игре на тот момент',
  mtmNotRecordedLabel = 'MTM-снимок не велся',
  showForecast = true,
  showActual = true,
  isEmpty = false,
  emptyLabel,
}) => {
  const rawUid = useId();
  const uid = rawUid.replace(/[^a-zA-Z0-9_-]/g, '');
  const isDark = theme === 'dark';
  const gridColor = isDark ? 'rgba(255, 255, 255, 0.045)' : 'rgba(15, 23, 42, 0.055)';
  const zeroLineColor = isDark ? 'rgba(244, 63, 94, 0.60)' : 'rgba(225, 29, 72, 0.55)';
  const zeroTickColor = isDark ? '#fb7185' : '#e11d48';
  const negativeZoneFill = isDark ? 'rgba(244, 63, 94, 0.045)' : 'rgba(225, 29, 72, 0.04)';
  const axisColor = isDark ? '#94a3b8' : '#64748b';

  const yScale = useMemo(() => {
    if (isEmpty || data.length === 0) return computeNiceYTicks(0, 0);
    let min = Infinity;
    let max = -Infinity;
    for (const d of data) {
      if (showForecast && d.mtmPnl !== null && Number.isFinite(d.mtmPnl)) {
        if (d.mtmPnl < min) min = d.mtmPnl;
        if (d.mtmPnl > max) max = d.mtmPnl;
      }
      if (showActual && Number.isFinite(d.realizedPnl)) {
        if (d.realizedPnl < min) min = d.realizedPnl;
        if (d.realizedPnl > max) max = d.realizedPnl;
      }
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) return computeNiceYTicks(0, 0);
    return computeNiceYTicks(min, max);
  }, [data, showForecast, showActual, isEmpty]);

  const chartSpan = yScale.domain[1] - yScale.domain[0];

  const rightMargin = useMemo(() => {
    if (isEmpty || !data.length) return 74;
    const last = data[data.length - 1];
    const bLen =
      showForecast && last.mtmPnl !== null
        ? formatChartBadgeUsd(last.mtmPnl, chartSpan).length
        : 0;
    const gLen = showActual ? formatChartBadgeUsd(last.realizedPnl, chartSpan).length : 0;
    const maxLen = Math.max(bLen, gLen, 4);
    return Math.max(78, Math.ceil(maxLen * 7.4 + 30));
  }, [data, showForecast, showActual, chartSpan, isEmpty]);

  // For dense 10-min intraday or 30d series, pick ~6-7 evenly spaced unique labels + last "Now"
  const explicitXTicks = useMemo(() => {
    if (data.length < 18) return undefined;
    const step = Math.max(2, Math.floor((data.length - 1) / 6));
    const picked: string[] = [];
    for (let i = 0; i < data.length - 1; i += step) {
      if (data.length - 1 - i >= Math.max(2, Math.floor(step * 0.5))) {
        const lbl = data[i].label;
        if (!picked.includes(lbl)) picked.push(lbl);
      }
    }
    const lastLabel = data[data.length - 1]?.label;
    if (lastLabel && !picked.includes(lastLabel)) {
      picked.push(lastLabel);
    }
    return picked;
  }, [data]);

  const renderYAxisTick = (props: {
    x?: number;
    y?: number;
    payload?: { value?: number };
  }) => {
    const x = props.x ?? 0;
    const y = props.y ?? 0;
    const val = Number(props.payload?.value ?? 0);
    const isZero = Math.abs(val) < 1e-9;
    return (
      <text
        x={x - 4}
        y={y + 4}
        textAnchor="end"
        fill={isZero ? zeroTickColor : axisColor}
        fontSize={11}
        fontWeight={isZero ? 700 : 400}
        style={{ fontVariantNumeric: 'tabular-nums' }}
      >
        {formatChartYAxisTick(val, yScale.decimals)}
      </text>
    );
  };

  return (
    <div className="relative h-full w-full">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{ top: 16, right: rightMargin, left: 4, bottom: 8 }}>
          <defs>
            {/* Soft vertical gradient fills (22% -> 0% dark, 14% -> 0% light) */}
            <linearGradient id={`forecastBlueArea-${uid}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#3b82f6" stopOpacity={isDark ? 0.22 : 0.14} />
              <stop offset="65%" stopColor="#2563eb" stopOpacity={isDark ? 0.04 : 0.03} />
              <stop offset="100%" stopColor="#2563eb" stopOpacity={0} />
            </linearGradient>

            <linearGradient id={`actualEmeraldArea-${uid}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#10b981" stopOpacity={isDark ? 0.20 : 0.12} />
              <stop offset="65%" stopColor="#059669" stopOpacity={isDark ? 0.04 : 0.025} />
              <stop offset="100%" stopColor="#059669" stopOpacity={0} />
            </linearGradient>

            {/* Horizontal multi-stop gradients along each sharp core curve */}
            <linearGradient id={`forecastCoreStroke-${uid}`} x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor="#2563eb" />
              <stop offset="55%" stopColor="#3b82f6" />
              <stop offset="100%" stopColor="#38bdf8" />
            </linearGradient>

            <linearGradient id={`actualCoreStroke-${uid}`} x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor="#059669" />
              <stop offset="55%" stopColor="#10b981" />
              <stop offset="100%" stopColor="#34d399" />
            </linearGradient>

            {/* Pure diffused halo filter ONLY for the bottom aura pass (never blurs the top core!) */}
            <filter
              id={`mainHaloBlurDark-${uid}`}
              filterUnits="userSpaceOnUse"
              x="-80"
              y="-80"
              width="2400"
              height="700"
            >
              <feGaussianBlur stdDeviation="6" />
            </filter>

            <filter
              id={`mainHaloBlurLight-${uid}`}
              filterUnits="userSpaceOnUse"
              x="-80"
              y="-80"
              width="2400"
              height="700"
            >
              <feGaussianBlur stdDeviation="4" />
            </filter>
          </defs>

          {/* Ultra-delicate 2D dashed grid (horizontal + vertical) */}
          <CartesianGrid
            stroke={gridColor}
            strokeDasharray="3 6"
            horizontal={true}
            vertical={true}
          />

          {/* Subtle negative-zone shading below $0 whenever drawdown reaches below zero */}
          {!isEmpty && yScale.domain[0] < 0 && (
            <ReferenceArea
              y1={yScale.domain[0]}
              y2={0}
              fill={negativeZoneFill}
              fillOpacity={1}
              stroke="none"
              ifOverflow="hidden"
            />
          )}

          {/* Distinct red dashed $0 baseline */}
          <ReferenceLine
            y={0}
            stroke={zeroLineColor}
            strokeDasharray="5 5"
            strokeWidth={1.5}
          />

          <XAxis
            dataKey="label"
            ticks={explicitXTicks}
            tick={{ fill: axisColor, fontSize: 11 }}
            axisLine={false}
            tickLine={false}
            interval={explicitXTicks ? 0 : 'preserveStartEnd'}
            minTickGap={22}
            dy={6}
          />

          <YAxis
            domain={yScale.domain}
            ticks={yScale.ticks}
            tick={renderYAxisTick}
            axisLine={false}
            tickLine={false}
            width={yScale.decimals > 0 ? 58 : 52}
          />

          <Tooltip
            cursor={{
              stroke: isDark ? 'rgba(255, 255, 255, 0.20)' : 'rgba(15, 23, 42, 0.18)',
              strokeWidth: 1.1,
              strokeDasharray: '3 3',
            }}
            content={
              <ProfitGlassTooltip
                totalProfitLabel={totalProfitLabel}
                realizedLabel={realizedLabel}
                inPlayAtTimeLabel={inPlayAtTimeLabel}
                mtmNotRecordedLabel={mtmNotRecordedLabel}
                showForecast={showForecast}
                showActual={showActual}
              />
            }
          />

          {/* LAYER 1 (Bottom): Soft diffused glow halo + gentle area fill */}
          {!isEmpty && showForecast && (
            <Area
              type="monotone"
              dataKey="mtmPnl"
              connectNulls={false}
              stroke={`url(#forecastCoreStroke-${uid})`}
              strokeWidth={isDark ? 7 : 5}
              strokeOpacity={isDark ? 0.45 : 0.18}
              strokeLinecap="round"
              strokeLinejoin="round"
              fill={`url(#forecastBlueArea-${uid})`}
              filter={isDark ? `url(#mainHaloBlurDark-${uid})` : `url(#mainHaloBlurLight-${uid})`}
              dot={false}
              activeDot={false}
              tooltipType="none"
              isAnimationActive={false}
            />
          )}

          {!isEmpty && showActual && (
            <Area
              type="monotone"
              dataKey="realizedPnl"
              stroke={`url(#actualCoreStroke-${uid})`}
              strokeWidth={isDark ? 7 : 5}
              strokeOpacity={isDark ? 0.45 : 0.18}
              strokeLinecap="round"
              strokeLinejoin="round"
              fill={`url(#actualEmeraldArea-${uid})`}
              filter={isDark ? `url(#mainHaloBlurDark-${uid})` : `url(#mainHaloBlurLight-${uid})`}
              dot={false}
              activeDot={false}
              tooltipType="none"
              isAnimationActive={false}
            />
          )}

          {/* LAYER 2 (Top): Razor-sharp unblurred 3px vector cores */}
          {!isEmpty && showForecast && (
            <Area
              type="monotone"
              dataKey="mtmPnl"
              connectNulls={false}
              stroke={`url(#forecastCoreStroke-${uid})`}
              strokeWidth={3}
              strokeLinecap="round"
              strokeLinejoin="round"
              fill="none"
              dot={false}
              activeDot={{
                r: 5.5,
                fill: isDark ? '#38bdf8' : '#2563eb',
                stroke: '#ffffff',
                strokeWidth: 2,
              }}
              isAnimationActive={false}
            />
          )}

          {!isEmpty && showActual && (
            <Area
              type="monotone"
              dataKey="realizedPnl"
              stroke={`url(#actualCoreStroke-${uid})`}
              strokeWidth={3}
              strokeLinecap="round"
              strokeLinejoin="round"
              fill="none"
              dot={false}
              activeDot={{
                r: 5.5,
                fill: isDark ? '#34d399' : '#059669',
                stroke: '#ffffff',
                strokeWidth: 2,
              }}
              isAnimationActive={false}
            />
          )}

          {/* Empty state subtle flat $0 line so Tooltip still tracks cleanly without visual clutter */}
          {isEmpty && (
            <Area
              type="monotone"
              dataKey="realizedPnl"
              stroke="transparent"
              fill="none"
              dot={false}
              activeDot={{
                r: 4,
                fill: isDark ? '#fb7185' : '#e11d48',
                stroke: '#ffffff',
                strokeWidth: 1.5,
              }}
              isAnimationActive={false}
            />
          )}

          {/* Right-edge glowing endpoint dots + collision-avoided value pill badges */}
          <Customized
            component={(props: any) => (
              <RightEndValueBadges
                data={data}
                isDark={isDark}
                showForecast={showForecast}
                showActual={showActual}
                chartSpan={chartSpan}
                isEmpty={isEmpty}
                offset={props.offset}
                yAxisMap={props.yAxisMap}
              />
            )}
          />
        </AreaChart>
      </ResponsiveContainer>

      {isEmpty && emptyLabel && (
        <div
          data-testid="chart-empty-state"
          className="pointer-events-none absolute inset-0 flex items-center justify-center pb-10"
        >
          <div className="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full text-xs font-medium bg-white/85 dark:bg-slate-900/75 text-slate-600 dark:text-slate-300 border border-slate-300/70 dark:border-white/15 backdrop-blur-md shadow-sm">
            <span className="h-2 w-2 rounded-full bg-violet-400 animate-pulse shrink-0" />
            <span>{emptyLabel}</span>
          </div>
        </div>
      )}
    </div>
  );
};

/* ============================================================================
   2. DEALS BAR CHART (2 clean series: New #3B82F6 + Closed #10B981, no gray box)
   ============================================================================ */

interface DailyDealsBarChartProps {
  data: DailyDealBarPoint[];
  theme: 'dark' | 'light';
  newDealsLabel: string;
  closedDealsLabel: string;
  totalDealsLabel: string;
  turnoverLabel?: string;
  payoutsLabel?: string;
  resultLabel?: string;
  isEmpty?: boolean;
  emptyLabel?: string;
}

const DealsGlassTooltip: React.FC<{
  active?: boolean;
  payload?: Array<{ payload: DailyDealBarPoint; type?: string }>;
  newDealsLabel: string;
  closedDealsLabel: string;
  totalDealsLabel: string;
  turnoverLabel?: string;
  payoutsLabel?: string;
  resultLabel?: string;
}> = ({
  active,
  payload,
  newDealsLabel,
  closedDealsLabel,
  totalDealsLabel,
  turnoverLabel = 'Оборот',
  payoutsLabel = 'Выплаты',
  resultLabel = 'Результат',
}) => {
  if (!active || !payload || payload.length === 0) return null;
  const visibleEntry = payload.find((entry) => entry.type !== 'none') ?? payload[0];
  const pt = visibleEntry?.payload;
  if (!pt) return null;

  const rows = [
    {
      key: 'buys',
      tieOrder: 0,
      label: newDealsLabel,
      value: pt.buys,
      dotClass: 'bg-[#3b82f6]',
      valueClass: 'text-slate-900 dark:text-white',
    },
    {
      key: 'closes',
      tieOrder: 1,
      label: closedDealsLabel,
      value: pt.closes,
      dotClass: 'bg-[#10b981]',
      valueClass: 'text-emerald-600 dark:text-emerald-400',
    },
  ].sort((a, b) => (b.value !== a.value ? b.value - a.value : a.tieOrder - b.tieOrder));

  const showFinancialDetails =
    pt.turnoverUsd > 0 || pt.payoutUsd > 0 || pt.closes > 0 || pt.wins + pt.losses > 0;

  return (
    <div
      data-testid="deals-tooltip"
      className="glass-dropdown px-3.5 py-2.5 text-xs tabular-nums min-w-[186px]"
    >
      <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400 mb-2">
        {pt.tooltipLabel}
      </div>
      <div className="space-y-1.5">
        {rows.map((row) => (
          <div
            key={row.key}
            data-testid="deals-tooltip-row"
            data-series={row.key}
            className="flex items-center justify-between gap-4"
          >
            <span className="text-slate-600 dark:text-slate-300 flex items-center gap-1.5">
              <span className={`h-2 w-2 rounded-full ${row.dotClass}`} />
              {row.label}
            </span>
            <span className={`font-semibold ${row.valueClass}`}>
              {row.value}
              {row.key === 'closes' && pt.wins + pt.losses > 0 && (
                <span className="ml-1 text-[10px] font-medium text-slate-500 dark:text-slate-400">
                  ({pt.wins}W/{pt.losses}L)
                </span>
              )}
            </span>
          </div>
        ))}
      </div>

      {showFinancialDetails && (
        <div className="mt-2 pt-1.5 border-t border-slate-200/70 dark:border-white/10 space-y-1 text-[11px]">
          {pt.turnoverUsd > 0 && (
            <div className="flex items-center justify-between gap-4">
              <span className="text-slate-500 dark:text-slate-400">{turnoverLabel}</span>
              <span className="font-semibold text-slate-800 dark:text-slate-100">
                {fmtUsd(pt.turnoverUsd)}
              </span>
            </div>
          )}
          {pt.payoutUsd > 0 && (
            <div className="flex items-center justify-between gap-4">
              <span className="text-slate-500 dark:text-slate-400">{payoutsLabel}</span>
              <span className="font-semibold text-slate-800 dark:text-slate-100">
                {fmtUsd(pt.payoutUsd)}
              </span>
            </div>
          )}
          {pt.closes > 0 && (
            <div className="flex items-center justify-between gap-4">
              <span className="text-slate-500 dark:text-slate-400">{resultLabel}</span>
              <span className={`font-semibold ${pnlColorClass(pt.realizedPnlUsd)}`}>
                {fmtSignedUsd(pt.realizedPnlUsd)}
              </span>
            </div>
          )}
        </div>
      )}

      <div className="mt-2 pt-1.5 border-t border-slate-200/70 dark:border-white/10 flex items-center justify-between gap-4">
        <span className="text-[11px] text-slate-500 dark:text-slate-400">{totalDealsLabel}</span>
        <span className="font-semibold text-blue-600 dark:text-blue-400">{pt.totalDeals}</span>
      </div>
    </div>
  );
};

export const DailyDealsBarChart: React.FC<DailyDealsBarChartProps> = ({
  data,
  theme,
  newDealsLabel,
  closedDealsLabel,
  totalDealsLabel,
  turnoverLabel,
  payoutsLabel,
  resultLabel,
  isEmpty = false,
  emptyLabel,
}) => {
  const isDark = theme === 'dark';
  const gridColor = isDark ? 'rgba(255, 255, 255, 0.045)' : 'rgba(15, 23, 42, 0.055)';
  const axisColor = isDark ? '#94a3b8' : '#64748b';
  const barSize = data.length > 20 ? 6 : data.length > 12 ? 11 : 18;

  const explicitXTicks = useMemo(() => {
    if (data.length < 18) return undefined;
    const step = data.length >= 25 ? 5 : 4;
    const picked: string[] = [];
    for (let i = 0; i < data.length - 1; i += step) {
      if (data.length - 1 - i >= 2) {
        picked.push(data[i].label);
      }
    }
    const lastLabel = data[data.length - 1]?.label;
    if (lastLabel && !picked.includes(lastLabel)) {
      picked.push(lastLabel);
    }
    return picked;
  }, [data]);

  return (
    <div className="flex flex-col h-full">
      <div className="relative flex-1 min-h-0">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} barGap={data.length > 20 ? 2 : 4} margin={{ top: 10, right: 14, left: 0, bottom: 2 }}>
            <CartesianGrid stroke={gridColor} strokeDasharray="3 6" vertical={false} />

            <XAxis
              dataKey="label"
              ticks={explicitXTicks}
              tick={{ fill: axisColor, fontSize: 11 }}
              axisLine={false}
              tickLine={false}
              interval={explicitXTicks ? 0 : 'preserveStartEnd'}
              minTickGap={16}
              dy={6}
            />

            <YAxis
              allowDecimals={false}
              domain={[0, (dataMax: number) => Math.max(4, Math.ceil(dataMax * 1.15))]}
              tick={{ fill: axisColor, fontSize: 11 }}
              axisLine={false}
              tickLine={false}
              width={36}
            />

            <Tooltip
              cursor={{
                fill: isDark ? 'rgba(255, 255, 255, 0.03)' : 'rgba(15, 23, 42, 0.04)',
                radius: 8,
              }}
              content={
                <DealsGlassTooltip
                  newDealsLabel={newDealsLabel}
                  closedDealsLabel={closedDealsLabel}
                  totalDealsLabel={totalDealsLabel}
                  turnoverLabel={turnoverLabel}
                  payoutsLabel={payoutsLabel}
                  resultLabel={resultLabel}
                />
              }
            />

            <Bar
              dataKey="buys"
              barSize={barSize}
              radius={[6, 6, 0, 0]}
              fill="#3b82f6"
              isAnimationActive={false}
            />
            <Bar
              dataKey="closes"
              barSize={barSize}
              radius={[6, 6, 0, 0]}
              fill="#10b981"
              isAnimationActive={false}
            />
          </BarChart>
        </ResponsiveContainer>

        {isEmpty && emptyLabel && (
          <div
            data-testid="chart-empty-state-deals"
            className="pointer-events-none absolute inset-0 flex items-center justify-center pb-4"
          >
            <div className="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full text-xs font-medium bg-white/85 dark:bg-slate-900/75 text-slate-600 dark:text-slate-300 border border-slate-300/70 dark:border-white/15 backdrop-blur-md shadow-sm">
              <span className="h-2 w-2 rounded-full bg-violet-400 animate-pulse shrink-0" />
              <span>{emptyLabel}</span>
            </div>
          </div>
        )}
      </div>

      <div className="mt-2 pt-1 flex items-center justify-center sm:justify-start gap-5 text-[11px] font-medium text-slate-600 dark:text-slate-400">
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-[#3b82f6]" />
          <span>{newDealsLabel}</span>
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-[#10b981]" />
          <span>{closedDealsLabel}</span>
        </span>
      </div>
    </div>
  );
};

/* ============================================================================
   2B. REUSABLE FULL-SIZE INTERACTIVE DYNAMICS CARD
       Shared by Overview ("Динамика портфеля") & BotDetail ("Динамика стратегии")
   ============================================================================ */

export interface DynamicsChartCardProps {
  title: string;
  theme: 'dark' | 'light';
  period: ChartPeriod;
  onPeriodChange: (period: ChartPeriod) => void;
  profitWindow: ProfitSeriesResult;
  activitySeries: DailyDealBarPoint[];
  showTradeSummaryPill?: boolean;
  testId?: string;
}

function fmtAdaptiveUsd(value: number): string {
  return fmtUsd(value, Math.abs(value) < 100 ? 2 : 0);
}

export const DynamicsChartCard: React.FC<DynamicsChartCardProps> = ({
  title,
  theme,
  period,
  onPeriodChange,
  profitWindow,
  activitySeries,
  showTradeSummaryPill = false,
  testId = 'dynamics-chart-card',
}) => {
  const { t, formatDeals } = useI18n();
  const [chartTab, setChartTab] = useState<'pnl' | 'trades'>('pnl');
  const [showActualLine, setShowActualLine] = useState<boolean>(true);
  const [showForecastLine, setShowForecastLine] = useState<boolean>(true);

  const toggleActualSeries = () => {
    if (showActualLine && !showForecastLine) return;
    setShowActualLine((v) => !v);
  };

  const toggleForecastSeries = () => {
    if (showForecastLine && !showActualLine) return;
    setShowForecastLine((v) => !v);
  };

  const periodStats = useMemo(() => summarizeActivitySeries(activitySeries), [activitySeries]);

  const periodCaptionMap: Record<ChartPeriod, string> = {
    today: t.overview.forPeriodToday,
    '24h': t.overview.forPeriod24h,
    '7d': t.overview.forPeriod7d,
    '30d': t.overview.forPeriod30d,
    all: t.overview.forPeriodAll,
  };
  const activePeriodCaption = periodCaptionMap[period];
  const chartRealizedLegendLabel = t.overview.realizedSeries;
  const chartTotalLegendLabel = t.overview.totalProfitSeries;

  const periodOptions: Array<{ key: ChartPeriod; label: string }> = [
    { key: 'today', label: t.overview.periodToday },
    { key: '24h', label: t.overview.period24h },
    { key: '7d', label: t.overview.period7d },
    { key: '30d', label: t.overview.period30d },
    { key: 'all', label: t.overview.periodAll },
  ];

  const isEmpty = !profitWindow.hasActivity;

  return (
    <section
      data-testid={testId}
      className="glass-card glass-card-hover p-4 sm:p-6 min-w-0 overflow-hidden"
    >
      <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-3.5 sm:gap-4 mb-4">
        {/* Left: Title + Large Hero Metric + Inline Trend % */}
        <div className="min-w-0">
          <h2 className="text-xs font-medium text-slate-500 dark:text-slate-400">{title}</h2>
          <div className="mt-1.5 flex items-baseline gap-2.5 flex-wrap tabular-nums">
            {chartTab === 'pnl' ? (
              <>
                <span
                  data-testid={`${testId}-hero-pnl`}
                  className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white leading-none"
                >
                  {fmtSignedUsd(profitWindow.periodMtmDeltaUsd)}
                </span>
                <span
                  data-testid={`${testId}-hero-pct`}
                  className={`inline-flex items-center gap-0.5 text-xs font-semibold ${
                    profitWindow.periodMtmDeltaUsd >= 0
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-rose-600 dark:text-rose-400'
                  }`}
                >
                  {profitWindow.periodMtmDeltaUsd >= 0 ? (
                    <ArrowUpRight size={14} strokeWidth={2.4} />
                  ) : (
                    <ArrowDownRight size={14} strokeWidth={2.4} />
                  )}
                  {fmtSignedPct(profitWindow.periodMtmDeltaPct)}
                </span>
                <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
                  · {activePeriodCaption} · {t.overview.totalWithFact}
                </span>
              </>
            ) : (
              <>
                <span
                  data-testid={`${testId}-hero-deals`}
                  className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white leading-none"
                >
                  {formatDeals(periodStats.totalDeals)}
                </span>
                <span className="text-xs font-medium text-slate-500 dark:text-slate-400">
                  {activePeriodCaption}
                </span>
              </>
            )}
          </div>
        </div>

        {/* Right: Dual Compact Segmented Switchers (Mode + 5 Periods) */}
        <div className="flex flex-wrap items-center gap-2 max-w-full">
          <div className="inline-flex items-center p-0.5 rounded-xl bg-slate-200/70 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs shrink-0">
            <button
              type="button"
              data-testid={`${testId}-mode-pnl`}
              onClick={() => setChartTab('pnl')}
              className={`px-2.5 sm:px-3 py-1.5 rounded-[10px] font-medium transition-all focus:outline-none ${
                chartTab === 'pnl'
                  ? 'bg-white dark:bg-white/[0.12] text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
              }`}
            >
              {t.overview.tabProfit}
            </button>
            <button
              type="button"
              data-testid={`${testId}-mode-trades`}
              onClick={() => setChartTab('trades')}
              className={`px-2.5 sm:px-3 py-1.5 rounded-[10px] font-medium transition-all focus:outline-none ${
                chartTab === 'trades'
                  ? 'bg-white dark:bg-white/[0.12] text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
              }`}
            >
              {t.overview.tabDealsShort}
            </button>
          </div>

          <div className="inline-flex items-center p-0.5 rounded-xl bg-slate-200/70 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs tabular-nums max-w-full">
            {periodOptions.map((opt) => (
              <button
                key={opt.key}
                type="button"
                data-testid={`${testId}-period-${opt.key}`}
                onClick={() => onPeriodChange(opt.key)}
                className={`px-2 sm:px-2.5 py-1.5 rounded-[10px] font-medium transition-all whitespace-nowrap focus:outline-none ${
                  period === opt.key
                    ? 'bg-white dark:bg-white/[0.12] text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Interactive Legend Capsules (Profit mode) + Compact Turnover / W-L Summary */}
      {chartTab === 'pnl' ? (
        <div className="flex flex-wrap items-center gap-2 sm:gap-2.5 mb-4 tabular-nums">
          <button
            type="button"
            onClick={toggleActualSeries}
            title={t.overview.clickToToggleSeries}
            aria-pressed={showActualLine}
            className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-full border text-xs transition-all focus:outline-none ${
              showActualLine
                ? 'bg-emerald-500/10 dark:bg-emerald-500/[0.10] border-emerald-500/30 opacity-100'
                : 'bg-slate-200/40 dark:bg-white/[0.03] border-slate-300/50 dark:border-white/10 opacity-45 hover:opacity-75'
            }`}
          >
            <span className="h-2 w-2 rounded-full bg-[#10b981] shadow-[0_0_8px_rgba(16,185,129,0.85)] shrink-0" />
            <span className="text-slate-600 dark:text-slate-300 font-medium">
              {chartRealizedLegendLabel}:
            </span>
            <span className={`font-bold ${pnlColorClass(profitWindow.periodRealizedDeltaUsd)}`}>
              {fmtSignedUsd(profitWindow.periodRealizedDeltaUsd)}
            </span>
          </button>

          <button
            type="button"
            onClick={toggleForecastSeries}
            title={t.overview.clickToToggleSeries}
            aria-pressed={showForecastLine}
            className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-full border text-xs transition-all focus:outline-none ${
              showForecastLine
                ? 'bg-blue-500/10 dark:bg-blue-500/[0.10] border-blue-500/30 opacity-100'
                : 'bg-slate-200/40 dark:bg-white/[0.03] border-slate-300/50 dark:border-white/10 opacity-45 hover:opacity-75'
            }`}
          >
            <span className="h-2 w-2 rounded-full bg-[#3b82f6] shadow-[0_0_8px_rgba(59,130,246,0.85)] shrink-0" />
            <span className="text-slate-600 dark:text-slate-300 font-medium">
              {chartTotalLegendLabel}:
            </span>
            <span
              className={`font-bold ${
                profitWindow.periodMtmDeltaUsd >= 0
                  ? 'text-blue-600 dark:text-sky-300'
                  : 'text-rose-600 dark:text-rose-400'
              }`}
            >
              {fmtSignedUsd(profitWindow.periodMtmDeltaUsd)}
            </span>
          </button>

          {showTradeSummaryPill && (
            <div
              data-testid={`${testId}-turnover-pill`}
              className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5 px-3 py-1.5 rounded-full border text-[11.5px] bg-white/55 dark:bg-white/[0.045] border-slate-300/60 dark:border-white/10 text-slate-600 dark:text-slate-300"
            >
              <span>
                {t.overview.turnoverShort}:{' '}
                <strong className="font-semibold text-slate-800 dark:text-slate-100">
                  {fmtAdaptiveUsd(periodStats.turnoverUsd)}
                </strong>
              </span>
              {periodStats.payoutUsd > 0 && (
                <>
                  <span className="opacity-40">·</span>
                  <span>
                    {t.overview.payoutsShort}:{' '}
                    <strong className="font-semibold text-slate-800 dark:text-slate-100">
                      {fmtAdaptiveUsd(periodStats.payoutUsd)}
                    </strong>
                  </span>
                </>
              )}
              <span className="opacity-40">·</span>
              <span>
                {t.overview.closedCountShort}:{' '}
                <strong className="font-semibold text-slate-800 dark:text-slate-100">
                  {periodStats.closes}
                </strong>
                {periodStats.wins + periodStats.losses > 0 && (
                  <span className="ml-1">
                    (
                    <span className="text-emerald-600 dark:text-emerald-400 font-semibold">
                      {periodStats.wins}W
                    </span>
                    /
                    <span className="text-rose-600 dark:text-rose-400 font-semibold">
                      {periodStats.losses}L
                    </span>
                    )
                  </span>
                )}
              </span>
            </div>
          )}
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2 mb-4 tabular-nums">
          <div className="inline-flex flex-wrap items-center gap-x-2.5 gap-y-0.5 px-3 py-1.5 rounded-full border text-[11.5px] bg-white/55 dark:bg-white/[0.045] border-slate-300/60 dark:border-white/10 text-slate-600 dark:text-slate-300">
            <span>
              {t.overview.turnoverShort}:{' '}
              <strong className="font-semibold text-slate-800 dark:text-slate-100">
                {fmtAdaptiveUsd(periodStats.turnoverUsd)}
              </strong>
            </span>
            <span className="opacity-40">·</span>
            <span>
              {t.overview.payoutsShort}:{' '}
              <strong className="font-semibold text-slate-800 dark:text-slate-100">
                {fmtAdaptiveUsd(periodStats.payoutUsd)}
              </strong>
            </span>
            <span className="opacity-40">·</span>
            <span>
              {t.overview.closedCountShort}:{' '}
              <strong className="font-semibold text-slate-800 dark:text-slate-100">
                {periodStats.closes}
              </strong>
              {periodStats.wins + periodStats.losses > 0 && (
                <span className="ml-1">
                  (
                  <span className="text-emerald-600 dark:text-emerald-400 font-semibold">
                    {periodStats.wins}W
                  </span>
                  /
                  <span className="text-rose-600 dark:text-rose-400 font-semibold">
                    {periodStats.losses}L
                  </span>
                  )
                </span>
              )}
            </span>
            {periodStats.closes > 0 && (
              <>
                <span className="opacity-40">·</span>
                <span className={`font-bold ${pnlColorClass(periodStats.realizedPnlUsd)}`}>
                  {fmtSignedUsd(periodStats.realizedPnlUsd)}
                </span>
              </>
            )}
          </div>
        </div>
      )}

      <div className="h-[268px] w-full">
        {chartTab === 'pnl' ? (
          <PortfolioProfitChart
            data={profitWindow.points}
            theme={theme}
            totalProfitLabel={t.overview.tooltipMtmShort}
            realizedLabel={t.overview.tooltipRealizedShort}
            inPlayAtTimeLabel={t.overview.tooltipInPlayAtTime}
            mtmNotRecordedLabel={t.overview.tooltipMtmNotRecorded}
            showActual={showActualLine}
            showForecast={showForecastLine}
            isEmpty={isEmpty}
            emptyLabel={t.overview.awaitingFirstDeals}
          />
        ) : (
          <DailyDealsBarChart
            data={activitySeries}
            theme={theme}
            newDealsLabel={t.overview.newDealsSeries}
            closedDealsLabel={t.overview.closedDealsSeries}
            totalDealsLabel={t.overview.totalDealsLabel}
            turnoverLabel={t.overview.turnoverShort}
            payoutsLabel={t.overview.payoutsShort}
            resultLabel={t.overview.dealsResultLabel}
            isEmpty={isEmpty}
            emptyLabel={t.overview.awaitingFirstDeals}
          />
        )}
      </div>
    </section>
  );
};

/* ============================================================================
   3. STRATEGY CARD SPARKLINES
      - Expressive dynamic vertical scaling (~18% pad + minimum floor)
      - Crisp 2-layer neon style: diffused halo below + razor-sharp 2.75px core above
      - Clean horizontal gradient + small refined right endpoint dot
      - Calm purple-glow dashed baseline (no duplicate text inside sparkline!)
   ============================================================================ */

interface StrategySparklineProps {
  bot: BotData;
  series: StrategySparkSeries;
  theme: 'dark' | 'light';
  balanceLabel: string;
}

function getStrategyPalette(bot: BotData): { start: string; mid: string; end: string } {
  if (bot.module_type === 'poly_copy' || bot.id === 'poly_copy') {
    return { start: '#2563eb', mid: '#3b82f6', end: '#38bdf8' };
  }
  if (bot.module_type === 'poly_weather' || bot.id === 'poly_weather') {
    return { start: '#059669', mid: '#10b981', end: '#34d399' };
  }
  if (bot.module_type === 'poly_crypto' || bot.id === 'poly_crypto') {
    return { start: '#6366f1', mid: '#8b5cf6', end: '#a78bfa' };
  }
  if (bot.module_type === 'poly_sport' || bot.id === 'poly_sport') {
    return { start: '#d97706', mid: '#f59e0b', end: '#fbbf24' };
  }
  if (bot.module_type === 'poly_arb' || bot.id === 'poly_arb') {
    return { start: '#0d9488', mid: '#14b8a6', end: '#2dd4bf' };
  }
  if (bot.module_type === 'poly_bonds' || bot.id === 'poly_bonds') {
    return { start: '#65a30d', mid: '#84cc16', end: '#a3e635' };
  }
  if (bot.module_type === 'poly_trackers' || bot.id === 'poly_trackers') {
    return { start: '#db2777', mid: '#ec4899', end: '#f472b6' };
  }
  if (bot.module_type === 'poly_maker' || bot.id === 'poly_maker') {
    return { start: '#0891b2', mid: '#06b6d4', end: '#22d3ee' };
  }
  if (bot.module_type === 'poly_news' || bot.id === 'poly_news') {
    return { start: '#7c3aed', mid: '#8b5cf6', end: '#c084fc' };
  }
  return { start: '#2563eb', mid: bot.accent_color || '#3b82f6', end: '#38bdf8' };
}

export const StrategySparkline: React.FC<StrategySparklineProps> = ({
  bot,
  series,
  theme,
  balanceLabel,
}) => {
  const isDark = theme === 'dark';
  const palette = getStrategyPalette(bot);
  const safeId = bot.id.replace(/[^a-zA-Z0-9_-]/g, '');

  // Calm centered dashed hairline with delicate violet glow — NO duplicate text here
  // (single status caption lives in the strategy card footer for clean vertical rhythm)
  if (series.isIdle || series.points.length < 2) {
    return (
      <div className="h-[60px] mt-3 flex items-center">
        <svg viewBox="0 0 220 20" className="w-full h-5 overflow-visible" preserveAspectRatio="none">
          <defs>
            <linearGradient
              id={`idleGrad-${safeId}`}
              gradientUnits="userSpaceOnUse"
              x1="0"
              y1="10"
              x2="220"
              y2="10"
            >
              <stop offset="0%" stopColor={palette.start} stopOpacity="0.18" />
              <stop offset="50%" stopColor={palette.end} stopOpacity={isDark ? '0.62' : '0.48'} />
              <stop offset="100%" stopColor={palette.start} stopOpacity="0.22" />
            </linearGradient>
            <filter
              id={`idleHalo-${safeId}`}
              filterUnits="userSpaceOnUse"
              x="-20"
              y="-10"
              width="260"
              height="40"
            >
              <feGaussianBlur stdDeviation="2.5" />
            </filter>
          </defs>
          {isDark && (
            <line
              x1="2"
              y1="10"
              x2="218"
              y2="10"
              stroke={`url(#idleGrad-${safeId})`}
              strokeWidth="4"
              strokeOpacity="0.4"
              strokeDasharray="4 5"
              strokeLinecap="round"
              filter={`url(#idleHalo-${safeId})`}
            />
          )}
          <line
            x1="2"
            y1="10"
            x2="218"
            y2="10"
            stroke={`url(#idleGrad-${safeId})`}
            strokeWidth="1.8"
            strokeDasharray="4 5"
            strokeLinecap="round"
          />
        </svg>
      </div>
    );
  }

  const lastIdx = series.points.length - 1;
  const vals = series.points.map((p) => p.value);
  const minVal = Math.min(...vals);
  const maxVal = Math.max(...vals);
  const rawSpan = maxVal - minVal;
  // Expressive vertical scale (~18% padding) with sensible floor ($1.20) so real
  // trends pop as vivid waves without blowing up microscopic noise
  const effectiveSpan = Math.max(1.2, rawSpan);
  const pad = effectiveSpan * 0.18;

  const renderEndpointDot = (props: any) => {
    const { cx, cy, index, key } = props;
    if (index !== lastIdx || typeof cx !== 'number' || typeof cy !== 'number') {
      return <g key={key} />;
    }
    return (
      <g key={key}>
        <circle cx={cx} cy={cy} r={7} fill={palette.end} opacity={isDark ? 0.28 : 0.18} />
        <circle
          cx={cx}
          cy={cy}
          r={3.5}
          fill={isDark ? palette.end : palette.mid}
          stroke="#ffffff"
          strokeWidth={1.3}
        />
      </g>
    );
  };

  return (
    <div className="h-[60px] mt-3 -mx-1">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={series.points} margin={{ top: 8, right: 11, left: 4, bottom: 6 }}>
          <defs>
            <linearGradient id={`sparkCore-${safeId}`} x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor={palette.start} />
              <stop offset="55%" stopColor={palette.mid} />
              <stop offset="100%" stopColor={palette.end} />
            </linearGradient>

            <linearGradient id={`sparkWash-${safeId}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={palette.mid} stopOpacity={isDark ? 0.24 : 0.15} />
              <stop offset="72%" stopColor={palette.start} stopOpacity={isDark ? 0.04 : 0.025} />
              <stop offset="100%" stopColor={palette.start} stopOpacity={0} />
            </linearGradient>

            <filter
              id={`sparkHaloDark-${safeId}`}
              filterUnits="userSpaceOnUse"
              x="-30"
              y="-30"
              width="600"
              height="180"
            >
              <feGaussianBlur stdDeviation="4.5" />
            </filter>

            <filter
              id={`sparkHaloLight-${safeId}`}
              filterUnits="userSpaceOnUse"
              x="-30"
              y="-30"
              width="600"
              height="180"
            >
              <feGaussianBlur stdDeviation="3" />
            </filter>
          </defs>

          <YAxis domain={[minVal - pad, maxVal + pad]} hide />

          <Tooltip
            cursor={{
              stroke: isDark ? 'rgba(255,255,255,0.18)' : 'rgba(15,23,42,0.14)',
              strokeWidth: 1,
              strokeDasharray: '2 2',
            }}
            content={({ active, payload }) => {
              if (!active || !payload || !payload.length) return null;
              const p = payload[0].payload as { label: string; value: number };
              return (
                <div className="glass-dropdown px-2.5 py-1.5 text-[11px] tabular-nums">
                  <div className="text-slate-500 dark:text-slate-400">{p.label}</div>
                  <div className="font-semibold text-slate-900 dark:text-white">
                    {balanceLabel}: {fmtUsd(p.value)}
                  </div>
                </div>
              );
            }}
          />

          {/* Layer 1: Soft diffused halo + vertical wash */}
          <Area
            type="monotone"
            dataKey="value"
            stroke={`url(#sparkCore-${safeId})`}
            strokeWidth={isDark ? 6 : 4.5}
            strokeOpacity={isDark ? 0.44 : 0.18}
            strokeLinecap="round"
            strokeLinejoin="round"
            fill={`url(#sparkWash-${safeId})`}
            filter={isDark ? `url(#sparkHaloDark-${safeId})` : `url(#sparkHaloLight-${safeId})`}
            dot={false}
            activeDot={false}
            tooltipType="none"
            isAnimationActive={false}
          />

          {/* Layer 2: Crisp unblurred 2.75px core line + right endpoint dot */}
          <Area
            type="monotone"
            dataKey="value"
            stroke={`url(#sparkCore-${safeId})`}
            strokeWidth={2.75}
            strokeLinecap="round"
            strokeLinejoin="round"
            fill="none"
            dot={renderEndpointDot}
            activeDot={{
              r: 4.2,
              fill: isDark ? palette.end : palette.mid,
              stroke: '#ffffff',
              strokeWidth: 1.5,
            }}
            isAnimationActive={false}
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
};
