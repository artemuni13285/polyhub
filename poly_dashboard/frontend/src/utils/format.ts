export function fmtUsd(value: number | null | undefined, digits = 2): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '$0.00';
  return `$${num.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

export function fmtSignedUsd(value: number | null | undefined, digits = 2): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '+$0.00';
  const abs = Math.abs(num);
  const formatted = abs.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  if (abs < Math.pow(10, -digits) / 2) return `+$${formatted}`;
  return num < 0 ? `-$${formatted}` : `+$${formatted}`;
}

/** Compact signed USD for win-potential captions: 2 decimals below $10 (never "+$0"), rounded integer at >= $10. */
export function fmtCompactSignedUsd(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '+$0.00';
  return fmtSignedUsd(num, Math.abs(num) < 10 ? 2 : 0);
}

export function fmtSignedPct(value: number | null | undefined, digits = 1): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '+0.0%';
  const abs = Math.abs(num);
  const formatted = abs.toFixed(digits);
  if (abs < Math.pow(10, -digits) / 2) return `+${formatted}%`;
  return num < 0 ? `-${formatted}%` : `+${formatted}%`;
}

export function fmtPrice(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `$${value.toFixed(3)}`;
}

export function fmtProb(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `${(value * 100).toFixed(1)}%`;
}

export function fmtInt(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '0';
  return Math.round(num).toLocaleString('ru-RU');
}

export function fmtBytes(bytes: number | null | undefined): string {
  const b = Number(bytes ?? 0);
  if (b <= 0) return '0 Б';
  if (b < 1024) return `${b} Б`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} КБ`;
  return `${(b / (1024 * 1024)).toFixed(2)} МБ`;
}

export function fmtUptime(seconds: number | null | undefined): string {
  const s = Math.max(0, Math.floor(Number(seconds ?? 0)));
  const days = Math.floor(s / 86400);
  const hours = Math.floor((s % 86400) / 3600);
  const mins = Math.floor((s % 3600) / 60);
  if (days > 0) return `${days}д ${hours}ч`;
  if (hours > 0) return `${hours}ч ${mins}м`;
  return `${mins}м`;
}

export function fmtTimestamp(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('ru-RU', {
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function fmtTimeOnly(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('ru-RU', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function fmtRelativeSeconds(iso: string | null | undefined, nowMs: number): string {
  if (!iso) return 'ожидание...';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '—';
  const diff = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diff < 5) return 'только что';
  if (diff < 60) return `${diff} сек назад`;
  const mins = Math.floor(diff / 60);
  if (mins < 60) return `${mins} мин назад`;
  const hours = Math.floor(mins / 60);
  return `${hours} ч назад`;
}

export function shortAddress(addr: string | null | undefined): string {
  if (!addr) return '—';
  if (addr.length < 12) return addr;
  return `${addr.slice(0, 6)}…${addr.slice(-4)}`;
}

export function pnlTone(value: number | null | undefined): 'positive' | 'negative' | 'neutral' {
  const num = Number(value ?? 0);
  if (num > 0.004) return 'positive';
  if (num < -0.004) return 'negative';
  return 'neutral';
}

export function pnlColorClass(value: number | null | undefined): string {
  const tone = pnlTone(value);
  if (tone === 'positive') return 'text-emerald-600 dark:text-emerald-400';
  if (tone === 'negative') return 'text-rose-600 dark:text-rose-400';
  return 'text-slate-600 dark:text-slate-300';
}

export function pnlBadgeClass(value: number | null | undefined): string {
  const tone = pnlTone(value);
  if (tone === 'positive') {
    return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25';
  }
  if (tone === 'negative') {
    return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/25';
  }
  return 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border border-slate-500/20';
}

export function actionBadgeClass(action: string): string {
  const a = (action || '').toUpperCase();
  if (a === 'BUY') {
    return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30';
  }
  if (a === 'RESOLVE' || a === 'TAKE_PROFIT' || a === 'ARB_EARLY_EXIT' || a === 'BOND_EARLY_EXIT' || a === 'TRACKER_TP' || a === 'REWARD_PAYOUT' || a === 'MERGE' || a === 'SELL') {
    return 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border border-sky-500/30';
  }
  if (a === 'BOND_DISPUTE_STOP' || a === 'ADVERSE_UNLOAD' || a === 'CIRCUIT_BREAKER' || a === 'SKIP_DISPUTE_RISK' || a === 'SKIP_STALE_TRACKER') {
    return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30';
  }
  if (a === 'REWARD_BURNED_BELOW_MIN' || a === 'SKIP_NOT_CONFIRMED' || a === 'SKIP_WINDOW_EDGE') {
    return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30';
  }
  if (a === 'SKIP_EVENT_CAP') {
    return 'bg-pink-500/15 text-pink-700 dark:text-pink-300 border border-pink-500/30';
  }
  if (a === 'SKIP_NET_ROI') {
    return 'bg-lime-500/15 text-lime-700 dark:text-lime-300 border border-lime-500/30';
  }
  if (a === 'SKIP_WINDOW_CLOSED') {
    return 'bg-teal-500/15 text-teal-700 dark:text-teal-300 border border-teal-500/30';
  }
  if (a === 'SKIP_VERTEX_REJECTED') {
    return 'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border border-indigo-500/30';
  }
  if (a === 'SKIP_SKEPTIC') {
    return 'bg-purple-500/15 text-purple-700 dark:text-purple-300 border border-purple-500/30';
  }
  if (a === 'SKIP_HORIZON') {
    return 'bg-orange-500/15 text-orange-700 dark:text-orange-300 border border-orange-500/30';
  }
  if (a === 'SKIP_OPPOSITE_SIDE') {
    return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-400/30';
  }
  if (a === 'SKIP_WHALE_CAP') {
    return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-400/35';
  }
  if (a === 'SKIP_SLIPPAGE' || a === 'SKIP_SUSPECT_EDGE') {
    return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30';
  }
  if (a.startsWith('SKIP_')) {
    return 'bg-slate-500/15 text-slate-600 dark:text-slate-400 border border-slate-500/25';
  }
  return 'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border border-indigo-500/30';
}

export function outcomeBadgeClass(outcome: string): string {
  const o = (outcome || '').toUpperCase();
  if (o === 'YES') {
    return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30';
  }
  if (o === 'NO') {
    return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30';
  }
  return 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border border-sky-500/30';
}

export function humanStrategyTag(moduleType: string, fallback?: string): string {
  if (moduleType === 'poly_copy') return 'Копирование сделок';
  if (moduleType === 'poly_weather') return 'Погодные рынки';
  if (moduleType === 'poly_news') return 'Анализ новостей ИИ';
  return fallback || 'Автостратегия';
}

export function pluralDeals(count: number): string {
  const n = Math.abs(count) % 100;
  const n1 = n % 10;
  if (n > 10 && n < 20) return `${count} сделок`;
  if (n1 === 1) return `${count} сделка`;
  if (n1 >= 2 && n1 <= 4) return `${count} сделки`;
  return `${count} сделок`;
}
