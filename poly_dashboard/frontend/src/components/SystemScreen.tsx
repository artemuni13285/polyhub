import React, { useState } from 'react';
import {
  Archive,
  Container,
  Database,
  Globe,
  Plus,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Terminal,
} from 'lucide-react';
import { useI18n } from '../i18n';
import type { DashboardSnapshot } from '../types';
import { fmtBytes, fmtInt, fmtTimestamp, fmtUptime } from '../utils/format';
import { RadialGauge } from './SystemStatusWidget';

interface SystemScreenProps {
  snapshot: DashboardSnapshot;
  onSelectBot: (botId: string) => void;
  onOpenAddBot: () => void;
}

export const SystemScreen: React.FC<SystemScreenProps> = ({
  snapshot,
  onSelectBot,
  onOpenAddBot,
}) => {
  const { t, botName } = useI18n();
  const { system, ssh, bots, summary, archived_bots = [] } = snapshot;
  const [showAllContainers, setShowAllContainers] = useState(false);

  const botContainerNames = new Set(bots.map((b) => b.container_name));
  const containers = system.containers || [];
  const displayedContainers = showAllContainers
    ? containers
    : containers.filter((c) => botContainerNames.has(c.name) || c.name === 'n8n');

  const geo = system.geoblock;
  const vertex = summary.vertex_ai;

  return (
    <div className="space-y-6">
      {/* Admin Action Banner */}
      <section className="glass-card p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h2 className="text-base font-bold text-slate-900 dark:text-white">
            {t.system.bannerTitle}
          </h2>
          <p className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5 tabular-nums">
            {system.hostname || 'equicore-server'} · {t.system.uptimeLabel}{' '}
            {fmtUptime(system.uptime_seconds)} · {t.system.clobLabel}{' '}
            {snapshot.clob_midpoints_fetched ?? 0}/{snapshot.clob_tokens_total ?? 0}
          </p>
        </div>

        <button
          type="button"
          onClick={onOpenAddBot}
          className="self-start sm:self-auto inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-sky-500 via-blue-600 to-fuchsia-600 hover:from-sky-400 hover:to-fuchsia-500 shadow-[0_10px_28px_-6px_rgba(79,70,229,0.65)] transition-all focus:outline-none"
        >
          <Plus size={15} strokeWidth={2.4} />
          <span>{t.system.connectBotBtn}</span>
        </button>
      </section>

      {/* Top 4 Radial Gauges */}
      <section className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4">
        <div className="glass-card glass-card-hover p-5 flex items-center gap-4">
          <RadialGauge
            id="sys-cpu"
            percent={system.cpu?.percent ?? 0}
            label="CPU"
            sublabel={`${system.cpu?.cores ?? 2} ${t.system.coresLabel}`}
            size={96}
            strokeWidth={8}
            accentColor="#10b981"
          />
          <div className="min-w-0 tabular-nums">
            <div className="text-sm font-semibold text-slate-900 dark:text-white">
              {t.system.cpuTitle}
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-1">
              Load avg: {system.cpu?.load_avg?.map((x) => x.toFixed(2)).join(' / ')}
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5">
              {t.system.uptimeLabel}: {fmtUptime(system.uptime_seconds)}
            </div>
          </div>
        </div>

        <div className="glass-card glass-card-hover p-5 flex items-center gap-4">
          <RadialGauge
            id="sys-ram"
            percent={system.ram?.percent ?? 0}
            label="RAM"
            sublabel={`${Math.round(system.ram?.used_mb ?? 0)} MB`}
            size={96}
            strokeWidth={8}
            accentColor="#3b82f6"
          />
          <div className="min-w-0 tabular-nums">
            <div className="text-sm font-semibold text-slate-900 dark:text-white">
              {t.system.ramTitle}
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-1">
              {t.system.usedLabel}: {(system.ram?.used_mb / 1024).toFixed(2)} /{' '}
              {(system.ram?.total_mb / 1024).toFixed(2)} GB
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5">
              Swap: {Math.round(system.swap?.used_mb ?? 0)} / {Math.round(system.swap?.total_mb ?? 0)} MB
            </div>
          </div>
        </div>

        <div className="glass-card glass-card-hover p-5 flex items-center gap-4">
          <RadialGauge
            id="sys-disk"
            percent={system.disk?.percent ?? 0}
            label="Disk /"
            sublabel={`${system.disk?.free_gb?.toFixed(0)} GB ${t.system.freeShort}`}
            size={96}
            strokeWidth={8}
            accentColor="#6366f1"
          />
          <div className="min-w-0 tabular-nums">
            <div className="text-sm font-semibold text-slate-900 dark:text-white">
              {t.system.diskTitle}
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-1">
              {t.system.usedLabel}: {system.disk?.used_gb?.toFixed(1)} /{' '}
              {system.disk?.total_gb?.toFixed(1)} GB
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5">
              {t.system.hostLabel}: {system.hostname || 'equicore-server'}
            </div>
          </div>
        </div>

        <div className="glass-card glass-card-hover p-5 flex flex-col justify-between">
          <div className="flex items-center justify-between">
            <span className="text-sm font-semibold text-slate-900 dark:text-white flex items-center gap-1.5">
              <Globe size={16} className="text-sky-500" /> {t.system.geoblockTitle}
            </span>
            {geo?.blocked === false ? (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-600 dark:text-emerald-300 border border-emerald-500/30">
                <ShieldCheck size={12} /> {t.system.geoAllowed}
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-500/15 text-amber-600 dark:text-amber-300 border border-amber-500/30">
                <ShieldAlert size={12} /> {t.system.geoBlocked}
              </span>
            )}
          </div>
          <div className="tabular-nums mt-2">
            <div className="text-lg font-bold text-slate-900 dark:text-white font-mono">
              {geo?.ip || '—'}
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5">
              {t.system.geoRegion}: {geo?.country || '?'}
              {geo?.region ? ` / ${geo.region}` : ''}
            </div>
          </div>
        </div>
      </section>

      {/* SQLite DB Health + SSH Collector & Vertex AI */}
      <section className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        <div className="lg:col-span-7 glass-card p-5">
          <div className="flex items-center gap-2 mb-3">
            <Database size={16} className="text-blue-500 dark:text-sky-400" />
            <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
              {t.system.sqliteTitle}
            </h3>
          </div>
          <div className="space-y-2.5 text-xs">
            {bots.map((b) => (
              <div
                key={b.id}
                onClick={() => onSelectBot(b.id)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') onSelectBot(b.id);
                }}
                className="p-3 rounded-xl bg-slate-100/70 dark:bg-white/[0.035] border border-slate-200/80 dark:border-white/[0.08] hover:border-blue-400/45 dark:hover:border-white/20 cursor-pointer flex flex-wrap items-center justify-between gap-2 transition-colors"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="h-2 w-2 rounded-full" style={{ backgroundColor: b.accent_color }} />
                    <span className="font-semibold text-slate-900 dark:text-white">
                      {botName(b.module_type, b.name)}
                    </span>
                    <span className="text-[11px] font-mono text-slate-400">({b.id})</span>
                  </div>
                  <div className="font-mono text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                    {b.db_path}
                  </div>
                </div>
                <div className="tabular-nums text-right">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">
                    {fmtBytes(b.db_size_bytes)}
                  </div>
                  <div className="text-[10px] text-slate-400">
                    {b.error ? b.error : 'WAL + mode=ro OK'}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="lg:col-span-5 glass-card p-5 flex flex-col justify-between space-y-4">
          <div>
            <div className="flex items-center gap-2 mb-3">
              <Terminal size={16} className="text-emerald-500" />
              <h3 className="text-sm font-semibold text-slate-900 dark:text-white">
                {t.system.sshTitle}
              </h3>
            </div>
            <dl className="grid grid-cols-2 gap-y-2 gap-x-3 text-xs tabular-nums">
              <dt className="text-slate-500 dark:text-slate-400">{t.system.sshAlias}</dt>
              <dd className="font-mono font-semibold text-slate-800 dark:text-slate-100 text-right">
                {ssh?.host}
              </dd>
              <dt className="text-slate-500 dark:text-slate-400">{t.system.sshStatus}</dt>
              <dd className="text-right font-semibold text-emerald-600 dark:text-emerald-400">
                {ssh?.status}
              </dd>
              <dt className="text-slate-500 dark:text-slate-400">{t.system.sshLatency}</dt>
              <dd className="text-right text-slate-800 dark:text-slate-100">
                {ssh?.last_latency_ms ?? 0} ms
              </dd>
              <dt className="text-slate-500 dark:text-slate-400">{t.system.sshInterval}</dt>
              <dd className="text-right text-slate-800 dark:text-slate-100">
                {ssh?.refresh_interval_seconds ?? 30}s
              </dd>
              <dt className="text-slate-500 dark:text-slate-400">{t.system.sshLastSnap}</dt>
              <dd className="text-right text-slate-800 dark:text-slate-100">
                {fmtTimestamp(snapshot.collected_at)}
              </dd>
            </dl>
          </div>

          {vertex && (
            <div className="pt-3 border-t border-slate-200/65 dark:border-white/10">
              <div className="flex items-center justify-between text-xs mb-1.5">
                <span className="font-semibold text-slate-800 dark:text-slate-100 flex items-center gap-1.5">
                  <Sparkles size={14} className="text-fuchsia-500" /> {t.system.vertexQuota}
                </span>
                <span className="tabular-nums font-semibold text-fuchsia-600 dark:text-fuchsia-300">
                  {vertex.today.calls} / {vertex.daily_limit} (~${vertex.today.cost_usd.toFixed(4)})
                </span>
              </div>
              <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/10 overflow-hidden">
                <div
                  className="h-full rounded-full bg-[#3b82f6]"
                  style={{ width: `${Math.max(2, Math.min(100, vertex.today.quota_pct))}%` }}
                />
              </div>
              <div className="mt-1.5 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                {t.system.tokensToday}: {fmtInt(vertex.today.tokens_in)} in /{' '}
                {fmtInt(vertex.today.tokens_out)} out
              </div>
            </div>
          )}
        </div>
      </section>

      {/* Docker Containers Table */}
      <section className="glass-card overflow-hidden">
        <div className="p-4 sm:p-5 border-b border-slate-200/65 dark:border-white/10 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Container size={17} className="text-sky-500" />
            <div>
              <h3 className="text-base font-semibold text-slate-900 dark:text-white">
                {t.system.dockerTitle} ({displayedContainers.length} / {containers.length})
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {t.system.dockerSubtitle} (<code className="font-mono">docker ps</code> &amp;{' '}
                <code className="font-mono">docker stats --no-stream</code>)
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={() => setShowAllContainers((v) => !v)}
            className="glass-control px-3 py-1.5 rounded-xl text-xs font-medium text-slate-700 dark:text-slate-200 focus:outline-none"
          >
            {showAllContainers
              ? t.system.showOnlyBots
              : `${t.system.showAllContainers} (${containers.length})`}
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs tabular-nums">
            <thead>
              <tr className="border-b border-slate-200/60 dark:border-white/10 text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-white/30 dark:bg-white/[0.03]">
                <th className="py-3 px-4">{t.system.colContainer}</th>
                <th className="py-3 px-3">{t.botDetail.colStatus}</th>
                <th className="py-3 px-3 text-right">CPU %</th>
                <th className="py-3 px-3 text-right">{t.system.colMemory}</th>
                <th className="py-3 px-3 text-right">RAM %</th>
                <th className="py-3 px-4 text-right">{t.system.colNetwork}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/50 dark:divide-white/[0.07]">
              {displayedContainers.map((c) => {
                const isBot = botContainerNames.has(c.name);
                return (
                  <tr
                    key={c.name}
                    className="hover:bg-white/45 dark:hover:bg-white/[0.04]"
                  >
                    <td className="py-3 px-4">
                      <div className="flex items-center gap-2">
                        <span
                          className={`h-2 w-2 rounded-full ${
                            c.running ? 'bg-emerald-400' : 'bg-rose-500'
                          }`}
                        />
                        <span className="font-mono font-semibold text-slate-900 dark:text-white">
                          {c.name}
                        </span>
                        {isBot && (
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-blue-500/15 text-blue-600 dark:text-sky-300">
                            BOT
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-400 mt-0.5 pl-4">{c.image}</div>
                    </td>
                    <td className="py-3 px-3 text-slate-700 dark:text-slate-200">{c.status}</td>
                    <td className="py-3 px-3 text-right font-medium text-slate-800 dark:text-slate-100">
                      {c.cpu_pct.toFixed(2)}%
                    </td>
                    <td className="py-3 px-3 text-right text-slate-700 dark:text-slate-200">
                      {c.mem_usage}
                    </td>
                    <td className="py-3 px-3 text-right text-slate-600 dark:text-slate-300">
                      {c.mem_pct.toFixed(2)}%
                    </td>
                    <td className="py-3 px-4 text-right text-slate-500 dark:text-slate-400 font-mono">
                      {c.net_io}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>
      {/* Compact Archived Strategies Section */}
      {archived_bots.length > 0 && (
        <section className="glass-card p-4 sm:p-5 opacity-90">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div className="flex items-center gap-2">
              <Archive size={15} className="text-slate-400" />
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-600 dark:text-slate-300">
                {t.system.archivedTitle} ({archived_bots.length})
              </h3>
            </div>
            <span className="text-[11px] text-slate-500 dark:text-slate-400">
              {t.system.archivedHint}
            </span>
          </div>

          <div className="space-y-2">
            {archived_bots.map((ab) => (
              <div
                key={ab.id}
                className="px-3.5 py-2.5 rounded-xl bg-slate-100/60 dark:bg-white/[0.03] border border-slate-200/70 dark:border-white/[0.07] flex flex-wrap items-center justify-between gap-2 text-xs"
              >
                <div className="flex items-center gap-2.5 min-w-0">
                  <span
                    className="h-2 w-2 rounded-full opacity-70 shrink-0"
                    style={{ backgroundColor: ab.accent_color || '#a855f7' }}
                  />
                  <span className="font-semibold text-slate-700 dark:text-slate-200">
                    {botName(ab.module_type, ab.name)}
                  </span>
                  <span className="text-slate-400">·</span>
                  <span className="px-2 py-0.5 rounded-full text-[10.5px] font-medium bg-slate-500/15 text-slate-600 dark:text-slate-300 border border-slate-400/25">
                    {t.system.archivedBadge}
                  </span>
                </div>
                <div className="flex items-center gap-3 text-[11px] font-mono text-slate-500 dark:text-slate-400 tabular-nums">
                  <span className="truncate max-w-[260px]">{ab.db_path}</span>
                  <span>{fmtBytes(ab.db_size_bytes)}</span>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
};
