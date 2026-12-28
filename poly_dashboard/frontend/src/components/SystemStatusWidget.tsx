import React from 'react';
import { Globe, Server, ShieldAlert, ShieldCheck, Sparkles } from 'lucide-react';
import type { SystemMetrics, VertexAISummary } from '../types';
import { fmtUptime } from '../utils/format';

interface RadialGaugeProps {
  percent: number;
  label: string;
  sublabel: string;
  size?: number;
  strokeWidth?: number;
  id: string;
  accentColor?: string;
}

export const RadialGauge: React.FC<RadialGaugeProps> = ({
  percent,
  label,
  sublabel,
  size = 112,
  strokeWidth = 9,
  id,
  accentColor,
}) => {
  const clamped = Math.max(0, Math.min(100, percent));
  const r = (size - strokeWidth) / 2;
  const circumference = 2 * Math.PI * r;
  const dashOffset = circumference - (clamped / 100) * circumference;

  const strokeMain =
    accentColor ||
    (clamped >= 85 ? '#f43f5e' : clamped >= 65 ? '#f59e0b' : '#10b981');

  return (
    <div className="relative inline-flex items-center justify-center shrink-0" style={{ width: size, height: size }}>
      <svg width={size} height={size} className="-rotate-90" aria-label={`${label} ${Math.round(clamped)}%`}>
        <circle
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          className="stroke-slate-200/80 dark:stroke-white/[0.08]"
          strokeWidth={strokeWidth}
        />
        <circle
          id={id}
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          stroke={strokeMain}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={dashOffset}
          className="transition-all duration-700 ease-out"
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center text-center">
        <span className="tabular-nums text-xl font-bold text-slate-900 dark:text-white leading-none">
          {Math.round(clamped)}%
        </span>
        <span className="text-[10px] font-medium text-slate-500 dark:text-slate-400 mt-1">
          {label}
        </span>
        <span className="text-[9px] text-slate-400 dark:text-slate-500 tabular-nums">
          {sublabel}
        </span>
      </div>
    </div>
  );
};

interface SystemStatusWidgetProps {
  system: SystemMetrics;
  vertexAi: VertexAISummary | null;
  onOpenSystem: () => void;
}

export const SystemStatusWidget: React.FC<SystemStatusWidgetProps> = ({
  system,
  vertexAi,
  onOpenSystem,
}) => {
  const ramPct = system.ram?.percent ?? 0;
  const cpuPct = system.cpu?.percent ?? 0;
  const diskPct = system.disk?.percent ?? 0;
  const geo = system.geoblock;

  const keyContainers = (system.containers || []).filter((c) =>
    ['sim_poly_copy', 'sim_poly_weather', 'sim_poly_crypto', 'sim_poly_sport', 'sim_poly_arb', 'sim_poly_bonds', 'sim_poly_trackers', 'sim_poly_maker', 'n8n'].includes(c.name)
  );

  const vertexCalls = vertexAi?.today?.calls ?? 0;
  const vertexLimit = vertexAi?.daily_limit ?? 200;
  const vertexPct = vertexLimit > 0 ? Math.min(100, (vertexCalls / vertexLimit) * 100) : 0;

  return (
    <div className="glass-card glass-card-hover p-5 flex flex-col justify-between h-full">
      <div className="flex items-center justify-between gap-2 mb-4">
        <div className="flex items-center gap-2">
          <div className="h-8 w-8 rounded-lg bg-indigo-500/15 border border-indigo-500/30 text-indigo-500 dark:text-indigo-400 flex items-center justify-center shadow-[0_0_16px_-4px_rgba(99,102,241,0.65)]">
            <Server size={16} />
          </div>
          <div>
            <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
              Состояние VPS
            </h3>
            <p className="text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
              {system.hostname || 'equicore-server'} · аптайм {fmtUptime(system.uptime_seconds)}
            </p>
          </div>
        </div>

        <button
          onClick={onOpenSystem}
          className="text-xs font-medium text-indigo-600 dark:text-indigo-400 hover:underline"
        >
          Подробнее →
        </button>
      </div>

      {/* Top Row: Circular Radial Gauge + Resource Bars (Ref 3 System Status style) */}
      <div className="flex items-center gap-5 mb-4">
        <RadialGauge
          id="vps-ram-gauge"
          percent={ramPct}
          label="RAM"
          sublabel={`${Math.round(system.ram?.used_mb ?? 0)} МБ`}
          size={108}
          strokeWidth={9}
        />

        <div className="flex-1 space-y-2.5 min-w-0">
          {/* CPU bar */}
          <div>
            <div className="flex items-center justify-between text-[11px] mb-1">
              <span className="text-slate-500 dark:text-slate-400">
                CPU ({system.cpu?.cores ?? 2} vCPU · LA {system.cpu?.load_avg?.[0]?.toFixed(2) ?? '0.00'})
              </span>
              <span className="tabular-nums font-semibold text-slate-800 dark:text-slate-100">
                {cpuPct.toFixed(1)}%
              </span>
            </div>
            <div className="h-1.5 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-sky-400 to-blue-500 transition-all duration-500"
                style={{ width: `${Math.min(100, Math.max(3, cpuPct))}%` }}
              />
            </div>
          </div>

          {/* RAM bar */}
          <div>
            <div className="flex items-center justify-between text-[11px] mb-1">
              <span className="text-slate-500 dark:text-slate-400">Память</span>
              <span className="tabular-nums font-semibold text-slate-800 dark:text-slate-100">
                {(system.ram?.used_mb / 1024).toFixed(2)} / {(system.ram?.total_mb / 1024).toFixed(2)} ГБ
              </span>
            </div>
            <div className="h-1.5 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-indigo-500 to-violet-500 transition-all duration-500"
                style={{ width: `${Math.min(100, ramPct)}%` }}
              />
            </div>
          </div>

          {/* Disk bar */}
          <div>
            <div className="flex items-center justify-between text-[11px] mb-1">
              <span className="text-slate-500 dark:text-slate-400">Диск /</span>
              <span className="tabular-nums font-semibold text-slate-800 dark:text-slate-100">
                {system.disk?.used_gb?.toFixed(1)} / {system.disk?.total_gb?.toFixed(0)} ГБ ({diskPct.toFixed(0)}%)
              </span>
            </div>
            <div className="h-1.5 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-emerald-400 to-teal-500 transition-all duration-500"
                style={{ width: `${Math.min(100, diskPct)}%` }}
              />
            </div>
          </div>
        </div>
      </div>

      {/* Container Memory Pills */}
      <div className="mb-3.5">
        <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400 mb-1.5">
          Память контейнеров
        </div>
        <div className="grid grid-cols-2 gap-1.5">
          {keyContainers.map((c) => (
            <div
              key={c.name}
              className="px-2.5 py-1.5 rounded-lg bg-slate-100/80 dark:bg-slate-900/70 border border-slate-200/80 dark:border-slate-800/80 flex items-center justify-between gap-2 text-[11px]"
            >
              <span className="flex items-center gap-1.5 truncate text-slate-700 dark:text-slate-300 font-medium">
                <span
                  className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                    c.running ? 'bg-emerald-400' : 'bg-rose-500'
                  }`}
                />
                <span className="truncate">{c.name.replace('sim_', '')}</span>
              </span>
              <span className="tabular-nums text-slate-500 dark:text-slate-400 shrink-0">
                {c.mem_used_mb.toFixed(0)} МБ
              </span>
            </div>
          ))}
        </div>
      </div>

      {/* Bottom Row: Geoblock IP + Vertex AI Daily Counter */}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 pt-3 border-t border-slate-200/75 dark:border-slate-800/75">
        {/* Geoblock IP */}
        <div className="p-2.5 rounded-xl bg-slate-100/80 dark:bg-slate-900/70 border border-slate-200/70 dark:border-slate-800">
          <div className="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400 mb-1">
            <span className="flex items-center gap-1">
              <Globe size={12} /> Geoblock IP
            </span>
            {geo?.blocked === false ? (
              <span className="inline-flex items-center gap-0.5 text-emerald-600 dark:text-emerald-400 font-semibold">
                <ShieldCheck size={12} /> OK
              </span>
            ) : geo?.blocked === true ? (
              <span className="inline-flex items-center gap-0.5 text-amber-600 dark:text-amber-400 font-semibold">
                <ShieldAlert size={12} /> Blocked
              </span>
            ) : (
              <span className="text-slate-400">н/д</span>
            )}
          </div>
          <div className="tabular-nums text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
            {geo?.ip || '—'}
          </div>
          <div className="text-[10px] text-slate-500 dark:text-slate-400 mt-0.5">
            {geo?.country ? `${geo.country}${geo.region ? ` / ${geo.region}` : ''}` : 'Проверка IP'} · sim-режим OK
          </div>
        </div>

        {/* Vertex AI Daily Counter */}
        <div className="p-2.5 rounded-xl bg-slate-100/80 dark:bg-slate-900/70 border border-slate-200/70 dark:border-slate-800">
          <div className="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400 mb-1">
            <span className="flex items-center gap-1">
              <Sparkles size={12} className="text-purple-500" /> Vertex AI
            </span>
            <span className="tabular-nums font-semibold text-purple-600 dark:text-purple-400">
              ~${(vertexAi?.today?.cost_usd ?? 0).toFixed(3)}
            </span>
          </div>
          <div className="flex items-baseline justify-between">
            <span className="tabular-nums text-xs font-bold text-slate-900 dark:text-white">
              {vertexCalls} / {vertexLimit}
            </span>
            <span className="tabular-nums text-[10px] text-slate-500 dark:text-slate-400">
              вызовов сегодня
            </span>
          </div>
          <div className="h-1.5 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden mt-1.5">
            <div
              className="h-full rounded-full bg-gradient-to-r from-violet-500 to-fuchsia-500 transition-all duration-500"
              style={{ width: `${Math.max(2, vertexPct)}%` }}
            />
          </div>
        </div>
      </div>
    </div>
  );
};
