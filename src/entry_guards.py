"""Copytrader entry protection guards (Batch 2: P0-1 & P1-6).

Provides:
- `BilateralMMDetector`: detects bilateral market-making when a tracked wallet buys two
  distinct outcome tokens (`token_id`) on the same `condition_id` within `mm_window_sec` (60s),
  including within a single Data API activity poll batch, plus static `is_market_maker` flags.
- `WhaleConvictionTracker`: computes soft sizing multiplier `clamp(whale_usd / median_fill, 0.5, 1.0)`
  from each whale's recent BUY fill history (strictly <= 1.0 to respect 3% Wallet Safety Guardrail)
  and rejects ultra-small dust/hedge fills below `dust_ratio * median_fill`.
- `extract_event_meta_from_event` / `extract_event_meta_from_gamma`: resolves canonical
  `(event_slug, neg_risk_market_id)` for correlated event exposure caps (`SKIP_EVENT_CAP`).
"""

from __future__ import annotations

import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


_SECONDARY_EVENT_SLUG_SUFFIXES: tuple[str, ...] = (
    "-more-markets",
    "-total-corners",
    "-corners",
    "-player-props",
    "-team-props",
    "-alt-lines",
    "-halftime",
    "-first-half",
    "-second-half",
    "-1h",
    "-2h",
    "-quarters",
    "-periods",
    "-props",
)


def normalize_event_slug(event_slug: str = "") -> str:
    """Normalize a Polymarket event slug to its canonical base event key.

    Strips secondary sub-market group suffixes (e.g. ``-more-markets``,
    ``-player-props``, ``-alt-lines``, ``-halftime``) so correlated bets across
    main and secondary markets of the same match share one ``event_exposure_cap``.
    """
    slug = (event_slug or "").strip().lower().rstrip("-")
    if not slug:
        return ""
    changed = True
    while changed:
        changed = False
        for suffix in _SECONDARY_EVENT_SLUG_SUFFIXES:
            if slug.endswith(suffix) and len(slug) > len(suffix):
                slug = slug[: -len(suffix)].rstrip("-")
                changed = True
                break
    return slug


def canonical_event_key(event_slug: str = "", neg_risk_market_id: str = "") -> str:
    """Return a single normalized correlation key preferring event_slug, falling back to negRiskMarketID."""
    slug = normalize_event_slug(event_slug)
    if slug:
        return f"slug:{slug}"
    nrm = (neg_risk_market_id or "").strip().lower()
    if nrm:
        return f"nrm:{nrm}"
    return ""


def extract_event_meta_from_event(ev: Mapping[str, Any] | None) -> tuple[str, str]:
    """Extract normalized `(event_slug, neg_risk_market_id)` from a Data API v2 activity event."""
    if not isinstance(ev, Mapping):
        return "", ""
    raw_slug = ev.get("event_slug") or ev.get("eventSlug") or ""
    raw_nrm = ev.get("neg_risk_market_id") or ev.get("negRiskMarketID") or ""
    return normalize_event_slug(str(raw_slug)), str(raw_nrm).strip().lower()


def extract_event_meta_from_gamma(market: Mapping[str, Any] | None) -> tuple[str, str]:
    """Extract normalized `(event_slug, neg_risk_market_id)` from a Gamma `/markets` payload."""
    if not isinstance(market, Mapping):
        return "", ""
    event_slug = ""
    events = market.get("events")
    if isinstance(events, list):
        for item in events:
            if isinstance(item, Mapping):
                s = normalize_event_slug(str(item.get("slug") or ""))
                if s:
                    event_slug = s
                    break
    if not event_slug:
        event_slug = normalize_event_slug(str(market.get("eventSlug") or market.get("event_slug") or ""))
    neg_risk_id = str(market.get("negRiskMarketID") or market.get("neg_risk_market_id") or "").strip().lower()
    return event_slug, neg_risk_id


class BilateralMMDetector:
    """Rolling-window bilateral market-maker detector per `(wallet, condition_id)`."""

    def __init__(
        self,
        *,
        window_sec: float = 60.0,
        market_cooldown_sec: float = 900.0,
        wallet_cooldown_sec: float = 300.0,
        static_mm_wallets: Iterable[str] = (),
    ) -> None:
        self.window_sec = max(0.0, float(window_sec))
        self.market_cooldown_sec = max(0.0, float(market_cooldown_sec))
        self.wallet_cooldown_sec = max(0.0, float(wallet_cooldown_sec))
        self._static_mm_wallets: set[str] = {
            w.strip().lower() for w in static_mm_wallets if isinstance(w, str) and w.strip()
        }
        # (wallet_norm, condition_norm) -> deque of (event_ts, token_id)
        self._recent_buys: dict[tuple[str, str], deque[tuple[float, str]]] = {}
        # (wallet_norm, condition_norm) -> (blocked_until_ts, detail_reason)
        self._blocked_markets: dict[tuple[str, str], tuple[float, str]] = {}
        # wallet_norm -> (blocked_until_ts, detail_reason)
        self._blocked_wallets: dict[str, tuple[float, str]] = {}

    def sync_static_wallets(self, mm_wallets: Iterable[str]) -> None:
        self._static_mm_wallets = {
            w.strip().lower() for w in mm_wallets if isinstance(w, str) and w.strip()
        }

    def _prune_entries(self, key: tuple[str, str], ref_ts: float) -> deque[tuple[float, str]]:
        dq = self._recent_buys.get(key)
        if dq is None:
            dq = deque()
            self._recent_buys[key] = dq
            return dq
        cutoff = ref_ts - self.window_sec
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        return dq

    def _evaluate_bilateral_locked(
        self,
        wallet_norm: str,
        cond_norm: str,
        ref_ts: float,
    ) -> tuple[bool, str]:
        key = (wallet_norm, cond_norm)
        dq = self._prune_entries(key, ref_ts)
        distinct_tokens = {tid for _ts, tid in dq if tid}
        if len(distinct_tokens) >= 2:
            reason = (
                f"bilateral_mm_detected ({len(distinct_tokens)} outcomes on "
                f"cond={cond_norm[:16]} within {self.window_sec:.0f}s)"
            )
            if self.market_cooldown_sec > 0.0:
                until = ref_ts + self.market_cooldown_sec
                prev = self._blocked_markets.get(key)
                if prev is None or until > prev[0]:
                    self._blocked_markets[key] = (until, reason)
            if self.wallet_cooldown_sec > 0.0:
                w_until = ref_ts + self.wallet_cooldown_sec
                prev_w = self._blocked_wallets.get(wallet_norm)
                if prev_w is None or w_until > prev_w[0]:
                    self._blocked_wallets[wallet_norm] = (w_until, reason)
            return True, reason
        return False, "ok"

    def record_buy(
        self,
        wallet_addr: str,
        condition_id: str,
        token_id: str,
        event_ts: float | None = None,
    ) -> tuple[bool, str]:
        """Record a single BUY observation and return `(is_mm, reason)`."""
        w = (wallet_addr or "").strip().lower()
        c = (condition_id or "").strip().lower()
        t = str(token_id or "").strip()
        if not w or not c or not t:
            return False, "ok"
        if w in self._static_mm_wallets:
            return True, "static_market_maker_flag"
        if self.window_sec <= 0.0:
            return False, "disabled"

        ts = float(event_ts) if event_ts is not None and event_ts > 0 else time.time()
        key = (w, c)
        dq = self._prune_entries(key, ts)
        # Keep chronological order if out-of-order event arrives within window
        if not dq or ts >= dq[-1][0]:
            dq.append((ts, t))
        else:
            merged = sorted((*dq, (ts, t)), key=lambda item: item[0])
            dq.clear()
            dq.extend(merged)
            self._prune_entries(key, max(ts, dq[-1][0]))

        # Opportunistically bound dict size
        if len(self._recent_buys) > 5000:
            stale_cutoff = ts - max(self.window_sec * 3.0, 300.0)
            self._recent_buys = {
                k: v for k, v in self._recent_buys.items() if v and v[-1][0] >= stale_cutoff
            }

        return self._evaluate_bilateral_locked(w, c, max(ts, dq[-1][0]) if dq else ts)

    def ingest_batch(
        self,
        wallet_addr: str,
        events: Iterable[Mapping[str, Any]],
        *,
        fallback_ts: float | None = None,
    ) -> set[str]:
        """Pre-ingest ALL BUY events in a poll batch BEFORE executing any single trade.

        Returns the set of `condition_id`s flagged as bilateral market-making in this batch.
        """
        flagged_conditions: set[str] = set()
        now_fb = float(fallback_ts) if fallback_ts is not None else time.time()
        for ev in events:
            if str(ev.get("side") or "").upper() != "BUY":
                continue
            cid = str(ev.get("condition_id") or "").strip()
            tid = str(ev.get("token_id") or "").strip()
            raw_ts = ev.get("timestamp")
            try:
                ev_ts = float(raw_ts) if raw_ts is not None and float(raw_ts) > 0 else now_fb
            except (TypeError, ValueError):
                ev_ts = now_fb
            is_mm, _ = self.record_buy(wallet_addr, cid, tid, event_ts=ev_ts)
            if is_mm and cid:
                flagged_conditions.add(cid.lower())
        return flagged_conditions

    def check(
        self,
        wallet_addr: str,
        condition_id: str,
        *,
        now_ts: float | None = None,
    ) -> tuple[bool, str]:
        """Check whether `(wallet_addr, condition_id)` is currently blocked as a market maker."""
        w = (wallet_addr or "").strip().lower()
        c = (condition_id or "").strip().lower()
        if not w:
            return False, "ok"
        if w in self._static_mm_wallets:
            return True, "static_market_maker_flag"
        if self.window_sec <= 0.0:
            return False, "disabled"

        ref = float(now_ts) if now_ts is not None and now_ts > 0 else time.time()

        # Check rolling window first
        if c:
            key = (w, c)
            dq = self._recent_buys.get(key)
            if dq:
                latest_ref = max(ref, dq[-1][0])
                is_mm, reason = self._evaluate_bilateral_locked(w, c, latest_ref)
                if is_mm:
                    return True, reason

            blk_m = self._blocked_markets.get(key)
            if blk_m is not None:
                if ref < blk_m[0]:
                    rem = int(max(1.0, blk_m[0] - ref))
                    return True, f"{blk_m[1]} (market_cooldown={rem}s)"
                self._blocked_markets.pop(key, None)

        blk_w = self._blocked_wallets.get(w)
        if blk_w is not None:
            if ref < blk_w[0]:
                rem = int(max(1.0, blk_w[0] - ref))
                return True, f"{blk_w[1]} (wallet_cooldown={rem}s)"
            self._blocked_wallets.pop(w, None)

        return False, "ok"


@dataclass(frozen=True, slots=True)
class WhaleConvictionResult:
    ok: bool
    multiplier: float
    median_fill_usd: float | None
    samples: int
    ratio: float | None
    reason: str


class WhaleConvictionTracker:
    """Tracks recent BUY fill sizes per whale to scale down small/test trades (strictly <= 1.0x)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        min_samples: int = 5,
        window: int = 40,
        min_mult: float = 0.50,
        max_mult: float = 1.00,
        dust_ratio: float = 0.25,
    ) -> None:
        self.enabled = bool(enabled)
        self.min_samples = max(1, int(min_samples))
        self.window = max(self.min_samples, int(window))
        self.min_mult = max(0.1, min(1.0, float(min_mult)))
        # Upper clamp MUST strictly stay <= 1.0 so 3% Wallet Safety Guardrail is never exceeded!
        self.max_mult = max(self.min_mult, min(1.0, float(max_mult)))
        self.dust_ratio = max(0.0, min(1.0, float(dust_ratio)))
        self._fills: dict[str, deque[float]] = {}
        self._seen_txs: dict[str, deque[str]] = {}
        self._seen_tx_sets: dict[str, set[str]] = {}

    def record_fill(self, wallet_addr: str, whale_usd: float, tx_hash: str = "") -> None:
        w = (wallet_addr or "").strip().lower()
        amt = float(whale_usd or 0.0)
        if not w or amt <= 0.0:
            return
        tx = (tx_hash or "").strip().lower()
        if tx:
            seen_set = self._seen_tx_sets.setdefault(w, set())
            if tx in seen_set:
                return
            seen_dq = self._seen_txs.setdefault(w, deque())
            seen_dq.append(tx)
            seen_set.add(tx)
            max_seen = self.window * 4
            while len(seen_dq) > max_seen:
                old = seen_dq.popleft()
                seen_set.discard(old)
        dq = self._fills.get(w)
        if dq is None:
            dq = deque(maxlen=self.window)
            self._fills[w] = dq
        dq.append(amt)

    def get_median_fill(self, wallet_addr: str) -> tuple[float | None, int]:
        w = (wallet_addr or "").strip().lower()
        dq = self._fills.get(w)
        if not dq:
            return None, 0
        cnt = len(dq)
        if cnt < self.min_samples:
            return None, cnt
        return float(statistics.median(dq)), cnt

    def evaluate(self, wallet_addr: str, whale_usd: float) -> WhaleConvictionResult:
        if not self.enabled:
            return WhaleConvictionResult(
                ok=True,
                multiplier=1.0,
                median_fill_usd=None,
                samples=0,
                ratio=None,
                reason="disabled",
            )
        med, cnt = self.get_median_fill(wallet_addr)
        if med is None or med <= 0.0 or cnt < self.min_samples:
            return WhaleConvictionResult(
                ok=True,
                multiplier=1.0,
                median_fill_usd=med,
                samples=cnt,
                ratio=None,
                reason=f"fallback_1.0x (samples={cnt} < {self.min_samples})",
            )

        ratio = float(whale_usd) / med
        if self.dust_ratio > 0.0 and ratio < self.dust_ratio - 1e-12:
            return WhaleConvictionResult(
                ok=False,
                multiplier=0.0,
                median_fill_usd=med,
                samples=cnt,
                ratio=round(ratio, 4),
                reason=(
                    f"whale_conviction_dust (whale=${whale_usd:.2f} < "
                    f"{self.dust_ratio * 100.0:.0f}% of med=${med:.2f}, ratio={ratio:.2f}x, n={cnt})"
                ),
            )

        mult = max(self.min_mult, min(self.max_mult, ratio))
        return WhaleConvictionResult(
            ok=True,
            multiplier=round(mult, 4),
            median_fill_usd=med,
            samples=cnt,
            ratio=round(ratio, 4),
            reason=f"conviction={mult:.2f}x (whale=${whale_usd:.0f}/med=${med:.0f}, n={cnt})",
        )
