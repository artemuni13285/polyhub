#!/usr/bin/env python3
"""Module 1: Polymarket Paper-Mode Copy-Trading Simulator Daemon (bot_poly_copy.py).

Strictly read-only / Paper Mode: no private keys, no real orders.
Polls Polymarket Data API v2 for tracked wallets, simulates 8s reaction latency,
calculates live CLOB orderbook VWAP & slippage, deducts 1.25% fees, checks Gamma API
for market resolution, enforces risk kill-switches, and reports via Telegram.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.config import BotConfig, load_config
from src.cross_bot_guard import check_sibling_opposite_position
from src.db import BotState, Position, SimDatabase, TrackedWallet
from src.entry_guards import (
    BilateralMMDetector,
    WhaleConvictionTracker,
    extract_event_meta_from_event,
    normalize_event_slug,
)
from src.orderbook import (
    get_best_ask,
    get_best_bid,
    simulate_buy_from_book,
    simulate_sell_from_book,
)
from src.polymarket_api import (
    PolymarketAPIError,
    PolymarketClient,
    PolymarketRateLimitError,
    evaluate_market_horizon,
    parse_market_resolution,
    resolve_position_from_sources,
)
from src.telegram_bot import (
    TelegramNotifier,
    esc,
    format_position_win_potential_line,
    format_positions_portfolio_summary,
    short_addr,
)

# Ensure shared modules are importable both in Docker (/app/shared) and local repo root
_REPO_ROOT = Path(__file__).resolve().parent
if (_REPO_ROOT / "shared").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from shared.clob_executor import (  # noqa: E402
        HARD_MAX_ORDER_PCT,
        ClobExecutor,
        ClobExecutorConfig,
        load_live_credentials,
        load_wallet_guardrails,
        mask_proxy_url,
        resolve_effective_max_order_pct,
    )
    from shared.sizing_core import (  # noqa: E402
        compute_effective_equity,
        resolve_percent_order_usd,
    )
except ImportError:  # pragma: no cover - fallback for standalone Paper Docker builds without shared/
    HARD_MAX_ORDER_PCT = 10.0  # type: ignore[assignment]
    ClobExecutor = None  # type: ignore[assignment,misc]
    ClobExecutorConfig = None  # type: ignore[assignment,misc]
    load_live_credentials = None  # type: ignore[assignment]
    load_wallet_guardrails = None  # type: ignore[assignment]

    def resolve_effective_max_order_pct(  # type: ignore[misc]
        guardrail_pct: float | None,
        configured_trade_pct: float | None = None,
        *,
        hard_ceiling_pct: float = 10.0,
    ) -> tuple[float | None, bool]:
        g_pct = float(guardrail_pct or 0.0)
        c_pct = float(configured_trade_pct or 0.0)
        if g_pct > 0.0 and c_pct > g_pct + 1e-9:
            return round(min(c_pct, hard_ceiling_pct), 4), True
        if g_pct > 0.0:
            return round(min(g_pct, hard_ceiling_pct), 4), False
        return (round(min(c_pct, hard_ceiling_pct), 4), False) if c_pct > 0.0 else (None, False)

    def mask_proxy_url(raw: str | None) -> str:  # type: ignore[misc]
        return "***" if raw else ""

    def compute_effective_equity(  # type: ignore[misc]
        cash_usd: float, open_cost_usd: float, open_mtm_value_usd: float | None = None
    ) -> float:
        realized = max(0.0, float(cash_usd) + float(open_cost_usd))
        if open_mtm_value_usd is None:
            return realized
        return min(realized, max(0.0, float(cash_usd) + float(open_mtm_value_usd)))

    @dataclass(frozen=True, slots=True)
    class _FallbackPctRes:
        ok: bool
        order_usd: float
        effective_equity_usd: float
        stake_pct: float
        reason: str = "ok"

    def resolve_percent_order_usd(  # type: ignore[misc]
        *,
        effective_equity_usd: float,
        target_pct: float,
        min_order_usd: float = 5.0,
        min_order_max_equity_pct: float = 0.05,
        hard_max_order_usd: float | None = None,
    ) -> _FallbackPctRes:
        eq = float(effective_equity_usd)
        if eq <= 0.0:
            return _FallbackPctRes(False, 0.0, 0.0, 0.0, "non_positive_effective_equity")
        if min_order_usd > 0.0 and min_order_max_equity_pct > 0.0 and min_order_usd > min_order_max_equity_pct * eq + 1e-9:
            return _FallbackPctRes(False, 0.0, eq, 0.0, "min_order_exceeds_5pct_equity")
        order = max(min_order_usd, eq * target_pct)
        if hard_max_order_usd is not None and hard_max_order_usd > 0:
            order = min(order, hard_max_order_usd)
        order = round(order, 2)
        return _FallbackPctRes(order > 0, order, eq, order / eq if eq > 0 else 0.0, "ok")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

logger = logging.getLogger("poly_copy")


def _parse_utc_epoch(raw: Any) -> float | None:
    """Parse Unix seconds/milliseconds or ISO-8601 UTC timestamp to float epoch seconds."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        return val / 1000.0 if val > 1e12 else val
    s = str(raw).strip()
    if not s:
        return None
    try:
        val = float(s)
        if val <= 0:
            return None
        return val / 1000.0 if val > 1e12 else val
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def match_onchain_redeem_for_position(
    position: Position,
    redeem_events: list[dict[str, Any]],
    *,
    single_open_on_condition: bool = True,
) -> tuple[bool, float, float, str]:
    """Match confirmed Data API ``type='REDEEM'`` event(s) against an OPEN DB position.

    Returns ``(matched, payout_usd, settlement_price, note)``.

    Safety guards:
    - Only accepts ``type == 'REDEEM'`` (never ``TRADE``/``BUY``/``SELL``/``MERGE``).
    - Matches by ``token_id``/``asset``/``asset_id`` when present (and verifies ``condition_id``
      if provided); falls back to exact ``condition_id`` (+ outcome if provided) only when
      the event omits token_id and there is a single open position on that condition.
    - Rejects historical REDEEMs older than ``position.opened_at - 60s``.
    - Rejects anomalous payouts exceeding ``position.shares * 1.02 + 0.02``.
    """
    pos_cid = (position.condition_id or "").strip().lower()
    pos_tid = (position.token_id or "").strip()
    pos_outcome = (position.outcome or "").strip().lower()
    opened_ts = _parse_utc_epoch(position.opened_at)

    matched_rows: list[tuple[float, str]] = []
    seen_keys: set[tuple[str, str, str, float | None, float]] = set()

    for ev in redeem_events:
        if not isinstance(ev, dict):
            continue
        if str(ev.get("type") or "").strip().upper() != "REDEEM":
            continue

        ev_cid = str(ev.get("condition_id") or ev.get("conditionId") or "").strip().lower()
        ev_tid = str(ev.get("token_id") or ev.get("asset") or ev.get("asset_id") or "").strip()
        ev_outcome = str(ev.get("outcome") or "").strip().lower()

        if ev_tid:
            if not pos_tid or ev_tid != pos_tid:
                continue
            if ev_cid and pos_cid and ev_cid != pos_cid:
                continue
        else:
            if not ev_cid or not pos_cid or ev_cid != pos_cid:
                continue
            if ev_outcome and pos_outcome:
                if ev_outcome != pos_outcome:
                    continue
            elif not single_open_on_condition:
                continue

        ev_ts = _parse_utc_epoch(ev.get("timestamp"))
        if opened_ts is not None and ev_ts is not None and ev_ts < opened_ts - 60.0:
            continue

        raw_usdc = ev.get("usdc_size")
        if raw_usdc is None:
            raw_usdc = ev.get("usdcSize")
        if raw_usdc is None:
            continue
        try:
            usdc_val = float(raw_usdc)
        except (TypeError, ValueError):
            continue
        if usdc_val < 0.0:
            continue

        tx_hash = str(ev.get("transaction_hash") or ev.get("transactionHash") or "").strip().lower()
        dedup_key = (tx_hash, ev_tid, ev_cid, ev_ts, round(usdc_val, 6))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        matched_rows.append((usdc_val, tx_hash))

    if not matched_rows:
        return False, 0.0, 0.0, "no_matching_redeem"

    total_payout = round(sum(u for u, _ in matched_rows), 6)
    max_expected_payout = max(position.shares * 1.02 + 0.02, 0.02)
    if total_payout > max_expected_payout:
        return (
            False,
            total_payout,
            0.0,
            f"redeem_payout_exceeds_shares (payout=${total_payout:.4f} > shares={position.shares:.4f})",
        )

    if total_payout <= 1e-6:
        settlement_price = 0.0
        outcome_tag = "LOSS"
    else:
        raw_px = (total_payout / position.shares) if position.shares > 0 else 1.0
        if abs(raw_px - 1.0) <= 0.02:
            settlement_price = 1.0
            outcome_tag = "WIN"
        elif abs(raw_px - 0.5) <= 0.02:
            settlement_price = 0.5
            outcome_tag = "VOID_50_50"
        else:
            settlement_price = round(min(max(raw_px, 0.0), 1.0), 6)
            outcome_tag = "WIN"

    first_tx = next((t for _, t in matched_rows if t), "")
    tx_part = f"; tx={first_tx[:18]}" if first_tx else ""
    note = f"resolved_onchain_redeem ({outcome_tag}; source=data_api_redeem; payout=${total_payout:.4f}{tx_part})"
    return True, total_payout, settlement_price, note


@dataclass(frozen=True, slots=True)
class SellPlan:
    action: str  # "SELL" | "SKIP_SELL_DUST"
    shares_to_sell: float
    close_completely: bool
    reason: str


def plan_sell_execution(
    pos_shares: float,
    sell_ratio: float,
    *,
    min_shares: float = 5.0,
    enforce_dust_guard: bool = True,
) -> SellPlan:
    """Apply Polymarket CLOB dust-sell protection (>= 5 shares) for Live mode.

    Rules when `enforce_dust_guard=True`:
    - If total `pos_shares < min_shares`: skip with `SKIP_SELL_DUST`.
    - If `sell_ratio >= 0.999`: sell 100% (`pos_shares`).
    - If partial `shares_to_sell < min_shares`:
      - when `sell_ratio < 0.50` -> skip (`SKIP_SELL_DUST`),
      - when `sell_ratio >= 0.50` -> upgrade to 100% full exit.
    - If remaining shares after partial sell would be `0 < remaining < min_shares`:
      - upgrade to 100% full exit so no unsellable dust remains.
    """
    pos_sh = max(0.0, float(pos_shares))
    ratio = max(0.0, min(1.0, float(sell_ratio)))
    if not enforce_dust_guard or min_shares <= 0.0:
        return SellPlan(
            action="SELL",
            shares_to_sell=pos_sh * ratio,
            close_completely=(ratio >= 0.999),
            reason="paper_proportional",
        )

    if pos_sh < min_shares - 1e-6:
        return SellPlan(
            action="SKIP_SELL_DUST",
            shares_to_sell=0.0,
            close_completely=False,
            reason=f"pos_below_clob_min ({pos_sh:.2f} < {min_shares:.1f} shares)",
        )

    if ratio >= 0.999:
        return SellPlan(
            action="SELL",
            shares_to_sell=pos_sh,
            close_completely=True,
            reason="full_exit",
        )

    desired = pos_sh * ratio
    remaining = pos_sh - desired

    if desired < min_shares - 1e-6:
        if ratio < 0.50:
            return SellPlan(
                action="SKIP_SELL_DUST",
                shares_to_sell=0.0,
                close_completely=False,
                reason=(
                    f"partial_sell_dust (ratio={ratio:.0%} < 50%, "
                    f"shares={desired:.2f} < {min_shares:.1f})"
                ),
            )
        return SellPlan(
            action="SELL",
            shares_to_sell=pos_sh,
            close_completely=True,
            reason=(
                f"dust_upgraded_full_exit (ratio={ratio:.0%} >= 50%, "
                f"partial={desired:.2f} < {min_shares:.1f})"
            ),
        )

    if remaining > 1e-6 and remaining < min_shares - 1e-6:
        return SellPlan(
            action="SELL",
            shares_to_sell=pos_sh,
            close_completely=True,
            reason=(
                f"remainder_dust_upgraded_full_exit (rem={remaining:.2f} < {min_shares:.1f})"
            ),
        )

    return SellPlan(
        action="SELL",
        shares_to_sell=desired,
        close_completely=False,
        reason=f"partial_sell_ok ({desired:.2f} sh, rem={remaining:.2f} sh)",
    )


def evaluate_sell_slippage(
    slippage_pct: float,
    vwap_price: float,
    wallet_price: float,
    *,
    max_sell_slippage_pct: float = 5.0,
    block_non_emergency: bool = False,
) -> tuple[bool, bool, str]:
    """Evaluate SELL slippage without ever blocking emergency exits crashing toward zero.

    Returns (allow_sell, is_warning, note).
    """
    if max_sell_slippage_pct <= 0.0 or slippage_pct <= max_sell_slippage_pct + 1e-9:
        return True, False, ""
    is_emergency = (vwap_price <= 0.15) or (wallet_price <= 0.15)
    if is_emergency:
        return (
            True,
            True,
            f"sell_slip_emergency_override ({slippage_pct:+.2f}% > {max_sell_slippage_pct:.1f}%, px=${vwap_price:.3f})",
        )
    if block_non_emergency:
        return (
            False,
            True,
            f"sell_slip_blocked ({slippage_pct:+.2f}% > {max_sell_slippage_pct:.1f}%)",
        )
    return (
        True,
        True,
        f"sell_slip_warn ({slippage_pct:+.2f}% > {max_sell_slippage_pct:.1f}%)",
    )


@dataclass(frozen=True, slots=True)
class CopySizingPlan:
    ok: bool
    effective_equity_usd: float
    order_usd: float
    stake_pct: float
    max_usd_per_market: float
    max_total_open_usd: float
    min_cash_reserve_usd: float
    reason: str = "ok"
    max_event_exposure_usd: float = 0.0
    conviction_mult: float = 1.0


def compute_copy_sizing(
    effective_equity_usd: float,
    cfg: BotConfig,
    *,
    conviction_mult: float = 1.0,
) -> CopySizingPlan:
    """Compute order size & portfolio caps dynamically (% mode) or statically (legacy fixed mode).

    Applies soft whale conviction scaling `conviction_mult` strictly clamped to `[min_mult, 1.0]`
    so the 3% Wallet Safety Guardrail is never exceeded, while respecting `min_order_usd`.
    """
    eq = max(0.0, float(effective_equity_usd))
    min_mult = max(0.1, min(1.0, float(getattr(cfg, "whale_conviction_min_mult", 0.50))))
    max_mult = max(min_mult, min(1.0, float(getattr(cfg, "whale_conviction_max_mult", 1.00))))
    eff_mult = max(min_mult, min(max_mult, float(conviction_mult)))
    event_pct = float(getattr(cfg, "max_event_exposure_pct", 0.0) or 0.0)

    if str(getattr(cfg, "sizing_mode", "fixed")).strip().lower() == "percent":
        hard_cap = cfg.hard_max_order_usd
        if hard_cap is None and cfg.max_order_usd is not None and cfg.max_order_usd > 0:
            hard_cap = cfg.max_order_usd
        res = resolve_percent_order_usd(
            effective_equity_usd=eq,
            target_pct=cfg.trade_size_pct,
            min_order_usd=cfg.min_order_usd,
            min_order_max_equity_pct=cfg.min_order_max_equity_pct,
            hard_max_order_usd=hard_cap,
        )
        max_event_usd = round(eq * event_pct, 2) if event_pct > 0.0 else 0.0
        if not res.ok:
            return CopySizingPlan(
                ok=False,
                effective_equity_usd=eq,
                order_usd=0.0,
                stake_pct=0.0,
                max_usd_per_market=0.0,
                max_total_open_usd=round(eq * cfg.max_total_open_pct, 2),
                min_cash_reserve_usd=round(eq * cfg.min_cash_reserve_pct, 2),
                reason=res.reason,
                max_event_exposure_usd=max_event_usd,
                conviction_mult=eff_mult,
            )
        base_order_usd = float(res.order_usd)
        order_usd = round(base_order_usd * eff_mult, 2)
        if cfg.min_order_usd > 0.0 and order_usd < cfg.min_order_usd:
            # Respect CLOB min_order_usd floor without ever exceeding the base 3% guardrail
            order_usd = round(min(base_order_usd, float(cfg.min_order_usd)), 2)
        stake_pct = (order_usd / eq) if eq > 0.0 else 0.0
        mkt_cap = round(max(base_order_usd, eq * cfg.max_usd_per_market_pct), 2)
        return CopySizingPlan(
            ok=True,
            effective_equity_usd=eq,
            order_usd=order_usd,
            stake_pct=stake_pct,
            max_usd_per_market=mkt_cap,
            max_total_open_usd=round(eq * cfg.max_total_open_pct, 2),
            min_cash_reserve_usd=round(eq * cfg.min_cash_reserve_pct, 2),
            reason="ok",
            max_event_exposure_usd=max_event_usd,
            conviction_mult=eff_mult,
        )

    base_order_usd = round(float(cfg.trade_size_usd), 2)
    order_usd = round(base_order_usd * eff_mult, 2)
    if cfg.min_order_usd > 0.0 and base_order_usd > 0.0 and order_usd < cfg.min_order_usd:
        order_usd = round(min(base_order_usd, float(cfg.min_order_usd)), 2)
    stake_pct = (order_usd / eq) if eq > 0.0 else 0.0
    max_event_usd = (
        round(max(float(cfg.effective_max_usd_per_market), eq * event_pct), 2)
        if event_pct > 0.0 and eq > 0.0
        else (round(float(cfg.effective_max_usd_per_market), 2) if event_pct > 0.0 else 0.0)
    )
    return CopySizingPlan(
        ok=order_usd > 0.0,
        effective_equity_usd=eq,
        order_usd=order_usd,
        stake_pct=stake_pct,
        max_usd_per_market=float(cfg.effective_max_usd_per_market),
        max_total_open_usd=float(cfg.max_total_open_usd),
        min_cash_reserve_usd=float(cfg.min_cash_reserve_usd),
        reason="ok" if order_usd > 0.0 else "zero_order_size",
        max_event_exposure_usd=max_event_usd,
        conviction_mult=eff_mult,
    )


@dataclass(slots=True)
class PositionValuation:
    position: Position
    mark_price: float
    mark_value_usd: float
    unrealized_pnl_usd: float
    price_source: str  # "best_bid" | "resolved" | "empty_bids_zero" | "fallback_api_error" | "fallback_entry"


@dataclass(slots=True)
class PortfolioSnapshot:
    state: BotState
    valuations: list[PositionValuation]
    open_cost_usd: float
    open_value_usd: float
    equity_usd: float
    unrealized_pnl_usd: float
    total_pnl_usd: float
    total_pnl_pct: float
    daily_pnl_usd: float
    daily_pnl_pct: float
    drawdown_usd: float
    drawdown_pct: float
    daily_base_equity_usd: float = 0.0
    rolling_24h_peak_equity_usd: float = 0.0


class PolyCopyBot:
    """Async Paper-Mode Copy-Trading Simulator for Polymarket."""

    def __init__(self, cfg: BotConfig, executor: ClobExecutor | None = None) -> None:
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.timezone)
        self.db = SimDatabase(cfg.db_path)
        self.api = PolymarketClient(
            timeout=15.0,
            max_retries=2,
            proxy_url=cfg.proxy_url or None,
        )
        self.tg = TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
        if executor is not None:
            self.executor: ClobExecutor | None = executor
        elif cfg.execution_mode in ("LIVE_DRY_RUN", "MICRO_LIVE"):
            if ClobExecutor is None or ClobExecutorConfig is None or load_live_credentials is None:
                raise RuntimeError("shared.clob_executor is required for Live execution mode")
            creds = load_live_credentials()
            guardrails = load_wallet_guardrails() if load_wallet_guardrails is not None else None
            eff_proxy = cfg.proxy_url or creds.proxy_url
            if eff_proxy and not cfg.proxy_url:
                cfg.proxy_url = eff_proxy
                self.api = PolymarketClient(timeout=15.0, max_retries=2, proxy_url=eff_proxy)
            # No fixed upper dollar cap in percent mode (hard_max_order_usd is None)
            hard_cap: float | None = None
            if cfg.sizing_mode != "percent":
                if cfg.hard_max_order_usd is not None and cfg.hard_max_order_usd > 0:
                    hard_cap = cfg.hard_max_order_usd
                elif cfg.max_order_usd is not None and cfg.max_order_usd > 0:
                    hard_cap = cfg.max_order_usd
            elif cfg.hard_max_order_usd is not None and cfg.hard_max_order_usd > 0:
                hard_cap = cfg.hard_max_order_usd

            configured_trade_pct = (
                cfg.trade_size_pct * 100.0 if cfg.sizing_mode == "percent" else None
            )
            raw_guardrail_pct = guardrails.max_trade_pct if guardrails is not None else 3.0
            eff_max_order_pct, guardrail_conflict = resolve_effective_max_order_pct(
                raw_guardrail_pct,
                configured_trade_pct,
                hard_ceiling_pct=HARD_MAX_ORDER_PCT,
                config_max_order_pct=cfg.max_order_pct,
            )
            if guardrail_conflict:
                logger.warning(
                    "GUARDRAIL_SYNC_WARNING [%s]: wallet_configs.max_trade_pct=%.2f%% (src=%s) < "
                    "config trade_size_pct=%.2f%% — raising effective max_order_pct to %.2f%% "
                    "(hard_ceiling=%.1f%%); update users.db wallet_configs!",
                    cfg.bot_id,
                    raw_guardrail_pct,
                    guardrails.source if guardrails is not None else "default",
                    float(configured_trade_pct or 0.0),
                    float(eff_max_order_pct or 0.0),
                    HARD_MAX_ORDER_PCT,
                )

            self.executor = ClobExecutor(
                ClobExecutorConfig(
                    execution_mode=cfg.execution_mode,
                    proxy_url=eff_proxy,
                    require_proxy=True,
                    min_shares=max(5.0, cfg.min_sell_shares),
                    min_order_usd=cfg.min_order_usd,
                    max_order_usd=hard_cap,
                    max_order_pct=eff_max_order_pct,
                    min_order_max_equity_pct=cfg.min_order_max_equity_pct,
                    fee_rate_bps=int(round(cfg.fee_rate * 10_000)),
                    max_consecutive_errors=cfg.max_consecutive_api_errors,
                ),
                credentials=creds,
            )
        else:
            self.executor = None

        self.stop_event = asyncio.Event()
        self._trade_lock = asyncio.Lock()
        self._in_flight_txs: set[str] = set()
        self._in_flight_wallet_tokens: dict[tuple[str, str], float] = {}
        self._in_flight_market_buys: dict[str, int] = {}
        self._in_flight_market_usd: dict[str, float] = {}
        self._in_flight_event_usd: dict[str, float] = {}
        self._in_flight_whale_event_counts: dict[tuple[str, str], int] = {}
        self._last_buy_monotonic: dict[tuple[str, str], float] = {}
        self._whale_cap_log_state: dict[tuple[str, str], tuple[float, int]] = {}
        self._mtm_bid_cache: dict[str, tuple[float, float]] = {}
        self._mm_detector = BilateralMMDetector(
            window_sec=cfg.mm_window_sec,
            market_cooldown_sec=cfg.mm_cooldown_sec,
            wallet_cooldown_sec=cfg.mm_wallet_cooldown_sec,
            static_mm_wallets=[w.address for w in cfg.tracked_wallets if w.is_market_maker],
        )
        self._conviction = WhaleConvictionTracker(
            enabled=cfg.enable_whale_conviction_sizing,
            min_samples=cfg.whale_conviction_min_samples,
            window=cfg.whale_conviction_window,
            min_mult=cfg.whale_conviction_min_mult,
            max_mult=min(1.0, cfg.whale_conviction_max_mult),
            dust_ratio=cfg.whale_conviction_dust_ratio,
        )
        self._config_mtime: float | None = None
        self._vault_db_mtime: float | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._critical_order_tasks: set[asyncio.Task[Any]] = set()
        self._sell_retry_tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._consecutive_api_errors: int = 0
        self._consecutive_rate_limits: int = 0
        self._rate_limit_backoff_sec: float = 0.0
        self._ks_mtm_debounce_ticks: int = 3
        self._ks_daily_mtm_breach_ticks: int = 0
        self._ks_dd_mtm_breach_ticks: int = 0
        self._reconcile_pos_drift_debounce_ticks: int = 2
        self._reconcile_pos_drift_ticks: int = 0
        self._reconcile_pos_drift_recheck_sec: float = 90.0
        self._reconcile_pos_drift_tol_usd: float = 0.50
        self._reconcile_recent_resolve_window_sec: float = 900.0
        self._last_redeem_manual_sell_detected: bool = False
        self._last_redeem_anomalous_detected: bool = False
        self._wallet_labels: dict[str, str] = {}
        self._live_usdc_cache: tuple[float, float] | None = None
        self._last_known_is_active: bool | None = None
        self._last_known_pause_reason: str | None = None

    @property
    def _is_micro_live(self) -> bool:
        return (
            self.cfg.execution_mode == "MICRO_LIVE"
            and self.executor is not None
            and not self.executor.is_dry_run
        )

    def _invalidate_live_usdc_cache(self) -> None:
        self._live_usdc_cache = None

    async def _get_live_usdc_balance(
        self,
        *,
        force: bool = False,
        cache_ttl_sec: float = 20.0,
        exact: bool = False,
    ) -> float | None:
        """Read actual pUSD / USDC.e wallet balance via ClobExecutor in MICRO_LIVE (cached briefly)."""
        if not self._is_micro_live or self.executor is None:
            return None
        now = time.monotonic()
        if not force and not exact and self._live_usdc_cache is not None and (now - self._live_usdc_cache[0]) < cache_ttl_sec:
            return self._live_usdc_cache[1]
        try:
            try:
                bal = await self.executor.get_usdc_balance(exact=exact)
            except TypeError:
                bal = await self.executor.get_usdc_balance()
            if bal is not None and bal >= 0.0:
                self._live_usdc_cache = (now, float(bal))
                return float(bal)
        except Exception as exc:
            logger.warning("Не удалось прочитать реальный баланс pUSD/USDC.e в MICRO_LIVE: %s", exc)
        return self._live_usdc_cache[1] if self._live_usdc_cache is not None else None

    async def _run_shielded_order(self, coro: Any) -> Any:
        """Execute a critical live order+DB commit under asyncio.shield so shutdown waits for it."""
        task = asyncio.create_task(coro)
        self._critical_order_tasks.add(task)
        task.add_done_callback(self._critical_order_tasks.discard)
        return await asyncio.shield(task)

    async def _resolve_fee_schedule(self, condition_id: str) -> tuple[float | None, float]:
        """Resolve cached Gamma feeSchedule `(rate, exponent)` for exact CLOB V2/V3 fee calculation."""
        getter = getattr(self.api, "get_market_fee_schedule", None)
        if callable(getter) and condition_id:
            try:
                rate, exp = await getter(condition_id)
                return float(rate), float(exp)
            except Exception as exc:
                logger.debug("Fee schedule lookup failed for %s: %s", condition_id[:16], exc)
        return None, 1.0

    async def _paper_fee_schedule(self, condition_id: str) -> tuple[float | None, float]:
        """Pure PAPER only: real Gamma feeSchedule for V2/V3 fee parity with Live (None -> flat fee_rate).

        LIVE_DRY_RUN / MICRO_LIVE keep the flat-fee pre-trade simulation untouched; their real fee
        comes from the CLOB executor / on-chain reconciliation.
        """
        if self.executor is not None:
            return None, 1.0
        return await self._resolve_fee_schedule(condition_id)

    def _wallet_ignores_sells(self, address: str) -> bool:
        """Hot-reloaded per-wallet `ignore_whale_sells` (hold copy positions to official resolution)."""
        checker = getattr(self.cfg, "wallet_ignores_sells", None)
        if callable(checker):
            try:
                return bool(checker(address))
            except Exception:  # pragma: no cover - defensive
                return False
        return False

    def _wallet_price_bounds(self, address: str) -> tuple[float, float]:
        """Hot-reloaded per-wallet `(min_whale_price, max_whale_price)` with fallback to global bounds."""
        getter = getattr(self.cfg, "wallet_price_bounds", None)
        if callable(getter):
            try:
                lo, hi = getter(address)
                return float(lo), float(hi)
            except Exception:  # pragma: no cover - defensive
                pass
        return float(self.cfg.min_whale_price), float(self.cfg.max_whale_price)

    @property
    def _execution_status_label(self) -> str:
        if self.cfg.execution_mode == "LIVE_DRY_RUN":
            return "dry_run"
        if self.cfg.execution_mode == "MICRO_LIVE":
            return "live"
        return "paper"

    def _today_local_str(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    def _wallet_label(self, address: str) -> str:
        return self._wallet_labels.get(address.lower(), short_addr(address))

    def _spawn_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def startup(self) -> None:
        await self.db.connect()
        await self.api.start()
        await self.tg.start()

        today_str = self._today_local_str()
        state = await self.db.ensure_bot_state(
            bot_id=self.cfg.bot_id,
            initial_balance_usd=self.cfg.initial_balance_usd,
            today_local_date=today_str,
        )
        self._last_known_is_active = bool(state.is_active)
        self._last_known_pause_reason = state.pause_reason or state.last_pause_reason
        if self._is_micro_live:
            col_status = await self.executor.get_collateral_status(auto_refresh=True) if self.executor else None
            live_usdc = (
                float(col_status["balance_usd"])
                if col_status is not None
                else await self._get_live_usdc_balance(force=True)
            )
            if live_usdc is not None:
                self._live_usdc_cache = (time.monotonic(), float(live_usdc))
                synced = await self.db.sync_clean_initial_balance(
                    self.cfg.bot_id, live_usdc, today_str
                )
                if synced:
                    state = await self.db.get_bot_state(self.cfg.bot_id) or state
                allow_str = (
                    f"{col_status['nonzero_allowances']}/{col_status['total_allowances']}"
                    if col_status is not None
                    else "n/a"
                )
                funder_tag = (
                    f"{self.executor.credentials.funder_address[:10]}…{self.executor.credentials.funder_address[-4:]}"
                    if self.executor and len(self.executor.credentials.funder_address) >= 14
                    else "EOA"
                )
                sig_type = self.executor.credentials.signature_type if self.executor else 0
                logger.info(
                    "MICRO_LIVE баланс кошелька CLOB (pUSD)=$%.2f | nonzero_allowances=%s | funder=%s sig_type=%d (DB cash=$%.2f, clean_sync=%s)",
                    live_usdc,
                    allow_str,
                    funder_tag,
                    sig_type,
                    state.cash_usd,
                    synced,
                )

        now_ts = int(time.time())
        wallets = await self.db.sync_tracked_wallets(
            wallets=self.cfg.tracked_wallets,
            now_ts=now_ts,
            max_catchup_sec=self.cfg.max_catchup_sec,
        )
        self._wallet_labels = {w.address.lower(): (w.label or short_addr(w.address)) for w in wallets}
        await self._backfill_open_position_event_meta()
        await self._warmup_whale_conviction(wallets)
        try:
            cfg_file = Path(self.cfg.config_path)
            if cfg_file.exists():
                self._config_mtime = cfg_file.stat().st_mtime
        except OSError:
            self._config_mtime = None

        sizing_desc = (
            f"percent ({self.cfg.trade_size_pct*100:.1f}%, mkt={self.cfg.max_usd_per_market_pct*100:.1f}%, "
            f"open={self.cfg.max_total_open_pct*100:.0f}%, cash_res={self.cfg.min_cash_reserve_pct*100:.0f}%, "
            f"floor=${self.cfg.min_order_usd:.2f}, hard_cap={self.cfg.hard_max_order_usd})"
            if self.cfg.sizing_mode == "percent"
            else f"fixed (${self.cfg.trade_size_usd:.2f}, max_mkt=${self.cfg.effective_max_usd_per_market:.2f})"
        )
        exec_max_pct_desc = (
            f"max_order_pct={self.executor.cfg.max_order_pct:.1f}%"
            if self.executor is not None and self.executor.cfg.max_order_pct is not None
            else (
                f"max_order_pct={self.cfg.max_order_pct:.1f}%"
                if self.cfg.max_order_pct is not None
                else "max_order_pct=n/a"
            )
        )
        whale_stop_desc = (
            f"-{self.cfg.whale_daily_loss_limit_pct:.1f}%/{self.cfg.whale_consecutive_loss_limit}L/{self.cfg.whale_cooldown_hours:g}h"
            if (self.cfg.whale_daily_loss_limit_pct > 0.0 or self.cfg.whale_consecutive_loss_limit > 0)
            else "off"
        )
        logger.info(
            "Инициализировано состояние бота %s [mode=%s, proxy=%s]: cash=$%.2f, peak=$%.2f, active=%s, wallets=%d, "
            "sizing=%s, trade_size_pct=%.1f%%, %s, max_buys_per_mkt=%dx, dedup=%.0fs, max_open_pos_per_whale=%d, "
            "price=[$%.2f,$%.2f], neg_slip=-%.0f%%, max_spread=%.0f%%, event_cap=%.0f%%, "
            "max_pos_per_whale_event=%d(%.0fh), whale_daily_stop=%s, daily_loss=%.1f%%, max_dd=%.1f%%, "
            "mm_win=%.0fs, conviction=%s, poll=%.1fs (step=%.2fs), reaction_delay=%.1fs",
            state.bot_id,
            self.cfg.execution_mode,
            mask_proxy_url(self.cfg.proxy_url) or "direct",
            state.cash_usd,
            state.peak_equity_usd,
            state.is_active,
            len(wallets),
            sizing_desc,
            self.cfg.trade_size_pct * 100.0,
            exec_max_pct_desc,
            self.cfg.max_buys_per_market,
            self.cfg.market_dedup_cooldown_sec,
            self.cfg.max_open_positions_per_whale,
            self.cfg.min_whale_price,
            self.cfg.max_whale_price,
            self.cfg.max_negative_slippage_pct * 100.0,
            self.cfg.max_relative_spread_pct * 100.0,
            self.cfg.max_event_exposure_pct * 100.0,
            self.cfg.max_positions_per_whale_per_event,
            self.cfg.whale_event_cooldown_hours,
            whale_stop_desc,
            self.cfg.daily_loss_limit_pct,
            self.cfg.max_drawdown_pct,
            self.cfg.mm_window_sec,
            "on" if self.cfg.enable_whale_conviction_sizing else "off",
            self.cfg.poll_interval_sec,
            self.cfg.wallet_poll_delay_sec,
            self.cfg.reaction_delay_sec,
        )
        if not wallets:
            logger.warning(
                "Список tracked_wallets пуст! Добавьте 3-5 кошельков в config.json или через --add-wallet."
            )
        else:
            def _fmt_active_whale(w: TrackedWallet) -> str:
                lo, hi = self._wallet_price_bounds(w.address)
                px_tag = (
                    f",price=[{lo:.2f},{hi:.2f}]"
                    if (abs(lo - self.cfg.min_whale_price) > 1e-6 or abs(hi - self.cfg.max_whale_price) > 1e-6)
                    else ""
                )
                return f"{w.label}(ignore_whale_sells={'true' if self._wallet_ignores_sells(w.address) else 'false'}{px_tag})"

            active_desc = ", ".join(
                _fmt_active_whale(w)
                for w in wallets
                if w.is_active
            )
            logger.info(
                "Активные киты: %d/%d -> %s | paper_fee=%s",
                sum(1 for w in wallets if w.is_active),
                len(wallets),
                active_desc or "-",
                "gamma_v2v3" if self.executor is None else "executor",
            )

        # Geoblock check at startup
        try:
            geoblock = await self.api.check_geoblock()
            logger.info(
                "Geoblock check: blocked=%s ip=%s country=%s region=%s",
                geoblock["blocked"],
                geoblock["ip"],
                geoblock["country"],
                geoblock["region"],
            )
        except PolymarketAPIError as exc:
            logger.warning("Geoblock check failed: %s", exc)
            geoblock = {"blocked": True, "ip": "error", "country": "?", "region": "?"}

        # Register Telegram commands
        self.tg.register_command("status", self.cmd_status)
        self.tg.register_command("positions", self.cmd_positions)
        self.tg.register_command("stats", self.cmd_stats)
        self.tg.register_command("pause", self.cmd_pause)
        self.tg.register_command("resume", self.cmd_resume)
        self.tg.register_command("help", self.cmd_help)
        self.tg.register_command("start", self.cmd_help)

        tg_sent = await self.tg.notify_startup(
            bot_id=self.cfg.bot_id,
            geoblock=geoblock,
            wallets_count=len(wallets),
            cash_usd=state.cash_usd,
            is_active=state.is_active,
            pause_reason=state.pause_reason,
        )
        if tg_sent:
            logger.info("Стартовое сообщение успешно отправлено в Telegram (chat_id=%s)", self.cfg.telegram_chat_id)
        elif self.tg.enabled:
            logger.warning("Не удалось отправить стартовое сообщение в Telegram (chat_id=%s)", self.cfg.telegram_chat_id)

    async def _backfill_open_position_event_meta(self) -> None:
        """Populate missing `event_slug` / `neg_risk_market_id` for existing OPEN positions from Gamma."""
        getter = getattr(self.api, "get_market_event_meta", None)
        if not callable(getter):
            return
        try:
            open_positions = await self.db.get_open_positions(self.cfg.bot_id)
        except Exception as exc:
            logger.warning("Не удалось прочитать открытые позиции для backfill event_slug: %s", exc)
            return

        updated = 0
        for pos in open_positions:
            if pos.event_slug or not pos.condition_id:
                continue
            try:
                slug, nrm = await getter(pos.condition_id)
                if slug or nrm:
                    await self.db.update_position_event_meta(
                        pos.id,
                        event_slug=slug,
                        neg_risk_market_id=nrm,
                    )
                    updated += 1
            except Exception as exc:
                logger.warning(
                    "Backfill event_slug для pos#%d (%s) не удался: %s",
                    pos.id,
                    pos.condition_id[:16],
                    exc,
                )
        if updated > 0:
            logger.info(
                "Backfill event_slug/negRiskMarketID выполнен для %d открытых позиций",
                updated,
            )

    async def _warmup_whale_conviction(self, wallets: list[TrackedWallet]) -> None:
        """Seed recent BUY fill sizes per active whale at startup for conviction sizing (best-effort)."""
        if not self.cfg.enable_whale_conviction_sizing or not wallets:
            return
        getter = getattr(self.api, "get_user_activity", None)
        if not callable(getter):
            return
        active_wallets = [w for w in wallets if w.is_active]
        if not active_wallets:
            return

        limit = max(25, min(100, int(self.cfg.whale_conviction_window)))
        seeded_parts: list[str] = []
        for idx, w in enumerate(active_wallets):
            if self.stop_event.is_set():
                break
            try:
                events, _ = await getter(
                    user=w.address,
                    activity_type="TRADE",
                    limit=limit,
                )
                buys = [
                    ev
                    for ev in events
                    if str(ev.get("type") or "").upper() == "TRADE"
                    and str(ev.get("side") or "").upper() == "BUY"
                ]
                buys.sort(key=lambda e: int(e.get("timestamp") or 0))
                for ev in buys:
                    px = float(ev.get("price") or 0.0)
                    sz = float(ev.get("size") or 0.0)
                    usdc = float(ev.get("usdc_size") or 0.0)
                    if usdc <= 0.0 and sz > 0.0 and px > 0.0:
                        usdc = sz * px
                    if usdc >= self.cfg.min_whale_trade_usd:
                        tx = str(ev.get("transaction_hash") or "").strip()
                        self._conviction.record_fill(w.address, usdc, tx)
                med, cnt = self._conviction.get_median_fill(w.address)
                med_txt = f"${med:.0f}" if med is not None else "n/a"
                seeded_parts.append(f"{w.label.split(' · ')[0]}(n={cnt},med={med_txt})")
            except Exception as exc:
                logger.warning("Warmup whale conviction для %s не удался: %s", w.label, exc)
            if (
                self.cfg.wallet_poll_delay_sec > 0.0
                and idx < len(active_wallets) - 1
                and not self.stop_event.is_set()
            ):
                await self._sleep_cancelable(self.cfg.wallet_poll_delay_sec)

        if seeded_parts:
            logger.info("Whale conviction warmup: %s", ", ".join(seeded_parts))

    async def shutdown(self) -> None:
        logger.info("Остановка бота %s...", self.cfg.bot_id)
        self.stop_event.set()
        if self._critical_order_tasks:
            logger.info(
                "Ожидаем завершения %d активных ордеров (asyncio.shield) перед остановкой...",
                len(self._critical_order_tasks),
            )
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(self._critical_order_tasks), return_exceptions=True),
                    timeout=20.0,
                )
            except asyncio.TimeoutError:
                logger.critical(
                    "Таймаут ожидания активных ордеров на shutdown (%d задач остались незавершёнными)!",
                    len(self._critical_order_tasks),
                )
        for retry_task in list(self._sell_retry_tasks.values()):
            retry_task.cancel()
        if self._sell_retry_tasks:
            await asyncio.gather(*list(self._sell_retry_tasks.values()), return_exceptions=True)
            self._sell_retry_tasks.clear()
        if self._bg_tasks:
            for task in list(self._bg_tasks):
                task.cancel()
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        await self.tg.close()
        await self.api.close()
        await self.db.close()
        logger.info("Бот %s корректно остановлен.", self.cfg.bot_id)

    async def run_forever(self) -> None:
        await self.startup()
        loops = [
            asyncio.create_task(self.poll_wallets_loop(), name="poll_wallets"),
            asyncio.create_task(self.resolution_loop(), name="resolution_loop"),
            asyncio.create_task(self.kill_switch_loop(), name="kill_switch_loop"),
            asyncio.create_task(self.daily_report_loop(), name="daily_report_loop"),
            asyncio.create_task(self.tg.run_polling_loop(self.stop_event), name="telegram_poll"),
        ]
        if self._is_micro_live:
            loops.append(
                asyncio.create_task(self.reconcile_onchain_loop(), name="reconcile_onchain_loop")
            )
        try:
            await self.stop_event.wait()
        finally:
            for task in loops:
                task.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            await self.shutdown()

    async def _sleep_cancelable(self, seconds: float) -> None:
        if seconds <= 0.0:
            return
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------------
    # Error tracking & Kill-Switch
    # ------------------------------------------------------------------
    async def _record_api_success(self) -> None:
        self._consecutive_api_errors = 0
        self._consecutive_rate_limits = 0
        self._rate_limit_backoff_sec = 0.0

    async def _record_rate_limit(self, context: str, exc: PolymarketRateLimitError) -> float:
        """Soft exponential backoff on HTTP 429 without falsely tripping Kill-Switch on bursts."""
        self._consecutive_rate_limits += 1
        base = max(float(getattr(exc, "retry_after_sec", 5.0)), float(self.cfg.poll_interval_sec))
        backoff = min(30.0, round(base * (2 ** min(self._consecutive_rate_limits - 1, 2)), 1))
        self._rate_limit_backoff_sec = backoff
        logger.warning(
            "Мягкий rate-limit HTTP 429 [%s] (цикл %d) — пауза %.1f сек без остановки Kill-Switch: %s",
            context,
            self._consecutive_rate_limits,
            backoff,
            exc,
        )
        return backoff

    async def _record_api_error(self, context: str, exc: Exception) -> None:
        if isinstance(exc, PolymarketRateLimitError):
            await self._record_rate_limit(context, exc)
            return
        self._consecutive_api_errors += 1
        logger.error(
            "Критическая ошибка API (%d/%d) [%s]: %s",
            self._consecutive_api_errors,
            self.cfg.max_consecutive_api_errors,
            context,
            exc,
        )
        if self._consecutive_api_errors >= self.cfg.max_consecutive_api_errors:
            state = await self.db.get_bot_state(self.cfg.bot_id)
            if state and state.is_active:
                reason = (
                    f"{self._consecutive_api_errors} consecutive critical API errors "
                    f"(last in {context}: {str(exc)[:140]})"
                )
                await self._trigger_kill_switch(reason, snapshot=None)

    async def _trigger_kill_switch(
        self,
        reason: str,
        snapshot: PortfolioSnapshot | None = None,
    ) -> None:
        await self.db.set_bot_active(self.cfg.bot_id, is_active=False, pause_reason=reason)
        self._last_known_is_active = False
        self._last_known_pause_reason = reason
        self._consecutive_api_errors = 0
        self._ks_daily_mtm_breach_ticks = 0
        self._ks_dd_mtm_breach_ticks = 0
        logger.critical("KILL-SWITCH СРАБОТАЛ: %s", reason)

        if snapshot is None:
            state = await self.db.get_bot_state(self.cfg.bot_id)
            open_cost = await self.db.get_total_open_cost(self.cfg.bot_id)
            cash = state.cash_usd if state else 0.0
            equity = cash + open_cost
            peak = state.peak_equity_usd if state else equity
            daily_start = state.daily_start_equity_usd if state else equity
            daily_pnl = equity - daily_start
            daily_pct = (daily_pnl / daily_start * 100.0) if daily_start > 0 else 0.0
            dd_pct = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        else:
            equity = snapshot.equity_usd
            cash = snapshot.state.cash_usd
            ks_base = snapshot.daily_base_equity_usd or snapshot.state.daily_start_equity_usd
            daily_pnl = equity - ks_base
            daily_pct = (daily_pnl / ks_base * 100.0) if ks_base > 0 else snapshot.daily_pnl_pct
            peak = snapshot.state.peak_equity_usd
            dd_pct = snapshot.drawdown_pct

        await self.tg.notify_kill_switch(
            reason=reason,
            equity_usd=equity,
            cash_usd=cash,
            daily_pnl_usd=daily_pnl,
            daily_pnl_pct=daily_pct,
            peak_equity_usd=peak,
            drawdown_pct=dd_pct,
        )

    # ------------------------------------------------------------------
    # Portfolio valuation (cash + live best bids)
    # ------------------------------------------------------------------
    async def compute_portfolio_snapshot(
        self,
        update_watermarks: bool = False,
        *,
        now_epoch: float | None = None,
    ) -> PortfolioSnapshot:
        state = await self.db.get_bot_state(self.cfg.bot_id)
        assert state is not None
        open_positions = await self.db.get_open_positions(self.cfg.bot_id)

        valuations: list[PositionValuation] = []
        open_cost_usd = 0.0
        open_value_usd = 0.0

        # Cache books & market metadata within one valuation pass
        book_cache: dict[str, dict[str, Any] | None] = {}
        clob_market_cache: dict[str, dict[str, Any] | None] = {}
        gamma_cache: dict[str, dict[str, Any] | None] = {}

        for pos in open_positions:
            open_cost_usd += pos.cost_usd
            if pos.token_id not in book_cache:
                try:
                    book_cache[pos.token_id] = await self.api.get_orderbook(pos.token_id)
                except PolymarketAPIError:
                    book_cache[pos.token_id] = None

            book = book_cache[pos.token_id]
            best_bid = get_best_bid(book) if book is not None else None
            price_source = "best_bid"

            if best_bid is not None:
                mark_price = best_bid
            else:
                # If CLOB book is missing (API error) or has no bids (e.g., losing token waiting for resolution),
                # inspect CLOB & Gamma resolution before valuing.
                if pos.condition_id not in clob_market_cache:
                    try:
                        clob_market_cache[pos.condition_id] = await self.api.get_clob_market(
                            pos.condition_id
                        )
                    except PolymarketAPIError:
                        clob_market_cache[pos.condition_id] = None

                clob_mkt = clob_market_cache[pos.condition_id]
                is_res, settle_px, _ = resolve_position_from_sources(
                    clob_mkt, None, pos.token_id, pos.outcome
                )
                if not is_res:
                    if pos.condition_id not in gamma_cache:
                        try:
                            gamma_cache[pos.condition_id] = await self.api.get_market_by_condition(
                                pos.condition_id, include_closed=True
                            )
                        except PolymarketAPIError:
                            gamma_cache[pos.condition_id] = None
                    is_res, settle_px, _ = resolve_position_from_sources(
                        clob_mkt, gamma_cache[pos.condition_id], pos.token_id, pos.outcome
                    )

                if is_res and settle_px is not None:
                    mark_price = settle_px
                    price_source = "resolved"
                elif book is None:
                    # API failure fetching CLOB orderbook: safe fallback to entry price
                    mark_price = pos.avg_entry_price
                    price_source = "fallback_api_error"
                elif get_best_ask(book) is not None:
                    # Valid CLOB book with empty bids and active asks (e.g., dead token ask=$0.001):
                    # liquidation value is $0.00 — NEVER inflate back to avg_entry_price!
                    mark_price = 0.0
                    price_source = "empty_bids_zero"
                else:
                    # Valid book with both bids and asks empty and market not resolved yet
                    mark_price = pos.avg_entry_price
                    price_source = "fallback_entry"

            val = pos.shares * mark_price
            open_value_usd += val
            valuations.append(
                PositionValuation(
                    position=pos,
                    mark_price=mark_price,
                    mark_value_usd=val,
                    unrealized_pnl_usd=val - pos.cost_usd,
                    price_source=price_source,
                )
            )

        realized_equity_usd = state.cash_usd + open_cost_usd
        equity_usd = state.cash_usd + open_value_usd

        # Midnight local-time reset for daily_start_equity_usd (honest MTM)
        # & High-Water Mark peak update strictly from realized_equity (immune to 1-min live MTM spikes)
        today_str = self._today_local_str()
        peak_equity = max(state.peak_equity_usd, realized_equity_usd)
        daily_start = state.daily_start_equity_usd
        reset_date = state.daily_reset_date or today_str

        if state.daily_reset_date != today_str:
            daily_start = equity_usd
            reset_date = today_str
            logger.info("Новый торговый день (%s): daily_start_equity_usd = $%.2f", today_str, daily_start)

        if update_watermarks and (
            peak_equity != state.peak_equity_usd
            or daily_start != state.daily_start_equity_usd
            or reset_date != state.daily_reset_date
        ):
            await self.db.update_equity_watermarks(
                bot_id=self.cfg.bot_id,
                peak_equity_usd=peak_equity,
                daily_start_equity_usd=daily_start,
                daily_reset_date=reset_date,
            )
            state.peak_equity_usd = peak_equity
            state.daily_start_equity_usd = daily_start
            state.daily_reset_date = reset_date

        if update_watermarks:
            await self.db.record_equity_sample(
                self.cfg.bot_id,
                equity_usd=equity_usd,
                realized_equity_usd=realized_equity_usd,
                now_epoch=now_epoch,
            )

        rolling_24h_peak = await self.db.get_rolling_24h_peak_equity(
            self.cfg.bot_id,
            window_hours=24.0,
            now_epoch=now_epoch,
        )
        if rolling_24h_peak is None:
            rolling_24h_peak = realized_equity_usd
        else:
            rolling_24h_peak = max(rolling_24h_peak, realized_equity_usd)
        daily_base = max(daily_start, rolling_24h_peak)

        unrealized_pnl = open_value_usd - open_cost_usd
        total_pnl = equity_usd - state.initial_balance_usd
        total_pnl_pct = (total_pnl / state.initial_balance_usd * 100.0) if state.initial_balance_usd > 0 else 0.0
        daily_pnl = equity_usd - daily_start
        daily_pnl_pct = (daily_pnl / daily_start * 100.0) if daily_start > 0 else 0.0
        drawdown_usd = max(0.0, peak_equity - equity_usd)
        drawdown_pct = (drawdown_usd / peak_equity * 100.0) if peak_equity > 0 else 0.0

        return PortfolioSnapshot(
            state=state,
            valuations=valuations,
            open_cost_usd=open_cost_usd,
            open_value_usd=open_value_usd,
            equity_usd=equity_usd,
            unrealized_pnl_usd=unrealized_pnl,
            total_pnl_usd=total_pnl,
            total_pnl_pct=total_pnl_pct,
            daily_pnl_usd=daily_pnl,
            daily_pnl_pct=daily_pnl_pct,
            drawdown_usd=drawdown_usd,
            drawdown_pct=drawdown_pct,
            daily_base_equity_usd=daily_base,
            rolling_24h_peak_equity_usd=rolling_24h_peak,
        )

    # ------------------------------------------------------------------
    # Loop 1: Wallet Activity Polling (every 12s)
    # ------------------------------------------------------------------
    async def _maybe_hot_sync_wallets_from_config(self) -> None:
        """Hot-reload wallets, key risk/sizing params, and executor guardrails without restart."""
        cfg_file = Path(self.cfg.config_path)
        cfg_changed = False
        cfg_mtime: float | None = None
        try:
            if cfg_file.exists():
                cfg_mtime = cfg_file.stat().st_mtime
                if self._config_mtime is None or abs(cfg_mtime - self._config_mtime) >= 1e-6:
                    cfg_changed = True
        except OSError:
            cfg_changed = False

        vault_changed = False
        vault_mtime: float | None = None
        if self.executor is not None and load_wallet_guardrails is not None:
            vault_path = Path(os.getenv("POLY_VAULT_DB_PATH") or "/vault_ro/users.db")
            try:
                if vault_path.exists():
                    vault_mtime = vault_path.stat().st_mtime
                    if self._vault_db_mtime is not None and abs(vault_mtime - self._vault_db_mtime) >= 1e-6:
                        vault_changed = True
                    elif self._vault_db_mtime is None:
                        self._vault_db_mtime = vault_mtime
            except OSError:
                vault_changed = False

        if not cfg_changed and not vault_changed:
            return

        if cfg_changed:
            try:
                reloaded = load_config(str(cfg_file))
                if reloaded.tracked_wallets:
                    await self.db.sync_wallet_active_flags(reloaded.tracked_wallets, int(time.time()))
                    self.cfg.tracked_wallets = reloaded.tracked_wallets
                    self._mm_detector.sync_static_wallets(
                        [w.address for w in reloaded.tracked_wallets if w.is_market_maker]
                    )
                    logger.info(
                        "Hot-sync tracked_wallets из %s: активных %d/%d",
                        cfg_file,
                        sum(1 for w in reloaded.tracked_wallets if w.is_active),
                        len(reloaded.tracked_wallets),
                    )
                # Sync sizing & risk parameters hot-reloaded from config.json
                self.cfg.ignore_whale_sells = reloaded.ignore_whale_sells
                self.cfg.trade_size_pct = reloaded.trade_size_pct
                self.cfg.max_usd_per_market_pct = reloaded.max_usd_per_market_pct
                self.cfg.max_order_pct = reloaded.max_order_pct
                self.cfg.max_total_open_pct = reloaded.max_total_open_pct
                self.cfg.min_cash_reserve_pct = reloaded.min_cash_reserve_pct
                self.cfg.max_event_exposure_pct = reloaded.max_event_exposure_pct
                self.cfg.max_positions_per_whale_per_event = reloaded.max_positions_per_whale_per_event
                self.cfg.whale_event_cooldown_hours = reloaded.whale_event_cooldown_hours
                self.cfg.whale_daily_loss_limit_pct = reloaded.whale_daily_loss_limit_pct
                self.cfg.whale_consecutive_loss_limit = reloaded.whale_consecutive_loss_limit
                self.cfg.whale_cooldown_hours = reloaded.whale_cooldown_hours
                self.cfg.daily_loss_limit_pct = reloaded.daily_loss_limit_pct
                self.cfg.max_drawdown_pct = reloaded.max_drawdown_pct
                self.cfg.ks_debounce_fact_drawdown = reloaded.ks_debounce_fact_drawdown
                self.cfg.min_whale_price = reloaded.min_whale_price
                self.cfg.max_whale_price = reloaded.max_whale_price
                self.cfg.max_days_to_resolution = reloaded.max_days_to_resolution
                self.cfg.max_open_positions_per_whale = reloaded.max_open_positions_per_whale
                self.cfg.max_buys_per_market = reloaded.max_buys_per_market
                self._config_mtime = cfg_mtime
            except Exception as exc:
                logger.warning("Не удалось выполнить hot-sync %s: %s", cfg_file, exc)

        if self.executor is not None and (cfg_changed or vault_changed):
            sync_fn = getattr(self.executor, "sync_guardrails", None)
            if callable(sync_fn):
                try:
                    configured_trade_pct = (
                        self.cfg.trade_size_pct * 100.0 if self.cfg.sizing_mode == "percent" else None
                    )
                    try:
                        sync_fn(
                            configured_trade_pct=configured_trade_pct,
                            config_max_order_pct=self.cfg.max_order_pct,
                        )
                    except TypeError:
                        sync_fn(configured_trade_pct=configured_trade_pct)
                    if vault_mtime is not None:
                        self._vault_db_mtime = vault_mtime
                except Exception as exc:
                    logger.warning("Не удалось синхронизировать guardrails executor: %s", exc)

    async def poll_wallets_loop(self) -> None:
        logger.info("Запущен цикл опроса кошельков (интервал %.1f сек)", self.cfg.poll_interval_sec)
        while not self.stop_event.is_set():
            cycle_start = time.monotonic()
            try:
                await self._check_manual_resume_reanchor(source="poll_wallets_loop")
                await self._maybe_hot_sync_wallets_from_config()
                wallets = await self.db.get_active_wallets()
                self._wallet_labels = {
                    w.address.lower(): (w.label or short_addr(w.address)) for w in wallets
                }
                if wallets:
                    any_success = False
                    rate_limited_backoff = 0.0
                    for idx, wallet in enumerate(wallets):
                        if self.stop_event.is_set():
                            break
                        try:
                            ok = await self._poll_single_wallet(wallet)
                        except PolymarketRateLimitError as rl_exc:
                            rate_limited_backoff = await self._record_rate_limit(
                                f"activity:{wallet.label}", rl_exc
                            )
                            break
                        if ok:
                            any_success = True
                        if (
                            self.cfg.wallet_poll_delay_sec > 0
                            and idx < len(wallets) - 1
                            and not self.stop_event.is_set()
                        ):
                            await self._sleep_cancelable(self.cfg.wallet_poll_delay_sec)
                    if any_success and rate_limited_backoff <= 0.0:
                        await self._record_api_success()
                    if rate_limited_backoff > 0.0 and not self.stop_event.is_set():
                        await self._sleep_cancelable(rate_limited_backoff)
                        continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                await self._record_api_error("poll_wallets_loop", exc)

            elapsed = time.monotonic() - cycle_start
            sleep_for = max(0.5, self.cfg.poll_interval_sec - elapsed)
            await self._sleep_cancelable(sleep_for)

    async def _poll_single_wallet(self, wallet: TrackedWallet) -> bool:
        try:
            # Small 5s overlap catches late-indexed same-second fills; tx_hash UNIQUE prevents duplicates
            query_start = max(0, wallet.last_processed_ts - 5)
            events, _ = await self.api.get_user_activity(
                user=wallet.address,
                activity_type="TRADE",
                limit=100,
                start=query_start,
            )
        except PolymarketRateLimitError:
            raise
        except PolymarketAPIError as exc:
            await self._record_api_error(f"activity:{wallet.label}", exc)
            return False

        # Filter strictly >= wallet.last_processed_ts and sort chronologically
        fresh: list[dict[str, Any]] = []
        for ev in events:
            if str(ev.get("type") or "").upper() != "TRADE":
                continue
            ts = int(ev.get("timestamp") or 0)
            if ts < wallet.last_processed_ts:
                continue
            fresh.append(ev)

        fresh.sort(key=lambda e: int(e.get("timestamp") or 0))
        max_ts = wallet.last_processed_ts

        # P0-1: Pre-scan ALL BUY events in the current poll batch BEFORE processing any trade
        # so bilateral market-making (two opposite token_ids of the same condition_id in one poll)
        # blocks BOTH legs.
        if fresh:
            flagged_mm = self._mm_detector.ingest_batch(wallet.address, fresh)
            if flagged_mm:
                logger.warning(
                    "SKIP_MARKET_MAKER (batch) [%s] обнаружена двусторонняя покупка в окне %.0fs по condition_id=%s",
                    wallet.label,
                    self.cfg.mm_window_sec,
                    ",".join(c[:16] for c in sorted(flagged_mm)),
                )

        for ev in fresh:
            ts = int(ev.get("timestamp") or 0)
            if ts > max_ts:
                max_ts = ts

            tx_hash = str(ev.get("transaction_hash") or "").strip()
            if not tx_hash:
                continue
            if tx_hash in self._in_flight_txs or await self.db.tx_exists(tx_hash):
                continue

            side = str(ev.get("side") or "").upper()
            if side == "BUY":
                await self._handle_whale_buy(wallet, ev)
            elif side == "SELL":
                await self._handle_whale_sell(wallet, ev)

        if max_ts > wallet.last_processed_ts:
            await self.db.update_wallet_ts(wallet.address, max_ts)

        return True

    # ------------------------------------------------------------------
    # BUY Signal Handling
    # ------------------------------------------------------------------
    async def _check_whale_open_cap(
        self,
        source_wallet: str,
        token_id: str,
    ) -> tuple[bool, str]:
        """Enforce max_open_positions_per_whale for NEW markets only.

        Adding to an already-open position `(source_wallet, token_id)` is always allowed
        by this guard (subject to market/total exposure limits).
        """
        limit = int(self.cfg.max_open_positions_per_whale or 0)
        if limit <= 0:
            return True, "disabled"

        existing = await self.db.get_open_position_for_wallet_token(
            self.cfg.bot_id, source_wallet, token_id
        )
        if existing is not None:
            return True, "same_position_add"

        open_cnt = await self.db.get_whale_open_positions_count(self.cfg.bot_id, source_wallet)
        if open_cnt >= limit:
            return False, f"whale_open_cap ({open_cnt} >= {limit})"
        return True, "ok"

    async def _check_dedup_cooldown(
        self,
        source_wallet: str,
        token_id: str,
        *,
        include_in_flight: bool = True,
    ) -> tuple[bool, str]:
        """Prevent duplicate copying of split-fills for the same (whale, token) within cooldown window."""
        cooldown = float(self.cfg.market_dedup_cooldown_sec or 0.0)
        key = (source_wallet.strip().lower(), str(token_id))
        now_mono = time.monotonic()

        if include_in_flight and key in self._in_flight_wallet_tokens:
            age = max(0.0, now_mono - self._in_flight_wallet_tokens[key])
            return False, f"split_fill_in_flight ({age:.1f}s, cooldown={cooldown:.0f}s)"

        if cooldown <= 0.0:
            return True, "disabled"

        last_mono = self._last_buy_monotonic.get(key)
        if last_mono is not None:
            age = max(0.0, now_mono - last_mono)
            if age < cooldown:
                return False, f"dedup_cooldown ({age:.0f}s < {cooldown:.0f}s)"

        db_age = await self.db.get_recent_wallet_token_buy_age_sec(
            self.cfg.bot_id, source_wallet, token_id
        )
        if db_age is not None and db_age < cooldown:
            return False, f"dedup_cooldown ({db_age:.0f}s < {cooldown:.0f}s)"

        return True, "ok"

    async def _compute_effective_equity_usd(self, *, cache_ttl_sec: float = 30.0) -> float:
        """Compute conservative effective_equity = min(realized_equity, mtm_equity).

        Uses a short-TTL bid cache + concurrent orderbook fetches so whale copy latency stays low.
        In legacy fixed mode, returns realized_equity without issuing extra orderbook calls.
        """
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            return 0.0
        live_usdc = await self._get_live_usdc_balance() if self._is_micro_live else None
        effective_cash = float(live_usdc) if live_usdc is not None else float(state.cash_usd)
        open_positions = await self.db.get_open_positions(self.cfg.bot_id)
        if not open_positions:
            return max(0.0, effective_cash)

        open_cost = sum(float(p.cost_usd) for p in open_positions)
        if str(getattr(self.cfg, "sizing_mode", "fixed")).strip().lower() != "percent":
            return max(0.0, effective_cash + open_cost)

        now = time.monotonic()
        missing_tokens: list[str] = []
        unique_tokens = {p.token_id for p in open_positions}
        for tid in unique_tokens:
            cached = self._mtm_bid_cache.get(tid)
            if cached is None or (now - cached[0]) >= cache_ttl_sec:
                missing_tokens.append(tid)

        if missing_tokens:
            async def _fetch_bid(tid: str) -> tuple[str, float | None]:
                try:
                    book = await self.api.get_orderbook(tid)
                    if book is None:
                        return tid, None
                    bid = get_best_bid(book)
                    if bid is not None:
                        return tid, bid
                    if get_best_ask(book) is not None:
                        return tid, 0.0
                    return tid, None
                except Exception:
                    return tid, None

            results = await asyncio.gather(*(_fetch_bid(t) for t in missing_tokens))
            for tid, bid in results:
                if bid is not None:
                    self._mtm_bid_cache[tid] = (now, bid)

        open_mtm = 0.0
        for pos in open_positions:
            cached = self._mtm_bid_cache.get(pos.token_id)
            mark_px = cached[1] if cached is not None else float(pos.avg_entry_price)
            open_mtm += float(pos.shares) * mark_px

        return compute_effective_equity(effective_cash, open_cost, open_mtm)

    def _should_log_whale_cap(
        self,
        wallet_addr: str,
        condition_id: str,
        *,
        now_mono: float | None = None,
    ) -> tuple[bool, int]:
        """Throttle noisy SKIP_WHALE_CAP Docker logs per (whale, condition_id) while preserving counts.

        Returns (should_emit_log, suppressed_count_since_last_log).
        """
        throttle = float(getattr(self.cfg, "whale_cap_log_throttle_sec", 1200.0) or 0.0)
        if throttle <= 0.0:
            return True, 0
        now = time.monotonic() if now_mono is None else float(now_mono)
        key = (wallet_addr.strip().lower(), str(condition_id).strip().lower())
        entry = self._whale_cap_log_state.get(key)
        if entry is None:
            self._whale_cap_log_state[key] = (now, 0)
            if len(self._whale_cap_log_state) > 2000:
                cutoff = now - throttle * 2.0
                self._whale_cap_log_state = {
                    k: v for k, v in self._whale_cap_log_state.items() if v[0] >= cutoff
                }
            return True, 0

        last_ts, suppressed = entry
        if (now - last_ts) >= throttle:
            self._whale_cap_log_state[key] = (now, 0)
            return True, suppressed

        self._whale_cap_log_state[key] = (last_ts, suppressed + 1)
        return False, suppressed + 1

    async def _check_market_cap(
        self,
        condition_id: str,
        order_usd: float,
        *,
        include_in_flight: bool = True,
        max_usd_override: float | None = None,
    ) -> tuple[bool, str]:
        """Enforce hard per-market limits: max_buys_per_market and max_usd_per_market."""
        max_buys = int(self.cfg.max_buys_per_market or 0)
        max_usd = float(max_usd_override) if max_usd_override is not None else float(self.cfg.effective_max_usd_per_market)

        db_buys = await self.db.get_market_open_buy_count(self.cfg.bot_id, condition_id)
        db_cost = await self.db.get_market_open_cost(self.cfg.bot_id, condition_id)

        pending_buys = self._in_flight_market_buys.get(condition_id, 0) if include_in_flight else 0
        pending_usd = self._in_flight_market_usd.get(condition_id, 0.0) if include_in_flight else 0.0

        total_buys = db_buys + pending_buys
        total_cost = db_cost + pending_usd

        if max_buys > 0 and total_buys >= max_buys:
            return False, f"market_buys_cap ({total_buys} >= {max_buys})"

        if max_usd > 0.0 and total_cost + order_usd > max_usd + 1e-9:
            return (
                False,
                f"market_usd_cap (${total_cost:.2f} + ${order_usd:.2f} > ${max_usd:.2f})",
            )

        return True, "ok"

    @staticmethod
    def _event_keys(event_slug: str = "", neg_risk_market_id: str = "") -> tuple[str, ...]:
        keys: list[str] = []
        slug = normalize_event_slug(event_slug)
        nrm = (neg_risk_market_id or "").strip().lower()
        if slug:
            keys.append(f"slug:{slug}")
        if nrm:
            keys.append(f"nrm:{nrm}")
        return tuple(keys)

    async def _resolve_event_meta(
        self,
        condition_id: str,
        ev: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Resolve normalized `(event_slug, neg_risk_market_id)` from event payload + cached Gamma API."""
        slug, nrm = extract_event_meta_from_event(ev)
        if (not slug or not nrm) and condition_id:
            getter = getattr(self.api, "get_market_event_meta", None)
            if callable(getter):
                try:
                    g_slug, g_nrm = await getter(condition_id)
                    slug = slug or normalize_event_slug(g_slug)
                    nrm = nrm or g_nrm
                except PolymarketAPIError as exc:
                    logger.debug(
                        "Gamma event_slug lookup failed for %s: %s",
                        condition_id[:16],
                        exc,
                    )
        return normalize_event_slug(slug), nrm

    async def _compute_whale_open_floating_pnl(
        self,
        source_wallet: str,
        *,
        cache_ttl_sec: float = 30.0,
    ) -> float:
        """Compute floating MTM unrealized PnL across currently OPEN positions of a single whale."""
        wallet_norm = (source_wallet or "").strip().lower()
        open_positions = await self.db.get_open_positions(self.cfg.bot_id)
        whale_open = [p for p in open_positions if (p.source_wallet or "").strip().lower() == wallet_norm]
        if not whale_open:
            return 0.0

        now_mono = time.monotonic()
        floating = 0.0
        for pos in whale_open:
            cached = self._mtm_bid_cache.get(pos.token_id)
            if cached is not None and (now_mono - cached[0]) < cache_ttl_sec:
                mark_px = cached[1]
            else:
                mark_px = float(pos.avg_entry_price)
                try:
                    book = await self.api.get_orderbook(pos.token_id)
                    if book is not None:
                        bid = get_best_bid(book)
                        if bid is not None:
                            mark_px = bid
                            self._mtm_bid_cache[pos.token_id] = (now_mono, mark_px)
                        elif get_best_ask(book) is not None:
                            mark_px = 0.0
                            self._mtm_bid_cache[pos.token_id] = (now_mono, mark_px)
                except Exception:
                    pass
            floating += (float(pos.shares) * mark_px) - float(pos.cost_usd)
        return round(floating, 6)

    async def _check_whale_daily_stop(
        self,
        wallet: TrackedWallet,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        """Enforce per-whale rolling 24h loss limit and consecutive LOSS stop with 20h auto-cooldown.

        Blocks ONLY this whale (`SKIP_WHALE_DAILY_STOP`) while leaving all other whales active.
        Sends a one-shot Telegram alert when a fresh cooldown activates.
        """
        loss_limit_pct = float(getattr(self.cfg, "whale_daily_loss_limit_pct", 0.0) or 0.0)
        consec_limit = int(getattr(self.cfg, "whale_consecutive_loss_limit", 0) or 0)
        if loss_limit_pct <= 0.0 and consec_limit <= 0:
            return True, "disabled"

        now_dt = now_utc or datetime.now(timezone.utc)
        now_epoch = now_dt.timestamp()
        cooldown_hours = max(0.0, float(getattr(self.cfg, "whale_cooldown_hours", 20.0) or 0.0))

        # 1. Existing active cooldown -> block without duplicate TG spam
        active_cd = await self.db.get_whale_cooldown(
            self.cfg.bot_id,
            wallet.address,
            now_epoch=now_epoch,
        )
        if active_cd is not None:
            return (
                False,
                f"whale_daily_stop_cooldown ({active_cd['remaining_hours']:.1f}h left; {active_cd['reason']})",
            )

        # 2. Avoid re-triggering on stale losses that occurred before a previously expired cooldown
        prev_rec = await self.db.get_whale_cooldown_record(self.cfg.bot_id, wallet.address)
        since_floor = (
            float(prev_rec["triggered_epoch"])
            if prev_rec is not None and float(prev_rec["paused_until_epoch"]) <= now_epoch
            else None
        )

        stats = await self.db.get_whale_rolling_24h_stats(
            self.cfg.bot_id,
            wallet.address,
            window_hours=24.0,
            since_epoch_floor=since_floor,
            now_utc=now_dt,
        )
        realized_24h = float(stats["realized_pnl_24h_usd"])
        consec_losses = int(stats["consecutive_losses_24h"])
        floating_usd = await self._compute_whale_open_floating_pnl(wallet.address)

        trigger_reason = ""
        if consec_limit > 0 and consec_losses >= consec_limit:
            trigger_reason = f"consecutive_losses_24h ({consec_losses} >= {consec_limit})"

        if not trigger_reason and loss_limit_pct > 0.0:
            eff_eq = await self._compute_effective_equity_usd()
            if eff_eq <= 0.0:
                st = await self.db.get_bot_state(self.cfg.bot_id)
                eff_eq = float(st.initial_balance_usd) if st is not None else 0.0
            total_24h_pnl = realized_24h + floating_usd
            loss_pct = (total_24h_pnl / eff_eq * 100.0) if eff_eq > 0.0 else 0.0
            if loss_pct <= -loss_limit_pct + 1e-9:
                trigger_reason = (
                    f"whale_24h_loss ({total_24h_pnl:+.2f}$ / eq=${eff_eq:.2f} = {loss_pct:+.2f}% "
                    f"<= -{loss_limit_pct:.1f}%; real={realized_24h:+.2f}$, mtm={floating_usd:+.2f}$)"
                )

        if not trigger_reason:
            return True, "ok"

        newly_activated, _until_epoch = await self.db.activate_whale_cooldown(
            self.cfg.bot_id,
            wallet.address,
            cooldown_hours=cooldown_hours,
            reason=trigger_reason,
            now_epoch=now_epoch,
        )
        if newly_activated:
            logger.warning(
                "WHALE_DAILY_STOP АКТИВИРОВАН [%s] на %.0fч: %s",
                wallet.label,
                cooldown_hours,
                trigger_reason,
            )
            try:
                await self.tg.notify_whale_daily_stop(
                    bot_id=self.cfg.bot_id,
                    wallet_label=wallet.label,
                    wallet_addr=wallet.address,
                    reason=trigger_reason,
                    cooldown_hours=cooldown_hours,
                    realized_24h_usd=realized_24h,
                    floating_usd=floating_usd,
                    consecutive_losses=consec_losses,
                )
            except Exception as tg_exc:
                logger.warning("Ошибка отправки Telegram notify_whale_daily_stop: %s", tg_exc)

        return (
            False,
            f"whale_daily_stop ({trigger_reason}; cooldown={cooldown_hours:g}h)",
        )

    async def _check_whale_event_cap(
        self,
        source_wallet: str,
        event_slug: str,
        neg_risk_market_id: str,
        *,
        include_in_flight: bool = True,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        """Enforce max positions per (single whale, canonical event_slug / negRiskMarketID).

        Blocks same-whale correlated re-entries while OPEN and, when `whale_event_cooldown_hours > 0`
        (Live: 24h), also for 24h after a previous entry into the same match even after closure.
        Preserves cross-whale `event_cap` (e.g. 7%) for distinct whales independently betting the match.
        """
        limit = int(getattr(self.cfg, "max_positions_per_whale_per_event", 0) or 0)
        if limit <= 0:
            return True, "disabled"
        keys = self._event_keys(event_slug, neg_risk_market_id)
        if not keys:
            return True, "no_event_key"

        wallet_norm = (source_wallet or "").strip().lower()
        cooldown_h = float(getattr(self.cfg, "whale_event_cooldown_hours", 0.0) or 0.0)
        db_cnt = await self.db.get_whale_event_open_count(
            self.cfg.bot_id,
            wallet_norm,
            event_slug=event_slug,
            neg_risk_market_id=neg_risk_market_id,
            cooldown_hours=cooldown_h,
            now_utc=now_utc,
        )
        pending_cnt = (
            max((self._in_flight_whale_event_counts.get((wallet_norm, k), 0) for k in keys), default=0)
            if include_in_flight
            else 0
        )
        total_cnt = db_cnt + pending_cnt
        if total_cnt >= limit:
            ev_label = (normalize_event_slug(event_slug) or neg_risk_market_id)[:48]
            win_txt = f"/{cooldown_h:g}h" if cooldown_h > 0.0 else ""
            return (
                False,
                f"whale_event_cap ({ev_label}: count{win_txt}={db_cnt}+in_flight={pending_cnt} >= {limit})",
            )
        return True, "ok"

    async def _check_event_cap(
        self,
        event_slug: str,
        neg_risk_market_id: str,
        order_usd: float,
        max_event_exposure_usd: float,
        *,
        include_in_flight: bool = True,
        allow_minor_trim: bool = False,
    ) -> tuple[bool, str, float]:
        """Enforce correlated event exposure cap across sub-markets sharing event_slug / negRiskMarketID.

        Returns `(allowed, reason, effective_order_usd)`. When `allow_minor_trim=True`, if an order
        exceeds the remaining event cap slightly due to MTM/fee/rounding drift on the first leg
        (remaining >= max(min_order_usd, 85% of order_usd)), trims `effective_order_usd` down to
        exact remaining room so total event exposure strictly stays `<= max_event_exposure_usd`.
        """
        cap = float(max_event_exposure_usd or 0.0)
        eff_order = round(float(order_usd), 2)
        if cap <= 0.0:
            return True, "disabled", eff_order
        keys = self._event_keys(event_slug, neg_risk_market_id)
        if not keys:
            return True, "no_event_key", eff_order

        db_cost = await self.db.get_event_open_cost(
            self.cfg.bot_id,
            event_slug=event_slug,
            neg_risk_market_id=neg_risk_market_id,
        )
        pending_usd = (
            max((self._in_flight_event_usd.get(k, 0.0) for k in keys), default=0.0)
            if include_in_flight
            else 0.0
        )
        total_cost = db_cost + pending_usd
        if total_cost + eff_order > cap + 1e-9:
            remaining = round(cap - total_cost, 2)
            min_trim_floor = max(float(self.cfg.min_order_usd or 0.0), eff_order * 0.85)
            if allow_minor_trim and remaining >= min_trim_floor - 1e-9 and remaining > 0.0:
                return True, "trimmed_to_event_cap", remaining
            ev_label = (event_slug or neg_risk_market_id)[:48]
            return (
                False,
                f"event_exposure_cap ({ev_label}: ${total_cost:.2f} + ${eff_order:.2f} > ${cap:.2f})",
                eff_order,
            )
        return True, "ok", eff_order

    async def _check_buy_filters(
        self,
        condition_id: str,
        wallet_price: float,
        whale_usdc: float,
        *,
        sizing: CopySizingPlan | None = None,
        source_wallet: str = "",
    ) -> tuple[bool, str]:
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None or not state.is_active:
            reason = state.pause_reason if state and state.pause_reason else "paused"
            return False, f"bot_inactive ({reason})"

        if whale_usdc < self.cfg.min_whale_trade_usd:
            return False, f"whale_size_low (${whale_usdc:.2f} < ${self.cfg.min_whale_trade_usd:.2f})"

        min_px, max_px = self._wallet_price_bounds(source_wallet)
        if wallet_price < min_px:
            return (
                False,
                f"price_out_of_range (SKIP_PRICE_LOW: ${wallet_price:.4f} < min ${min_px:.2f}, "
                f"range [${min_px:.2f}, ${max_px:.2f}])",
            )
        if wallet_price > max_px:
            return (
                False,
                f"price_out_of_range (SKIP_PRICE_HIGH: ${wallet_price:.4f} > max ${max_px:.2f}, "
                f"range [${min_px:.2f}, ${max_px:.2f}])",
            )

        plan = sizing
        if plan is None:
            eff_eq = await self._compute_effective_equity_usd()
            plan = compute_copy_sizing(eff_eq, self.cfg)
        if not plan.ok:
            return False, plan.reason

        total_open = await self.db.get_total_open_cost(self.cfg.bot_id)
        if total_open + plan.order_usd > plan.max_total_open_usd + 1e-9:
            return (
                False,
                f"max_open_limit (${total_open:.2f} + ${plan.order_usd:.2f} > "
                f"${plan.max_total_open_usd:.2f})",
            )

        live_usdc = await self._get_live_usdc_balance() if self._is_micro_live else None
        available_cash = float(live_usdc) if live_usdc is not None else float(state.cash_usd)
        if available_cash < plan.order_usd - 1e-9:
            return (
                False,
                f"insufficient_cash (cash=${available_cash:.2f} < order=${plan.order_usd:.2f})",
            )

        if available_cash - plan.order_usd < plan.min_cash_reserve_usd - 1e-9:
            return (
                False,
                f"cash_reserve_limit (cash=${available_cash:.2f} - ${plan.order_usd:.2f} < "
                f"${plan.min_cash_reserve_usd:.2f})",
            )

        return True, "ok"

    async def _check_market_horizon(
        self,
        condition_id: str,
        ev: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Verify market endDate resolves within max_days_to_resolution (via event metadata or cached Gamma API)."""
        raw_end: str | None = None
        if isinstance(ev, dict):
            val = ev.get("endDate") or ev.get("end_date") or ev.get("endDateIso") or ev.get("end_date_iso")
            if val:
                raw_end = str(val).strip()

        if not raw_end:
            try:
                raw_end = await self.api.get_market_end_date(condition_id)
                await self._record_api_success()
            except PolymarketAPIError as exc:
                logger.warning("Не удалось получить endDate для %s: %s", condition_id[:16], exc)
                await self._record_api_error(f"gamma_horizon:{condition_id[:12]}", exc)
                return False, f"horizon_lookup_failed ({str(exc)[:100]})"

        allowed, _days, reason = evaluate_market_horizon(
            raw_end,
            max_days=self.cfg.max_days_to_resolution,
        )
        return allowed, reason

    async def _handle_whale_buy(self, wallet: TrackedWallet, ev: dict[str, Any]) -> None:
        tx_hash = str(ev.get("transaction_hash") or "").strip()
        condition_id = str(ev.get("condition_id") or "").strip()
        token_id = str(ev.get("token_id") or "").strip()
        outcome = str(ev.get("outcome") or "").strip()
        question = str(ev.get("title") or ev.get("slug") or condition_id).strip()
        wallet_price = float(ev.get("price") or 0.0)
        whale_shares = float(ev.get("size") or 0.0)
        whale_usdc = float(ev.get("usdc_size") or 0.0)
        if whale_usdc <= 0.0 and whale_shares > 0.0 and wallet_price > 0.0:
            whale_usdc = whale_shares * wallet_price
        raw_ev_ts = ev.get("timestamp")
        try:
            ev_ts = float(raw_ev_ts) if raw_ev_ts is not None and float(raw_ev_ts) > 0 else time.time()
        except (TypeError, ValueError):
            ev_ts = time.time()

        if not token_id or not condition_id or wallet_price <= 0.0:
            await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_FILTER",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note="malformed_event_missing_fields",
            )
            return

        # P0-1: Bilateral market-maker guard (also records single BUY into rolling window)
        self._mm_detector.record_buy(wallet.address, condition_id, token_id, event_ts=ev_ts)
        mm_blocked, mm_reason = self._mm_detector.check(
            wallet.address, condition_id, now_ts=ev_ts
        )
        if mm_blocked:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_MARKET_MAKER",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=mm_reason,
            )
            if inserted:
                logger.warning(
                    "SKIP_MARKET_MAKER [%s] condition=%s %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    condition_id,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    mm_reason,
                )
            return

        wstop_ok, wstop_reason = await self._check_whale_daily_stop(wallet)
        if not wstop_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_WHALE_DAILY_STOP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=wstop_reason,
            )
            if inserted:
                logger.warning(
                    "SKIP_WHALE_DAILY_STOP [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    wstop_reason,
                )
            return

        opp = await self.db.get_opposite_open_position(self.cfg.bot_id, condition_id, token_id)
        if opp is not None:
            opp_note = (
                f"opposite_position_open (existing={opp.outcome}, incoming={outcome}, pos_id={opp.id})"
            )
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_OPPOSITE_SIDE",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=opp_note,
            )
            if inserted:
                logger.info(
                    "SKIP_OPPOSITE_SIDE [%s] %s (%s vs open %s) @ $%.4f ($%.0f)",
                    wallet.label,
                    question[:50],
                    outcome,
                    opp.outcome,
                    wallet_price,
                    whale_usdc,
                )
            return

        cross_opp = check_sibling_opposite_position(
            self.cfg.sibling_sport_db_path, "poly_sport", condition_id, token_id
        )
        if cross_opp.blocked:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_CROSS_BOT_OPPOSITE",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=cross_opp.note,
            )
            if inserted:
                logger.info(
                    "SKIP_CROSS_BOT_OPPOSITE [%s] %s (%s) — %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    cross_opp.note,
                )
            return

        cap_ok, cap_reason = await self._check_whale_open_cap(wallet.address, token_id)
        if not cap_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_WHALE_CAP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=cap_reason,
            )
            if inserted:
                should_log, suppressed = self._should_log_whale_cap(wallet.address, condition_id)
                if should_log:
                    sup_txt = f" (+{suppressed} suppressed)" if suppressed > 0 else ""
                    logger.info(
                        "SKIP_WHALE_CAP [%s] %s (%s) @ $%.4f ($%.0f): %s%s",
                        wallet.label,
                        question[:50],
                        outcome,
                        wallet_price,
                        whale_usdc,
                        cap_reason,
                        sup_txt,
                    )
            return

        # P1-6: Soft whale conviction scaling (clamp(whale_usd / median, 0.5, 1.0)) + dust skip
        conv_mult = 1.0
        conv_note = ""
        if self.cfg.enable_whale_conviction_sizing and whale_usdc >= self.cfg.min_whale_trade_usd:
            conv = self._conviction.evaluate(wallet.address, whale_usdc)
            if not conv.ok:
                inserted = await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_WHALE_CONVICTION",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=whale_usdc,
                    note=conv.reason,
                )
                if inserted:
                    logger.info(
                        "SKIP_WHALE_CONVICTION [%s] %s (%s) @ $%.4f ($%.0f): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        wallet_price,
                        whale_usdc,
                        conv.reason,
                    )
                return
            conv_mult = conv.multiplier
            conv_note = conv.reason
            self._conviction.record_fill(wallet.address, whale_usdc, tx_hash)

        eff_eq = await self._compute_effective_equity_usd()
        sizing = compute_copy_sizing(eff_eq, self.cfg, conviction_mult=conv_mult)

        passed, reason = await self._check_buy_filters(
            condition_id,
            wallet_price,
            whale_usdc,
            sizing=sizing,
            source_wallet=wallet.address,
        )
        if not passed:
            filter_action = "SKIP_FILTER"
            if "SKIP_PRICE_LOW" in reason:
                filter_action = "SKIP_PRICE_LOW"
            elif "SKIP_PRICE_HIGH" in reason:
                filter_action = "SKIP_PRICE_HIGH"
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action=filter_action,
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=reason,
            )
            if inserted:
                logger.info(
                    "%s [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    filter_action,
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    reason,
                )
            return

        dedup_ok, dedup_reason = await self._check_dedup_cooldown(
            wallet.address, token_id, include_in_flight=True
        )
        if not dedup_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_DEDUP_COOLDOWN",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=dedup_reason,
            )
            if inserted:
                logger.info(
                    "SKIP_DEDUP_COOLDOWN [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    dedup_reason,
                )
            return

        mkt_ok, mkt_reason = await self._check_market_cap(
            condition_id,
            sizing.order_usd,
            include_in_flight=True,
            max_usd_override=sizing.max_usd_per_market,
        )
        if not mkt_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_MARKET_CAP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=mkt_reason,
            )
            if inserted:
                logger.info(
                    "SKIP_MARKET_CAP [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    mkt_reason,
                )
            return

        horizon_ok, horizon_reason = await self._check_market_horizon(condition_id, ev)
        if not horizon_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_HORIZON",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=horizon_reason,
            )
            if inserted:
                logger.info(
                    "SKIP_HORIZON [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    horizon_reason,
                )
            return

        # P1-6: Resolve correlated event metadata (from Data API event or cached Gamma payload)
        event_slug, neg_risk_market_id = await self._resolve_event_meta(condition_id, ev)

        # Re-check in-flight dedup/market/event caps synchronously after async awaits before reserving
        dedup_ok2, dedup_reason2 = await self._check_dedup_cooldown(
            wallet.address, token_id, include_in_flight=True
        )
        if not dedup_ok2:
            await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_DEDUP_COOLDOWN",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=dedup_reason2,
            )
            return

        mkt_ok2, mkt_reason2 = await self._check_market_cap(
            condition_id,
            sizing.order_usd,
            include_in_flight=True,
            max_usd_override=sizing.max_usd_per_market,
        )
        if not mkt_ok2:
            await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_MARKET_CAP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=mkt_reason2,
            )
            return

        wev_ok, wev_reason = await self._check_whale_event_cap(
            wallet.address,
            event_slug,
            neg_risk_market_id,
            include_in_flight=True,
        )
        if not wev_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_WHALE_EVENT_CAP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=wev_reason,
            )
            if inserted:
                logger.info(
                    "SKIP_WHALE_EVENT_CAP [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    wev_reason,
                )
            return

        ev_ok, ev_reason, capped_order_usd = await self._check_event_cap(
            event_slug,
            neg_risk_market_id,
            sizing.order_usd,
            sizing.max_event_exposure_usd,
            include_in_flight=True,
            allow_minor_trim=True,
        )
        if not ev_ok:
            inserted = await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_EVENT_CAP",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=question,
                token_id=token_id,
                outcome=outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=whale_usdc,
                note=ev_reason,
            )
            if inserted:
                logger.info(
                    "SKIP_EVENT_CAP [%s] %s (%s) @ $%.4f ($%.0f): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    whale_usdc,
                    ev_reason,
                )
            return

        reserved_usd = capped_order_usd
        wt_key = (wallet.address.lower(), str(token_id))
        ev_keys = self._event_keys(event_slug, neg_risk_market_id)
        self._in_flight_txs.add(tx_hash)
        self._in_flight_wallet_tokens[wt_key] = time.monotonic()
        self._in_flight_market_buys[condition_id] = self._in_flight_market_buys.get(condition_id, 0) + 1
        self._in_flight_market_usd[condition_id] = (
            self._in_flight_market_usd.get(condition_id, 0.0) + reserved_usd
        )
        for ek in ev_keys:
            self._in_flight_event_usd[ek] = self._in_flight_event_usd.get(ek, 0.0) + reserved_usd
            wek = (wallet.address.lower(), ek)
            self._in_flight_whale_event_counts[wek] = self._in_flight_whale_event_counts.get(wek, 0) + 1
        delay_txt = (
            f"ждём {self.cfg.reaction_delay_sec:.1f} сек..."
            if self.cfg.reaction_delay_sec > 0.0
            else "исполняем сразу (delay=0.0s)"
        )
        conv_tag = f" conv={sizing.conviction_mult:.2f}x" if sizing.conviction_mult < 0.999 else ""
        logger.info(
            "Сигнал BUY от %s: %s [%s] whale=$%.0f @ $%.4f | eq=$%.2f stake=$%.2f (%.2f%%%s) — %s",
            wallet.label,
            question[:55],
            outcome,
            whale_usdc,
            wallet_price,
            sizing.effective_equity_usd,
            sizing.order_usd,
            sizing.stake_pct * 100.0,
            conv_tag,
            delay_txt,
        )
        self._spawn_bg_task(
            self._execute_delayed_buy(
                wallet=wallet,
                tx_hash=tx_hash,
                condition_id=condition_id,
                token_id=token_id,
                outcome=outcome,
                question=question,
                wallet_price=wallet_price,
                whale_usdc=whale_usdc,
                reserved_in_flight=True,
                reserved_order_usd=reserved_usd,
                event_slug=event_slug,
                neg_risk_market_id=neg_risk_market_id,
                conviction_mult=conv_mult,
                conviction_note=conv_note,
            )
        )

    async def _execute_delayed_buy(
        self,
        wallet: TrackedWallet,
        tx_hash: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        question: str,
        wallet_price: float,
        whale_usdc: float,
        reserved_in_flight: bool = False,
        reserved_order_usd: float | None = None,
        event_slug: str = "",
        neg_risk_market_id: str = "",
        conviction_mult: float = 1.0,
        conviction_note: str = "",
    ) -> None:
        wt_key = (wallet.address.lower(), str(token_id))
        ev_keys = self._event_keys(event_slug, neg_risk_market_id)
        release_usd = float(reserved_order_usd) if reserved_order_usd is not None else float(self.cfg.trade_size_usd)
        try:
            if self.cfg.reaction_delay_sec > 0.0:
                await self._sleep_cancelable(self.cfg.reaction_delay_sec)
            if self.stop_event.is_set():
                return

            mm_blocked, mm_reason = self._mm_detector.check(wallet.address, condition_id)
            if mm_blocked:
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_MARKET_MAKER",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=whale_usdc,
                    note=f"post_delay_{mm_reason}",
                )
                logger.warning(
                    "SKIP_MARKET_MAKER (после задержки) [%s] condition=%s %s (%s): %s",
                    wallet.label,
                    condition_id,
                    question[:50],
                    outcome,
                    mm_reason,
                )
                return

            eff_eq = await self._compute_effective_equity_usd()
            sizing = compute_copy_sizing(eff_eq, self.cfg, conviction_mult=conviction_mult)
            if not sizing.ok:
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_FILTER",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=0.0,
                    note=f"post_delay_{sizing.reason}",
                )
                logger.info("SKIP_FILTER (после задержки) %s: %s", question[:50], sizing.reason)
                return

            order_usd = sizing.order_usd
            wev_ok_pre, wev_reason_pre = await self._check_whale_event_cap(
                wallet.address,
                event_slug,
                neg_risk_market_id,
                include_in_flight=False,
            )
            if not wev_ok_pre:
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_WHALE_EVENT_CAP",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=order_usd,
                    note=f"post_delay_{wev_reason_pre}",
                )
                logger.info(
                    "SKIP_WHALE_EVENT_CAP (после задержки) [%s] %s (%s): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    wev_reason_pre,
                )
                return

            ev_ok_pre, ev_reason_pre, trimmed_order_usd = await self._check_event_cap(
                event_slug,
                neg_risk_market_id,
                order_usd,
                sizing.max_event_exposure_usd,
                include_in_flight=False,
                allow_minor_trim=True,
            )
            if not ev_ok_pre:
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_EVENT_CAP",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=order_usd,
                    note=f"post_delay_{ev_reason_pre}",
                )
                logger.info(
                    "SKIP_EVENT_CAP (после задержки) [%s] %s (%s): %s",
                    wallet.label,
                    question[:50],
                    outcome,
                    ev_reason_pre,
                )
                return
            order_usd = trimmed_order_usd

            try:
                book = await self.api.get_orderbook(token_id)
                await self._record_api_success()
            except PolymarketAPIError as exc:
                await self._record_api_error(f"clob_buy:{token_id[:12]}", exc)
                return

            if book is None:
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_SLIPPAGE",
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=None,
                    slippage_pct=None,
                    size_usd=order_usd,
                    note="orderbook_404_unavailable",
                )
                logger.info("SKIP_SLIPPAGE (404 стакан): %s [%s]", question[:50], outcome)
                return

            paper_fee_rate, paper_fee_exp = await self._paper_fee_schedule(condition_id)
            w_min_px, w_max_px = self._wallet_price_bounds(wallet.address)
            sim = simulate_buy_from_book(
                book=book,
                order_usd=order_usd,
                wallet_price=wallet_price,
                fee_rate=self.cfg.fee_rate,
                max_slippage_pct=self.cfg.max_slippage_pct,
                max_slippage_abs=self.cfg.max_slippage_abs,
                min_exec_price=w_min_px,
                max_exec_price=w_max_px,
                max_negative_slippage_pct=self.cfg.max_negative_slippage_pct,
                max_relative_spread_pct=self.cfg.max_relative_spread_pct,
                fee_schedule_rate=paper_fee_rate,
                fee_schedule_exponent=paper_fee_exp,
            )

            if not sim.ok or sim.vwap_price is None or sim.slippage_pct is None:
                skip_action = sim.skip_action or "SKIP_SLIPPAGE"
                await self.db.record_skip(
                    bot_id=self.cfg.bot_id,
                    action=skip_action,
                    source_wallet=wallet.address,
                    tx_hash=tx_hash,
                    market_question=question,
                    token_id=token_id,
                    outcome=outcome,
                    wallet_price=wallet_price,
                    sim_price=sim.vwap_price,
                    slippage_pct=sim.slippage_pct,
                    size_usd=order_usd,
                    note=sim.reason,
                )
                log_fn = (
                    logger.warning
                    if skip_action
                    in ("SKIP_PRICE_MISMATCH", "SKIP_PRICE_LOW", "SKIP_PRICE_HIGH", "SKIP_WIDE_SPREAD")
                    else logger.info
                )
                vwap_txt = f"${sim.vwap_price:.4f}" if sim.vwap_price is not None else "n/a"
                slip_txt = f"{sim.slippage_pct:+.2f}%" if sim.slippage_pct is not None else "n/a"
                log_fn(
                    "%s [%s] %s [%s]: whale=$%.4f, vwap=%s (%s), %s",
                    skip_action,
                    wallet.label,
                    question[:50],
                    outcome,
                    wallet_price,
                    vwap_txt,
                    slip_txt,
                    sim.reason,
                )
                return

            # Re-verify MM, opposite-side & limits atomically under lock right before committing
            async with self._trade_lock:
                mm_blocked2, mm_reason2 = self._mm_detector.check(wallet.address, condition_id)
                if mm_blocked2:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_MARKET_MAKER",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"pre_commit_{mm_reason2}",
                    )
                    logger.warning(
                        "SKIP_MARKET_MAKER (перед исполнением) [%s] condition=%s %s (%s): %s",
                        wallet.label,
                        condition_id,
                        question[:50],
                        outcome,
                        mm_reason2,
                    )
                    return

                opp = await self.db.get_opposite_open_position(
                    self.cfg.bot_id, condition_id, token_id
                )
                if opp is not None:
                    opp_note = (
                        f"post_delay_opposite_position_open "
                        f"(existing={opp.outcome}, incoming={outcome}, pos_id={opp.id})"
                    )
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_OPPOSITE_SIDE",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=opp_note,
                    )
                    logger.info(
                        "SKIP_OPPOSITE_SIDE (после задержки) [%s] %s (%s vs open %s)",
                        wallet.label,
                        question[:50],
                        outcome,
                        opp.outcome,
                    )
                    return

                cross_opp = check_sibling_opposite_position(
                    self.cfg.sibling_sport_db_path, "poly_sport", condition_id, token_id
                )
                if cross_opp.blocked:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_CROSS_BOT_OPPOSITE",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{cross_opp.note}",
                    )
                    logger.info(
                        "SKIP_CROSS_BOT_OPPOSITE (после задержки) [%s] %s (%s) — %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        cross_opp.note,
                    )
                    return

                cap_ok, cap_reason = await self._check_whale_open_cap(wallet.address, token_id)
                if not cap_ok:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_WHALE_CAP",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{cap_reason}",
                    )
                    should_log, suppressed = self._should_log_whale_cap(wallet.address, condition_id)
                    if should_log:
                        sup_txt = f" (+{suppressed} suppressed)" if suppressed > 0 else ""
                        logger.info(
                            "SKIP_WHALE_CAP (после задержки) [%s] %s (%s): %s%s",
                            wallet.label,
                            question[:50],
                            outcome,
                            cap_reason,
                            sup_txt,
                        )
                    return

                wstop_ok2, wstop_reason2 = await self._check_whale_daily_stop(wallet)
                if not wstop_ok2:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_WHALE_DAILY_STOP",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{wstop_reason2}",
                    )
                    logger.warning(
                        "SKIP_WHALE_DAILY_STOP (после задержки) [%s] %s (%s): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        wstop_reason2,
                    )
                    return

                passed, reason = await self._check_buy_filters(
                    condition_id,
                    wallet_price,
                    whale_usdc,
                    sizing=sizing,
                    source_wallet=wallet.address,
                )
                if not passed:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_FILTER",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{reason}",
                    )
                    logger.info("SKIP_FILTER (после задержки) %s: %s", question[:50], reason)
                    return

                dedup_ok, dedup_reason = await self._check_dedup_cooldown(
                    wallet.address, token_id, include_in_flight=False
                )
                if not dedup_ok:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_DEDUP_COOLDOWN",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{dedup_reason}",
                    )
                    logger.info(
                        "SKIP_DEDUP_COOLDOWN (после задержки) [%s] %s (%s): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        dedup_reason,
                    )
                    return

                mkt_ok, mkt_reason = await self._check_market_cap(
                    condition_id,
                    sim.gross_usd,
                    include_in_flight=False,
                    max_usd_override=sizing.max_usd_per_market,
                )
                if not mkt_ok:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_MARKET_CAP",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{mkt_reason}",
                    )
                    logger.info(
                        "SKIP_MARKET_CAP (после задержки) [%s] %s (%s): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        mkt_reason,
                    )
                    return

                wev_ok2, wev_reason2 = await self._check_whale_event_cap(
                    wallet.address,
                    event_slug,
                    neg_risk_market_id,
                    include_in_flight=False,
                )
                if not wev_ok2:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_WHALE_EVENT_CAP",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{wev_reason2}",
                    )
                    logger.info(
                        "SKIP_WHALE_EVENT_CAP (после задержки) [%s] %s (%s): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        wev_reason2,
                    )
                    return

                ev_ok, ev_reason, _ = await self._check_event_cap(
                    event_slug,
                    neg_risk_market_id,
                    sim.gross_usd,
                    sizing.max_event_exposure_usd,
                    include_in_flight=False,
                    allow_minor_trim=False,
                )
                if not ev_ok:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_EVENT_CAP",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"post_delay_{ev_reason}",
                    )
                    logger.info(
                        "SKIP_EVENT_CAP (после задержки) [%s] %s (%s): %s",
                        wallet.label,
                        question[:50],
                        outcome,
                        ev_reason,
                    )
                    return

                exec_price = sim.vwap_price
                exec_gross_usd = sim.gross_usd
                exec_shares = sim.shares
                exec_fee_usd = sim.fee_usd
                stake_pct_actual = (
                    (exec_gross_usd / sizing.effective_equity_usd * 100.0)
                    if sizing.effective_equity_usd > 0
                    else 0.0
                )
                conv_meta = f";conv={sizing.conviction_mult:.2f}x" if sizing.conviction_mult < 0.999 else ""
                ev_meta = f";event={event_slug[:40]}" if event_slug else ""
                fee_meta = (
                    f";fee_src=gamma_v2v3(rate={paper_fee_rate:g})" if paper_fee_rate is not None else ""
                )
                exec_note = (
                    f"eq=${sizing.effective_equity_usd:.2f};pct={stake_pct_actual:.2f}%;"
                    f"levels={sim.levels_used}, whale_usd={whale_usdc:.2f}{conv_meta}{ev_meta}{fee_meta}"
                )

                executed_live_fill = False
                committed = False
                new_cash = 0.0
                reject_action: str | None = None
                reject_reason = "ok"

                async def _execute_and_commit_buy() -> tuple[bool, bool, float, str | None, str]:
                    nonlocal exec_price, exec_gross_usd, exec_shares, exec_fee_usd, exec_note, executed_live_fill
                    pending_id: int | None = None
                    if self.executor is not None:
                        buy_limit_price = (
                            min(sim.max_allowed_price, sim.worst_ask)
                            if sim.worst_ask is not None
                            else sim.vwap_price
                        )
                        buy_limit_price = max(0.01, min(0.99, buy_limit_price))
                        buy_tick = None
                        try:
                            if book.get("tick_size") is not None:
                                buy_tick = float(book["tick_size"])
                        except (TypeError, ValueError):
                            buy_tick = None
                        fee_sched_rate, fee_sched_exp = await self._resolve_fee_schedule(condition_id)
                        if self._is_micro_live:
                            pending_id = await self.db.create_pending_order(
                                bot_id=self.cfg.bot_id,
                                tx_hash=tx_hash,
                                source_wallet=wallet.address,
                                condition_id=condition_id,
                                token_id=token_id,
                                outcome=outcome,
                                market_question=question,
                                side="BUY",
                                requested_usd=sim.gross_usd,
                                requested_shares=sim.shares,
                                limit_price=buy_limit_price,
                                order_type=self.cfg.live_order_type,
                                note=f"pre_submit_whale={wallet.label}",
                            )
                        try:
                            order_res = await self.executor.place_order(
                                token_id=token_id,
                                side="BUY",
                                price=buy_limit_price,
                                size_usd=sim.gross_usd,
                                order_type=self.cfg.live_order_type,
                                tick_size=buy_tick,
                                neg_risk=bool(book.get("neg_risk", False)),
                                book_version=book.get("version"),
                                market_label=question,
                                effective_equity_usd=sizing.effective_equity_usd,
                                fee_schedule_rate=fee_sched_rate,
                                fee_schedule_exponent=fee_sched_exp,
                            )
                        except TypeError:
                            # Backwards compatibility with duck-typed test executors without fee_schedule kwargs
                            order_res = await self.executor.place_order(
                                token_id=token_id,
                                side="BUY",
                                price=buy_limit_price,
                                size_usd=sim.gross_usd,
                                order_type=self.cfg.live_order_type,
                                tick_size=buy_tick,
                                neg_risk=bool(book.get("neg_risk", False)),
                                book_version=book.get("version"),
                                market_label=question,
                                effective_equity_usd=sizing.effective_equity_usd,
                            )
                        if order_res.kill_switch_triggered:
                            await self._trigger_kill_switch(
                                f"kill_switch: {order_res.kill_switch_reason}"
                            )
                            logger.error("KILL-SWITCH triggered by CLOB executor: %s", order_res.kill_switch_reason)
                        if not order_res.ok:
                            if pending_id is not None:
                                keep_pending = bool(getattr(order_res, "needs_reconcile", False)) or (
                                    order_res.reason in ("CLOB_ORDER_ERROR", "CLOB_ORDER_PENDING_RECONCILE")
                                )
                                await self.db.update_pending_order(
                                    pending_id,
                                    status="PENDING_RECONCILE" if keep_pending else "CLOSED_UNFILLED",
                                    order_id=order_res.order_id,
                                    note=f"{order_res.reason}: {order_res.error}",
                                )
                            await self.db.record_skip(
                                bot_id=self.cfg.bot_id,
                                action=order_res.reason or "SKIP_LIVE_REJECTED",
                                source_wallet=wallet.address,
                                tx_hash=tx_hash,
                                market_question=question,
                                token_id=token_id,
                                outcome=outcome,
                                wallet_price=wallet_price,
                                sim_price=sim.vwap_price,
                                slippage_pct=sim.slippage_pct,
                                size_usd=order_usd,
                                note=f"clob_{order_res.reason}: {order_res.error}",
                            )
                            log_fn = (
                                logger.error
                                if order_res.reason in ("CLOB_INSUFFICIENT_BALANCE", "CLOB_ORDER_ERROR", "CLOB_ORDER_PENDING_RECONCILE")
                                else logger.warning
                            )
                            log_fn(
                                "%s [%s] %s (%s): %s",
                                order_res.reason or "SKIP_LIVE_REJECTED",
                                wallet.label,
                                question[:50],
                                outcome,
                                order_res.error,
                            )
                            return False, False, 0.0, None, "order_not_ok"
                        if not order_res.dry_run and order_res.shares > 0:
                            executed_live_fill = True
                            self._invalidate_live_usdc_cache()
                            exec_price = order_res.fill_price
                            exec_gross_usd = order_res.filled_usd
                            exec_shares = order_res.shares
                            exec_fee_usd = order_res.fee_usd
                        fee_src_tag = f";fee_src={order_res.fee_source}" if getattr(order_res, "fee_source", "") else ""
                        exec_note = (
                            f"exec={self._execution_status_label};oid={order_res.order_id};"
                            f"signed={int(order_res.signed)}{fee_src_tag};{exec_note}"
                        )

                    if executed_live_fill:
                        # Live CLOB order is already filled on-chain: MUST persist in DB and deduct real CLOB fee from cash!
                        commit_err = ""
                        try:
                            c_ok, c_cash = await self.db.commit_buy(
                                bot_id=self.cfg.bot_id,
                                source_wallet=wallet.address,
                                tx_hash=tx_hash,
                                condition_id=condition_id,
                                market_question=question,
                                token_id=token_id,
                                outcome=outcome,
                                wallet_price=wallet_price,
                                sim_price=exec_price,
                                slippage_pct=sim.slippage_pct,
                                gross_usd=exec_gross_usd,
                                shares=exec_shares,
                                fee_usd=exec_fee_usd,
                                note=exec_note,
                                execution_status=self._execution_status_label,
                                event_slug=event_slug,
                                neg_risk_market_id=neg_risk_market_id,
                                deduct_fee_from_cash=True,
                            )
                        except Exception as db_exc:
                            c_ok, c_cash = False, 0.0
                            commit_err = str(db_exc)

                        if not c_ok:
                            oid_str = order_res.order_id if self.executor is not None else ""
                            crit_msg = (
                                f"CRITICAL: Live on-chain BUY FILLED (oid={oid_str[:18]}, token={token_id[:14]}, "
                                f"shares={exec_shares:.4f}, usd=${exec_gross_usd:.2f}, fee=${exec_fee_usd:.4f}) "
                                f"FAILED TO COMMIT TO DB (tx={tx_hash[:18]}, err={commit_err or 'commit_returned_false'})!"
                            )
                            logger.critical(crit_msg)
                            if pending_id is not None:
                                await self.db.update_pending_order(
                                    pending_id,
                                    status="COMMIT_FAILED",
                                    order_id=oid_str,
                                    filled_shares=exec_shares,
                                    filled_usd=exec_gross_usd,
                                    fee_usd=exec_fee_usd,
                                    note=crit_msg[:280],
                                )
                            await self._trigger_kill_switch(
                                f"kill_switch: live_buy_db_commit_failed (oid={oid_str[:16]}, token={token_id[:12]})"
                            )
                            return True, False, c_cash, None, "commit_failed"

                        if pending_id is not None:
                            await self.db.update_pending_order(
                                pending_id,
                                status="COMMITTED",
                                order_id=order_res.order_id if self.executor is not None else "",
                                filled_shares=exec_shares,
                                filled_usd=exec_gross_usd,
                                fee_usd=exec_fee_usd,
                                note="committed",
                            )
                        return True, True, c_cash, None, "ok"

                    c_ok, c_cash, r_act, r_rsn = await self.db.commit_buy_atomic(
                        bot_id=self.cfg.bot_id,
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        condition_id=condition_id,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=exec_price,
                        slippage_pct=sim.slippage_pct,
                        gross_usd=exec_gross_usd,
                        shares=exec_shares,
                        fee_usd=exec_fee_usd,
                        max_buys_per_market=self.cfg.max_buys_per_market,
                        max_usd_per_market=sizing.max_usd_per_market,
                        max_total_open_usd=sizing.max_total_open_usd,
                        min_cash_reserve_usd=sizing.min_cash_reserve_usd,
                        dedup_cooldown_sec=self.cfg.market_dedup_cooldown_sec,
                        note=exec_note,
                        execution_status=self._execution_status_label,
                        event_slug=event_slug,
                        neg_risk_market_id=neg_risk_market_id,
                        max_event_exposure_usd=sizing.max_event_exposure_usd,
                        max_positions_per_whale_per_event=self.cfg.max_positions_per_whale_per_event,
                        whale_event_cooldown_hours=self.cfg.whale_event_cooldown_hours,
                        deduct_fee_from_cash=False,
                    )
                    return True, c_ok, c_cash, r_act, r_rsn

                proceeded, committed, new_cash, reject_action, reject_reason = await self._run_shielded_order(
                    _execute_and_commit_buy()
                )
                if not proceeded:
                    return

                if not committed and reject_action:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action=reject_action,
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=question,
                        token_id=token_id,
                        outcome=outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=order_usd,
                        note=f"atomic_{reject_reason}",
                    )
                    logger.info(
                        "%s (атомарный отказ) [%s] %s (%s): %s",
                        reject_action,
                        wallet.label,
                        question[:50],
                        outcome,
                        reject_reason,
                    )
                    return

                if committed:
                    self._last_buy_monotonic[wt_key] = time.monotonic()
                    logger.info(
                        "EXECUTED BUY [%s] %s [%s]: whale=$%.4f -> vwap=$%.4f (%+.2f%%) "
                        "eq=$%.2f stake=$%.2f (%.2f%%) shares=%.2f fee=$%.2f cash=$%.2f",
                        wallet.label,
                        question[:50],
                        outcome,
                        wallet_price,
                        exec_price,
                        sim.slippage_pct,
                        sizing.effective_equity_usd,
                        exec_gross_usd,
                        stake_pct_actual,
                        exec_shares,
                        exec_fee_usd,
                        new_cash,
                    )
                    await self.tg.notify_buy(
                        market_question=question,
                        outcome=outcome,
                        wallet_label=wallet.label,
                        wallet_addr=wallet.address,
                        wallet_price=wallet_price,
                        sim_price=exec_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=exec_gross_usd,
                        shares=exec_shares,
                        fee_usd=exec_fee_usd,
                        cash_after=new_cash,
                    )
        finally:
            self._in_flight_txs.discard(tx_hash)
            if reserved_in_flight:
                self._in_flight_wallet_tokens.pop(wt_key, None)
                rem_buys = self._in_flight_market_buys.get(condition_id, 0) - 1
                if rem_buys <= 0:
                    self._in_flight_market_buys.pop(condition_id, None)
                else:
                    self._in_flight_market_buys[condition_id] = rem_buys
                rem_usd = self._in_flight_market_usd.get(condition_id, 0.0) - release_usd
                if rem_usd <= 1e-6:
                    self._in_flight_market_usd.pop(condition_id, None)
                else:
                    self._in_flight_market_usd[condition_id] = rem_usd
                for ek in ev_keys:
                    rem_ev = self._in_flight_event_usd.get(ek, 0.0) - release_usd
                    if rem_ev <= 1e-6:
                        self._in_flight_event_usd.pop(ek, None)
                    else:
                        self._in_flight_event_usd[ek] = rem_ev
                    wek = (wallet.address.lower(), ek)
                    rem_wev = self._in_flight_whale_event_counts.get(wek, 0) - 1
                    if rem_wev <= 0:
                        self._in_flight_whale_event_counts.pop(wek, None)
                    else:
                        self._in_flight_whale_event_counts[wek] = rem_wev

    # ------------------------------------------------------------------
    # SELL Signal Handling
    # ------------------------------------------------------------------
    async def _handle_whale_sell(self, wallet: TrackedWallet, ev: dict[str, Any]) -> None:
        tx_hash = str(ev.get("transaction_hash") or "").strip()
        condition_id = str(ev.get("condition_id") or "").strip()
        token_id = str(ev.get("token_id") or "").strip()
        outcome = str(ev.get("outcome") or "").strip()
        question = str(ev.get("title") or ev.get("slug") or condition_id).strip()
        wallet_price = float(ev.get("price") or 0.0)
        whale_sold_shares = float(ev.get("size") or 0.0)

        if not token_id:
            return

        pos = await self.db.get_open_position_for_wallet_token(
            bot_id=self.cfg.bot_id,
            source_wallet=wallet.address,
            token_id=token_id,
        )
        if pos is None:
            return

        if self._wallet_ignores_sells(wallet.address):
            # Hold-to-resolve (quant audit #3): whale exits are NOT copied; RESOLVE / manual /
            # emergency closes keep working through their own paths.
            await self.db.record_skip(
                bot_id=self.cfg.bot_id,
                action="SKIP_HOLD_TO_RESOLVE",
                source_wallet=wallet.address,
                tx_hash=tx_hash,
                market_question=pos.market_question,
                token_id=token_id,
                outcome=pos.outcome,
                wallet_price=wallet_price,
                sim_price=None,
                slippage_pct=None,
                size_usd=round(whale_sold_shares * wallet_price, 6),
                note=(
                    f"ignore_whale_sells ({wallet.label}): whale sold {whale_sold_shares:.2f} sh "
                    f"@ ${wallet_price:.4f}; holding {pos.shares:.4f} sh to resolution"
                ),
            )
            logger.info(
                "SKIP_HOLD_TO_RESOLVE [%s] %s [%s]: кит продал %.2f @ $%.4f — держим %.4f акций до резолва",
                wallet.label,
                pos.market_question[:55],
                pos.outcome,
                whale_sold_shares,
                wallet_price,
                pos.shares,
            )
            return

        self._in_flight_txs.add(tx_hash)
        sell_delay_txt = (
            f"ждём {self.cfg.reaction_delay_sec:.1f} сек..."
            if self.cfg.reaction_delay_sec > 0.0
            else "исполняем сразу (delay=0.0s)"
        )
        logger.info(
            "Сигнал SELL от %s по открытой позиции %s [%s] @ $%.4f — %s",
            wallet.label,
            question[:55],
            outcome,
            wallet_price,
            sell_delay_txt,
        )
        self._spawn_bg_task(
            self._execute_delayed_sell(
                wallet=wallet,
                tx_hash=tx_hash,
                condition_id=condition_id or pos.condition_id,
                token_id=token_id,
                outcome=outcome or pos.outcome,
                question=question or pos.market_question,
                wallet_price=wallet_price,
                whale_sold_shares=whale_sold_shares,
            )
        )

    async def _estimate_whale_sell_ratio(
        self,
        wallet_address: str,
        condition_id: str,
        token_id: str,
        whale_sold_shares: float,
    ) -> float:
        """Compute proportional fraction sold by whale; returns 1.0 if whale closed position."""
        if whale_sold_shares <= 0.0:
            return 1.0
        try:
            positions, _ = await self.api.get_user_positions(
                user=wallet_address,
                status="OPEN",
                condition_id=condition_id,
                limit=20,
            )
        except PolymarketAPIError as exc:
            logger.warning("Не удалось получить остаток позиции кита (%s), закрываем 100%%", exc)
            return 1.0

        remaining_shares = 0.0
        for p in positions:
            if str(p.get("token_id") or "") == token_id:
                remaining_shares = float(p.get("current_size") or 0.0)
                break

        if remaining_shares <= 1e-6:
            return 1.0
        pre_sale = remaining_shares + whale_sold_shares
        ratio = min(1.0, whale_sold_shares / pre_sale) if pre_sale > 0 else 1.0
        # Close completely if whale exited >= 92% (avoid dust)
        return 1.0 if ratio >= 0.92 else max(0.05, ratio)

    def _schedule_sell_retry(
        self,
        *,
        wallet: TrackedWallet,
        base_tx_hash: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        question: str,
        wallet_price: float,
        whale_sold_shares: float,
        attempt: int,
        reason: str,
    ) -> bool:
        """Queue a bounded SELL retry with exponential backoff (10s -> 30s -> 60s) on retryable failures."""
        max_attempts = max(1, int(getattr(self.cfg, "sell_retry_max_attempts", 4) or 1))
        if self.executor is None or attempt >= max_attempts or self.stop_event.is_set():
            if self.executor is not None and attempt >= max_attempts:
                logger.error(
                    "SELL retry исчерпан (%d/%d) [%s] %s [%s]: %s",
                    attempt,
                    max_attempts,
                    wallet.label,
                    question[:50],
                    outcome,
                    reason,
                )
            return False

        key = (wallet.address.lower(), str(token_id))
        existing = self._sell_retry_tasks.get(key)
        if existing is not None and not existing.done():
            return False

        backoffs = tuple(getattr(self.cfg, "sell_retry_backoffs_sec", (10.0, 30.0, 60.0)) or (10.0, 30.0, 60.0))
        delay_sec = float(backoffs[min(max(0, attempt - 1), len(backoffs) - 1)])
        next_attempt = attempt + 1
        logger.warning(
            "SELL retry %d/%d запланирован через %.1fs [%s] %s [%s]: %s",
            next_attempt,
            max_attempts,
            delay_sec,
            wallet.label,
            question[:50],
            outcome,
            reason,
        )

        async def _delayed_retry_runner() -> None:
            try:
                await self._sleep_cancelable(delay_sec)
                if self.stop_event.is_set():
                    return
                await self._execute_delayed_sell(
                    wallet=wallet,
                    tx_hash=f"{base_tx_hash}:retry{next_attempt}",
                    condition_id=condition_id,
                    token_id=token_id,
                    outcome=outcome,
                    question=question,
                    wallet_price=wallet_price,
                    whale_sold_shares=whale_sold_shares,
                    attempt=next_attempt,
                    base_tx_hash=base_tx_hash,
                )
            finally:
                cur = self._sell_retry_tasks.get(key)
                if cur is asyncio.current_task():
                    self._sell_retry_tasks.pop(key, None)

        task = asyncio.create_task(_delayed_retry_runner())
        self._sell_retry_tasks[key] = task
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return True

    async def _execute_delayed_sell(
        self,
        wallet: TrackedWallet,
        tx_hash: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        question: str,
        wallet_price: float,
        whale_sold_shares: float,
        *,
        attempt: int = 1,
        base_tx_hash: str | None = None,
    ) -> None:
        root_tx = base_tx_hash or tx_hash
        self._in_flight_txs.add(tx_hash)
        try:
            if attempt <= 1 and self.cfg.reaction_delay_sec > 0.0:
                await self._sleep_cancelable(self.cfg.reaction_delay_sec)
            if self.stop_event.is_set():
                return
            if self._wallet_ignores_sells(wallet.address):
                logger.info(
                    "SELL отменён (ignore_whale_sells включён после постановки) [%s] %s [%s]",
                    wallet.label,
                    question[:50],
                    outcome,
                )
                return

            sell_ratio = await self._estimate_whale_sell_ratio(
                wallet_address=wallet.address,
                condition_id=condition_id,
                token_id=token_id,
                whale_sold_shares=whale_sold_shares,
            )

            try:
                book = await self.api.get_orderbook(token_id)
                await self._record_api_success()
            except PolymarketAPIError as exc:
                await self._record_api_error(f"clob_sell:{token_id[:12]}", exc)
                self._schedule_sell_retry(
                    wallet=wallet,
                    base_tx_hash=root_tx,
                    condition_id=condition_id,
                    token_id=token_id,
                    outcome=outcome,
                    question=question,
                    wallet_price=wallet_price,
                    whale_sold_shares=whale_sold_shares,
                    attempt=attempt,
                    reason=f"orderbook_api_error: {str(exc)[:100]}",
                )
                return

            if book is None:
                logger.warning("SELL пропущен: стакан 404 для %s [%s] (ждём экспирацию/retry)", question[:45], outcome)
                self._schedule_sell_retry(
                    wallet=wallet,
                    base_tx_hash=root_tx,
                    condition_id=condition_id,
                    token_id=token_id,
                    outcome=outcome,
                    question=question,
                    wallet_price=wallet_price,
                    whale_sold_shares=whale_sold_shares,
                    attempt=attempt,
                    reason="orderbook_404",
                )
                return

            async with self._trade_lock:
                pos = await self.db.get_open_position_for_wallet_token(
                    bot_id=self.cfg.bot_id,
                    source_wallet=wallet.address,
                    token_id=token_id,
                )
                if pos is None or pos.shares <= 1e-9:
                    return

                enforce_dust = self.executor is not None
                sell_plan = plan_sell_execution(
                    pos.shares,
                    sell_ratio,
                    min_shares=self.cfg.min_sell_shares,
                    enforce_dust_guard=enforce_dust,
                )
                if sell_plan.action == "SKIP_SELL_DUST":
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_SELL_DUST",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=pos.market_question,
                        token_id=token_id,
                        outcome=pos.outcome,
                        wallet_price=wallet_price,
                        sim_price=wallet_price,
                        slippage_pct=0.0,
                        size_usd=pos.cost_usd * sell_ratio,
                        note=sell_plan.reason,
                    )
                    logger.info(
                        "SKIP_SELL_DUST [%s] %s [%s]: %s",
                        wallet.label,
                        pos.market_question[:50],
                        pos.outcome,
                        sell_plan.reason,
                    )
                    return

                shares_to_sell = sell_plan.shares_to_sell
                paper_sell_fee_rate, paper_sell_fee_exp = await self._paper_fee_schedule(condition_id)
                sim = simulate_sell_from_book(
                    book=book,
                    shares_to_sell=shares_to_sell,
                    wallet_price=wallet_price,
                    fee_rate=self.cfg.fee_rate,
                    fee_schedule_rate=paper_sell_fee_rate,
                    fee_schedule_exponent=paper_sell_fee_exp,
                )
                if not sim.ok or sim.vwap_price is None or sim.slippage_pct is None:
                    logger.warning(
                        "SELL пропущен (нет бидов) для %s [%s]: %s",
                        question[:45],
                        outcome,
                        sim.reason,
                    )
                    self._schedule_sell_retry(
                        wallet=wallet,
                        base_tx_hash=root_tx,
                        condition_id=condition_id,
                        token_id=token_id,
                        outcome=outcome,
                        question=question,
                        wallet_price=wallet_price,
                        whale_sold_shares=whale_sold_shares,
                        attempt=attempt,
                        reason=f"empty_bids ({sim.reason})",
                    )
                    return

                allow_sell, slip_warn, slip_note = evaluate_sell_slippage(
                    sim.slippage_pct,
                    sim.vwap_price,
                    wallet_price,
                    max_sell_slippage_pct=self.cfg.max_sell_slippage_pct,
                    block_non_emergency=self.cfg.block_sell_on_high_slippage,
                )
                if slip_warn:
                    logger.warning(
                        "SELL slippage alert [%s] %s [%s]: %s",
                        wallet.label,
                        pos.market_question[:50],
                        pos.outcome,
                        slip_note,
                    )
                if not allow_sell:
                    await self.db.record_skip(
                        bot_id=self.cfg.bot_id,
                        action="SKIP_SELL_SLIPPAGE",
                        source_wallet=wallet.address,
                        tx_hash=tx_hash,
                        market_question=pos.market_question,
                        token_id=token_id,
                        outcome=pos.outcome,
                        wallet_price=wallet_price,
                        sim_price=sim.vwap_price,
                        slippage_pct=sim.slippage_pct,
                        size_usd=sim.gross_usd,
                        note=slip_note,
                    )
                    return

                exec_sell_price = sim.vwap_price
                exec_sell_shares = sim.shares_sold
                exec_gross_usd = sim.gross_usd
                exec_fee_usd = sim.fee_usd
                exec_net_usd = sim.net_usd
                note_parts = [f"ratio={min(1.0, sim.shares_sold / pos.shares):.2%}", sell_plan.reason, sim.reason]
                if attempt > 1:
                    note_parts.append(f"retry_attempt={attempt}")
                if slip_note:
                    note_parts.append(slip_note)

                async def _execute_and_commit_sell() -> tuple[bool, bool, float, float, float, float, str | None]:
                    nonlocal exec_sell_price, exec_sell_shares, exec_gross_usd, exec_fee_usd, exec_net_usd
                    pending_id: int | None = None
                    executed_live_sell = False
                    sell_oid = ""
                    retry_reason: str | None = None

                    if self.executor is not None:
                        sell_limit_price = max(0.01, min(0.99, sim.worst_bid or sim.vwap_price))
                        sell_tick = None
                        try:
                            if book.get("tick_size") is not None:
                                sell_tick = float(book["tick_size"])
                        except (TypeError, ValueError):
                            sell_tick = None
                        fee_sched_rate, fee_sched_exp = await self._resolve_fee_schedule(condition_id)
                        if self._is_micro_live:
                            pending_id = await self.db.create_pending_order(
                                bot_id=self.cfg.bot_id,
                                tx_hash=tx_hash,
                                source_wallet=wallet.address,
                                condition_id=condition_id,
                                token_id=token_id,
                                outcome=pos.outcome,
                                market_question=pos.market_question,
                                side="SELL",
                                requested_usd=sim.gross_usd,
                                requested_shares=sim.shares_sold,
                                limit_price=sell_limit_price,
                                order_type="FAK",
                                note=f"pre_submit_sell_attempt={attempt}",
                            )
                        try:
                            sell_res = await self.executor.place_order(
                                token_id=token_id,
                                side="SELL",
                                price=sell_limit_price,
                                size_usd=sim.gross_usd,
                                shares=sim.shares_sold,
                                order_type="FAK",
                                tick_size=sell_tick,
                                neg_risk=bool(book.get("neg_risk", False)),
                                book_version=book.get("version"),
                                market_label=pos.market_question,
                                fee_schedule_rate=fee_sched_rate,
                                fee_schedule_exponent=fee_sched_exp,
                            )
                        except TypeError:
                            sell_res = await self.executor.place_order(
                                token_id=token_id,
                                side="SELL",
                                price=sell_limit_price,
                                size_usd=sim.gross_usd,
                                shares=sim.shares_sold,
                                order_type="FAK",
                                tick_size=sell_tick,
                                neg_risk=bool(book.get("neg_risk", False)),
                                book_version=book.get("version"),
                                market_label=pos.market_question,
                            )
                        sell_oid = sell_res.order_id
                        if sell_res.kill_switch_triggered:
                            await self._trigger_kill_switch(
                                f"kill_switch: {sell_res.kill_switch_reason}"
                            )
                        if not sell_res.ok:
                            if pending_id is not None:
                                keep_pending = bool(getattr(sell_res, "needs_reconcile", False)) or (
                                    sell_res.reason in ("CLOB_ORDER_ERROR", "CLOB_ORDER_PENDING_RECONCILE")
                                )
                                await self.db.update_pending_order(
                                    pending_id,
                                    status="PENDING_RECONCILE" if keep_pending else "CLOSED_UNFILLED",
                                    order_id=sell_res.order_id,
                                    note=f"{sell_res.reason}: {sell_res.error}",
                                )
                            await self.db.record_skip(
                                bot_id=self.cfg.bot_id,
                                action=sell_res.reason or "SKIP_SELL_REJECTED",
                                source_wallet=wallet.address,
                                tx_hash=tx_hash,
                                market_question=pos.market_question,
                                token_id=token_id,
                                outcome=pos.outcome,
                                wallet_price=wallet_price,
                                sim_price=sim.vwap_price,
                                slippage_pct=sim.slippage_pct,
                                size_usd=sim.gross_usd,
                                note=f"clob_sell_{sell_res.reason}: {sell_res.error}",
                            )
                            if sell_res.reason == "CLOB_INSUFFICIENT_BALANCE":
                                logger.error(
                                    "CLOB_INSUFFICIENT_BALANCE on SELL [%s] %s [%s]: %s",
                                    wallet.label,
                                    pos.market_question[:50],
                                    pos.outcome,
                                    sell_res.error,
                                )
                            elif sell_res.reason in ("SKIP_FOK_UNFILLED", "CLOB_ORDER_ERROR", "CLOB_ORDER_PENDING_RECONCILE"):
                                retry_reason = f"{sell_res.reason}: {sell_res.error[:80]}"
                            return False, False, 0.0, 0.0, 0.0, 0.0, retry_reason

                        if not sell_res.dry_run and sell_res.shares > 0:
                            executed_live_sell = True
                            self._invalidate_live_usdc_cache()
                            exec_sell_price = sell_res.fill_price
                            exec_sell_shares = sell_res.shares
                            exec_gross_usd = sell_res.filled_usd
                            exec_fee_usd = sell_res.fee_usd
                            exec_net_usd = max(0.0, exec_gross_usd - exec_fee_usd)
                        fee_src_tag = f";fee_src={sell_res.fee_source}" if getattr(sell_res, "fee_source", "") else ""
                        note_parts.insert(0, f"exec={self._execution_status_label};oid={sell_res.order_id}{fee_src_tag}")

                    actual_fraction = min(1.0, exec_sell_shares / pos.shares)
                    remaining_shares = max(0.0, pos.shares - exec_sell_shares)
                    try:
                        book_min_size = float(book.get("min_order_size") or 0.0)
                    except (TypeError, ValueError):
                        book_min_size = 0.0
                    dust_floor = max(float(getattr(self.cfg, "reconcile_dust_shares", 0.01) or 0.01), 0.01)
                    # P1-4: Close dust residuals (< 0.01 share, e.g. 15.8333 -> 15.83 leaves 0.0033)
                    # or unsellable sub-min_order_size remainder on a full-exit SELL so it never blocks whale slots!
                    min_sellable = max(
                        dust_floor,
                        book_min_size,
                        float(self.cfg.min_sell_shares or 0.0) if self.executor is not None else 0.0,
                    )
                    is_dust_rem = remaining_shares < dust_floor
                    is_unsellable_rem = (
                        self.executor is not None
                        and remaining_shares < min_sellable
                        and (sell_plan.close_completely or sell_ratio >= 0.999)
                    )
                    close_completely = is_dust_rem or is_unsellable_rem or (
                        (sell_plan.close_completely or sell_ratio >= 0.999)
                        and exec_sell_shares >= pos.shares - dust_floor
                    )
                    if close_completely and remaining_shares > 1e-6:
                        note_parts.append(f"dust_closed_rem={remaining_shares:.4f}sh")
                    cost_basis_sold = pos.cost_usd if close_completely else (pos.cost_usd * actual_fraction)

                    commit_err = ""
                    try:
                        c_ok, c_pnl, c_cash = await self.db.commit_sell(
                            bot_id=self.cfg.bot_id,
                            position_id=pos.id,
                            source_wallet=wallet.address,
                            tx_hash=tx_hash,
                            market_question=pos.market_question,
                            token_id=token_id,
                            outcome=pos.outcome,
                            wallet_price=wallet_price,
                            sim_price=exec_sell_price,
                            slippage_pct=sim.slippage_pct,
                            shares_sold=exec_sell_shares,
                            gross_proceeds_usd=exec_gross_usd,
                            net_proceeds_usd=exec_net_usd,
                            fee_usd=exec_fee_usd,
                            cost_basis_sold=cost_basis_sold,
                            close_completely=close_completely,
                            note="; ".join(p for p in note_parts if p),
                            execution_status=self._execution_status_label,
                        )
                    except Exception as db_exc:
                        c_ok, c_pnl, c_cash = False, 0.0, 0.0
                        commit_err = str(db_exc)

                    if executed_live_sell and not c_ok:
                        crit_msg = (
                            f"CRITICAL: Live on-chain SELL FILLED (oid={sell_oid[:18]}, token={token_id[:14]}, "
                            f"shares={exec_sell_shares:.4f}, net=${exec_net_usd:.2f}, fee=${exec_fee_usd:.4f}) "
                            f"FAILED TO COMMIT TO DB (tx={tx_hash[:18]}, err={commit_err or 'commit_returned_false'})!"
                        )
                        logger.critical(crit_msg)
                        if pending_id is not None:
                            await self.db.update_pending_order(
                                pending_id,
                                status="COMMIT_FAILED",
                                order_id=sell_oid,
                                filled_shares=exec_sell_shares,
                                filled_usd=exec_gross_usd,
                                fee_usd=exec_fee_usd,
                                note=crit_msg[:280],
                            )
                        await self._trigger_kill_switch(
                            f"kill_switch: live_sell_db_commit_failed (oid={sell_oid[:16]}, token={token_id[:12]})"
                        )
                        return True, False, 0.0, c_cash, actual_fraction, cost_basis_sold, None

                    if pending_id is not None:
                        await self.db.update_pending_order(
                            pending_id,
                            status="COMMITTED" if c_ok else "CLOSED_UNFILLED",
                            order_id=sell_oid,
                            filled_shares=exec_sell_shares,
                            filled_usd=exec_gross_usd,
                            fee_usd=exec_fee_usd,
                            note="committed" if c_ok else "not_committed",
                        )
                    return True, c_ok, c_pnl, c_cash, actual_fraction, cost_basis_sold, None

                (
                    proceeded,
                    committed,
                    pnl_usd,
                    new_cash,
                    actual_fraction,
                    cost_basis_sold,
                    retry_reason,
                ) = await self._run_shielded_order(_execute_and_commit_sell())
                if not proceeded:
                    if retry_reason:
                        self._schedule_sell_retry(
                            wallet=wallet,
                            base_tx_hash=root_tx,
                            condition_id=condition_id,
                            token_id=token_id,
                            outcome=outcome,
                            question=question,
                            wallet_price=wallet_price,
                            whale_sold_shares=whale_sold_shares,
                            attempt=attempt,
                            reason=retry_reason,
                        )
                    return

                if committed:
                    pnl_pct = (pnl_usd / cost_basis_sold * 100.0) if cost_basis_sold > 0 else 0.0
                    logger.info(
                        "EXECUTED SELL [%s] %s [%s]: %.0f%% pos, whale=$%.4f -> exec=$%.4f (%+.2f%%) "
                        "shares=%.2f net=$%.2f fee=$%.4f pnl=%+.2f$ cash=$%.2f",
                        wallet.label,
                        pos.market_question[:50],
                        pos.outcome,
                        actual_fraction * 100.0,
                        wallet_price,
                        exec_sell_price,
                        sim.slippage_pct,
                        exec_sell_shares,
                        exec_net_usd,
                        exec_fee_usd,
                        pnl_usd,
                        new_cash,
                    )
                    await self.tg.notify_sell(
                        market_question=pos.market_question,
                        outcome=pos.outcome,
                        wallet_label=wallet.label,
                        wallet_addr=wallet.address,
                        wallet_price=wallet_price,
                        sim_price=exec_sell_price,
                        slippage_pct=sim.slippage_pct,
                        shares_sold=exec_sell_shares,
                        sell_pct_of_pos=actual_fraction * 100.0,
                        net_proceeds=exec_net_usd,
                        fee_usd=exec_fee_usd,
                        pnl_usd=pnl_usd,
                        pnl_pct=pnl_pct,
                        cash_after=new_cash,
                    )
        finally:
            self._in_flight_txs.discard(tx_hash)

    # ------------------------------------------------------------------
    # Loop 2: Market Resolution Check (every 15 min)
    # ------------------------------------------------------------------
    async def resolution_loop(self) -> None:
        logger.info(
            "Запущена фоновая проверка экспирации рынков (раз в %.0f мин)",
            self.cfg.resolution_check_interval_sec / 60.0,
        )
        # Small initial delay so startup finishes cleanly
        await self._sleep_cancelable(15.0)
        while not self.stop_event.is_set():
            try:
                await self.check_resolutions_once(check_onchain_redeems=True)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                await self._record_api_error("resolution_loop", exc)
            await self._sleep_cancelable(self.cfg.resolution_check_interval_sec)

    async def _resolve_from_onchain_redeems(
        self,
        candidate_positions: list[Position],
        *,
        funder: str | None = None,
    ) -> int:
        """Close DB OPEN positions that already have a confirmed on-chain ``REDEEM`` in Data API.

        Polymarket's ``AutoRedeemOperator`` can redeem a winning position on-chain (crediting
        ``pUSD`` immediately and removing it from ``/v2/positions``) 1-4 minutes BEFORE CLOB
        ``/markets/{cid}`` or Gamma API flip ``closed=true`` / ``winner=true``. Checking Data
        API ``/v2/activity?type=REDEEM`` closes those positions accurately using the actual
        on-chain USDC payout and prevents false ``kill_switch: reconcile_drift`` triggers.
        """
        if not candidate_positions or not self._is_micro_live or self.executor is None:
            return 0
        self._last_redeem_manual_sell_detected = False
        self._last_redeem_anomalous_detected = False
        get_activity = getattr(self.api, "get_user_activity", None)
        if not callable(get_activity):
            return 0

        addr = (
            funder
            or self.executor.credentials.funder_address
            or self.executor.credentials.wallet_address
            or ""
        ).strip().lower()
        if not addr:
            return 0

        try:
            redeem_events, _ = await get_activity(
                user=addr,
                activity_type="REDEEM",
                limit=100,
            )
        except Exception as exc:
            logger.warning("Не удалось получить /v2/activity?type=REDEEM для %s: %s", addr[:12], exc)
            return 0

        if not isinstance(redeem_events, list) or not redeem_events:
            return 0

        # Detect external manual SELL trades on missing positions (must NEVER be debounced as AutoRedeem!)
        cand_toks = {str(p.token_id or "").strip() for p in candidate_positions if p.token_id}
        cand_cids = {str(p.condition_id or "").strip().lower() for p in candidate_positions if p.condition_id}
        for ev in redeem_events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "").strip().upper()
            ev_side = str(ev.get("side") or "").strip().upper()
            if ev_type == "TRADE" and ev_side == "SELL":
                ev_tok = str(ev.get("token_id") or ev.get("asset") or "").strip()
                ev_cid = str(ev.get("condition_id") or ev.get("conditionId") or "").strip().lower()
                if (ev_tok and ev_tok in cand_toks) or (ev_cid and ev_cid in cand_cids):
                    self._last_redeem_manual_sell_detected = True
                    break

        # Count open positions per condition_id so condition-only fallback is unambiguous
        all_open = await self.db.get_open_positions(self.cfg.bot_id)
        cond_counts: dict[str, int] = {}
        for p in all_open:
            cid_low = (p.condition_id or "").strip().lower()
            cond_counts[cid_low] = cond_counts.get(cid_low, 0) + 1

        resolved_count = 0
        for pos in candidate_positions:
            cid_low = (pos.condition_id or "").strip().lower()
            matched, payout_usd, settle_price, note = match_onchain_redeem_for_position(
                pos,
                redeem_events,
                single_open_on_condition=(cond_counts.get(cid_low, 1) <= 1),
            )
            if not matched:
                if note.startswith("redeem_payout_exceeds_shares"):
                    self._last_redeem_anomalous_detected = True
                    logger.warning(
                        "Аномальная выплата REDEEM для %s [%s]: %s — авто-закрытие пропущено",
                        pos.market_question[:50],
                        pos.outcome,
                        note,
                    )
                continue

            try:
                async with self._trade_lock:
                    committed, payout, pnl_usd, new_cash = await self.db.commit_resolve(
                        bot_id=self.cfg.bot_id,
                        position=pos,
                        settlement_price=settle_price,
                        note=note,
                        payout_usd_override=payout_usd,
                    )
            except Exception as exc:
                logger.exception(
                    "Ошибка DB commit_resolve по on-chain REDEEM для pos_id=%s (%s [%s]): %s",
                    pos.id,
                    pos.market_question[:50],
                    pos.outcome,
                    exc,
                )
                continue

            if committed:
                resolved_count += 1
                pnl_pct = (pnl_usd / pos.cost_usd * 100.0) if pos.cost_usd > 0 else 0.0
                logger.info(
                    "RESOLVED %s [%s] @ $%.2f: payout=$%.2f pnl=%+.2f$ cash=$%.2f (%s)",
                    pos.market_question[:50],
                    pos.outcome,
                    settle_price,
                    payout,
                    pnl_usd,
                    new_cash,
                    note,
                )
                try:
                    await self.tg.notify_resolve(
                        market_question=pos.market_question,
                        outcome=pos.outcome,
                        settlement_price=settle_price,
                        shares=pos.shares,
                        payout_usd=payout,
                        pnl_usd=pnl_usd,
                        pnl_pct=pnl_pct,
                        cash_after=new_cash,
                    )
                except Exception as tg_exc:
                    logger.warning("Ошибка отправки Telegram notify_resolve (REDEEM): %s", tg_exc)

        return resolved_count

    async def check_resolutions_once(self, *, check_onchain_redeems: bool = True) -> int:
        open_positions = await self.db.get_open_positions(self.cfg.bot_id)
        if not open_positions:
            return 0

        by_cond: dict[str, list[Position]] = {}
        for pos in open_positions:
            by_cond.setdefault(pos.condition_id, []).append(pos)

        resolved_count = 0
        unresolved_positions: list[Position] = []
        for condition_id, positions in by_cond.items():
            if self.stop_event.is_set():
                break

            clob_market: dict[str, Any] | None = None
            gamma_market: dict[str, Any] | None = None
            api_ok = False
            last_err: Exception | None = None

            # 1) Authoritative CLOB /markets/{condition_id} (returns both open & closed with tokens[].winner)
            try:
                clob_market = await self.api.get_clob_market(condition_id)
                api_ok = True
            except Exception as exc:
                last_err = exc
                logger.warning("CLOB market fetch error for %s: %s", condition_id[:16], exc)

            # 2) Fallback / cross-check Gamma API with closed=true whenever CLOB doesn't resolve yet
            need_gamma = clob_market is None
            if not need_gamma and isinstance(clob_market, dict) and clob_market.get("closed"):
                tokens = clob_market.get("tokens")
                has_winner = isinstance(tokens, list) and any(
                    isinstance(t, dict) and t.get("winner") is True for t in tokens
                )
                if not has_winner:
                    need_gamma = True

            if need_gamma:
                try:
                    gamma_market = await self.api.get_market_by_condition(
                        condition_id, include_closed=True
                    )
                    api_ok = True
                except Exception as exc:
                    last_err = exc
                    logger.warning("Gamma market fetch error for %s: %s", condition_id[:16], exc)

            if api_ok:
                await self._record_api_success()
            elif last_err is not None:
                await self._record_api_error(f"resolve:{condition_id[:14]}", last_err)
                unresolved_positions.extend(positions)
                continue

            if clob_market is None and gamma_market is None:
                logger.warning(
                    "Резолвер: рынок не найден в CLOB и Gamma (condition_id=%s, market=%s)",
                    condition_id[:18],
                    positions[0].market_question[:50],
                )
                unresolved_positions.extend(positions)
                continue

            for pos in positions:
                try:
                    is_resolved, settle_price, note = resolve_position_from_sources(
                        clob_market, gamma_market, pos.token_id, pos.outcome
                    )
                    if not is_resolved or settle_price is None:
                        unresolved_positions.append(pos)
                        if note.startswith("closed_pending") or "not_found" in note:
                            logger.info(
                                "Резолвер: ждём официальный расчёт %s [%s] — %s",
                                pos.market_question[:50],
                                pos.outcome,
                                note,
                            )
                        else:
                            logger.debug(
                                "Резолвер: рынок ещё активен %s [%s] (%s)",
                                pos.market_question[:50],
                                pos.outcome,
                                note,
                            )
                        continue

                    async with self._trade_lock:
                        committed, payout, pnl_usd, new_cash = await self.db.commit_resolve(
                            bot_id=self.cfg.bot_id,
                            position=pos,
                            settlement_price=settle_price,
                            note=note,
                        )

                    if committed:
                        resolved_count += 1
                        pnl_pct = (pnl_usd / pos.cost_usd * 100.0) if pos.cost_usd > 0 else 0.0
                        logger.info(
                            "RESOLVED %s [%s] @ $%.2f: payout=$%.2f pnl=%+.2f$ cash=$%.2f (%s)",
                            pos.market_question[:50],
                            pos.outcome,
                            settle_price,
                            payout,
                            pnl_usd,
                            new_cash,
                            note,
                        )
                        try:
                            await self.tg.notify_resolve(
                                market_question=pos.market_question,
                                outcome=pos.outcome,
                                settlement_price=settle_price,
                                shares=pos.shares,
                                payout_usd=payout,
                                pnl_usd=pnl_usd,
                                pnl_pct=pnl_pct,
                                cash_after=new_cash,
                            )
                        except Exception as tg_exc:
                            logger.warning("Ошибка отправки Telegram notify_resolve: %s", tg_exc)
                except Exception as pos_exc:
                    unresolved_positions.append(pos)
                    logger.exception(
                        "Ошибка обработки расчёта позиции id=%s (%s [%s]): %s",
                        pos.id,
                        pos.market_question[:50],
                        pos.outcome,
                        pos_exc,
                    )

        # 3) MICRO_LIVE fallback: if AutoRedeem already settled a position on-chain before
        # CLOB/Gamma flipped closed=true, check /v2/positions + /v2/activity?type=REDEEM.
        if (
            check_onchain_redeems
            and unresolved_positions
            and self._is_micro_live
            and self.executor is not None
            and not self.stop_event.is_set()
        ):
            get_positions = getattr(self.api, "get_user_positions", None)
            funder = (
                self.executor.credentials.funder_address or self.executor.credentials.wallet_address or ""
            ).strip().lower()
            if callable(get_positions) and funder:
                try:
                    onchain_rows, _ = await get_positions(user=funder, status="OPEN", limit=100)
                    dust_floor = max(float(getattr(self.cfg, "reconcile_dust_shares", 0.01) or 0.01), 0.01)
                    active_toks = {
                        str(p.get("token_id") or "").strip()
                        for p in (onchain_rows or [])
                        if isinstance(p, dict)
                        and not (
                            bool(p.get("redeemable", False))
                            or str(p.get("status") or "").upper() == "REDEEMABLE"
                        )
                        and float(p.get("current_size") or 0.0) >= dust_floor
                        and str(p.get("token_id") or "").strip()
                    }
                    absent_positions = [
                        p for p in unresolved_positions if p.token_id not in active_toks and p.shares >= dust_floor
                    ]
                    if absent_positions:
                        resolved_count += await self._resolve_from_onchain_redeems(
                            absent_positions,
                            funder=funder,
                        )
                except Exception as exc:
                    logger.warning("Ошибка on-chain REDEEM проверки в check_resolutions_once: %s", exc)

        return resolved_count

    # ------------------------------------------------------------------
    # Loop 3: Kill-Switch Monitor (every 60s)
    # ------------------------------------------------------------------
    async def _evaluate_kill_switch_snapshot(self, snap: PortfolioSnapshot) -> bool:
        """Evaluate daily loss and max drawdown against Kill-Switch limits.

        Realized ("Факт") breaches trigger immediately; floating MTM breaches
        require ``self._ks_mtm_debounce_ticks`` (default 3) consecutive ticks
        to filter out transient live-match / thin-book dips.
        """
        if not snap.state.is_active:
            self._ks_daily_mtm_breach_ticks = 0
            self._ks_dd_mtm_breach_ticks = 0
            return False

        debounce_ticks = max(1, int(getattr(self, "_ks_mtm_debounce_ticks", 3)))
        realized_eq = snap.state.cash_usd + snap.open_cost_usd
        realized_pnl_total = realized_eq - snap.state.initial_balance_usd
        mode_tag = "MTM / плавающий" if snap.unrealized_pnl_usd < -0.01 else "Факт"

        daily_start = snap.state.daily_start_equity_usd
        rolling_24h_peak = snap.rolling_24h_peak_equity_usd or realized_eq
        daily_base = max(daily_start, rolling_24h_peak)
        if snap.daily_base_equity_usd > 0.0:
            daily_base = max(daily_base, snap.daily_base_equity_usd)
        ks_daily_pnl_usd = snap.equity_usd - daily_base
        ks_daily_pnl_pct = (ks_daily_pnl_usd / daily_base * 100.0) if daily_base > 0 else 0.0
        realized_daily_pct = (
            ((realized_eq - daily_base) / daily_base * 100.0) if daily_base > 0 else 0.0
        )
        base_note = (
            f"base=max(day=${daily_start:,.2f}, 24h_peak=${rolling_24h_peak:,.2f}), "
            if rolling_24h_peak > daily_start + 0.01
            else ""
        )
        peak_eq = snap.state.peak_equity_usd
        realized_dd_pct = (
            (max(0.0, peak_eq - realized_eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        )

        # 1. Daily loss limit check (honest MTM equity vs max(daily_start, rolling_24h_peak))
        if ks_daily_pnl_pct <= -self.cfg.daily_loss_limit_pct:
            is_fact_daily = realized_daily_pct <= -self.cfg.daily_loss_limit_pct
            if is_fact_daily:
                reason = (
                    f"Daily loss limit breached (Факт): "
                    f"${daily_base:,.2f} -> ${snap.equity_usd:,.2f} "
                    f"({ks_daily_pnl_pct:+.1f}% <= -{self.cfg.daily_loss_limit_pct:.1f}%, "
                    f"{base_note}delta={ks_daily_pnl_usd:+.2f}$, realized={realized_pnl_total:+.2f}$, "
                    f"mtm={snap.unrealized_pnl_usd:+.2f}$)"
                )
                await self._trigger_kill_switch(reason, snapshot=snap)
                return True

            self._ks_daily_mtm_breach_ticks += 1
            if self._ks_daily_mtm_breach_ticks >= debounce_ticks:
                reason = (
                    f"Daily loss limit breached ({mode_tag}, {self._ks_daily_mtm_breach_ticks}/{debounce_ticks} тиков): "
                    f"${daily_base:,.2f} -> ${snap.equity_usd:,.2f} "
                    f"({ks_daily_pnl_pct:+.1f}% <= -{self.cfg.daily_loss_limit_pct:.1f}%, "
                    f"{base_note}delta={ks_daily_pnl_usd:+.2f}$, realized={realized_pnl_total:+.2f}$, "
                    f"mtm={snap.unrealized_pnl_usd:+.2f}$)"
                )
                await self._trigger_kill_switch(reason, snapshot=snap)
                return True
            logger.warning(
                "KILL-SWITCH предупреждение (Daily MTM тик %d/%d): $%.2f -> $%.2f (%.1f%% <= -%.1f%%, %srealized=%+.2f$, mtm=%+.2f$)",
                self._ks_daily_mtm_breach_ticks,
                debounce_ticks,
                daily_base,
                snap.equity_usd,
                ks_daily_pnl_pct,
                self.cfg.daily_loss_limit_pct,
                base_note,
                realized_pnl_total,
                snap.unrealized_pnl_usd,
            )
        elif self._ks_daily_mtm_breach_ticks > 0:
            logger.info(
                "KILL-SWITCH Daily MTM предупреждение снято (был тик %d/%d): equity=$%.2f (%.1f%% > -%.1f%%)",
                self._ks_daily_mtm_breach_ticks,
                debounce_ticks,
                snap.equity_usd,
                ks_daily_pnl_pct,
                self.cfg.daily_loss_limit_pct,
            )
            self._ks_daily_mtm_breach_ticks = 0

        # 2. Max drawdown limit check (realized HWM peak vs honest MTM equity)
        if snap.drawdown_pct >= self.cfg.max_drawdown_pct:
            is_fact_dd = realized_dd_pct >= self.cfg.max_drawdown_pct
            if is_fact_dd and not bool(getattr(self.cfg, "ks_debounce_fact_drawdown", False)):
                reason = (
                    f"Max drawdown breached (Факт): "
                    f"peak ${peak_eq:,.2f} -> ${snap.equity_usd:,.2f} "
                    f"(-{snap.drawdown_pct:.1f}% >= -{self.cfg.max_drawdown_pct:.1f}%, "
                    f"dd=-{snap.drawdown_usd:.2f}$, realized={realized_pnl_total:+.2f}$, "
                    f"mtm={snap.unrealized_pnl_usd:+.2f}$)"
                )
                await self._trigger_kill_switch(reason, snapshot=snap)
                return True

            dd_mode_tag = "Факт" if is_fact_dd else mode_tag
            self._ks_dd_mtm_breach_ticks += 1
            if self._ks_dd_mtm_breach_ticks >= debounce_ticks:
                reason = (
                    f"Max drawdown breached ({dd_mode_tag}, {self._ks_dd_mtm_breach_ticks}/{debounce_ticks} тиков): "
                    f"peak ${peak_eq:,.2f} -> ${snap.equity_usd:,.2f} "
                    f"(-{snap.drawdown_pct:.1f}% >= -{self.cfg.max_drawdown_pct:.1f}%, "
                    f"dd=-{snap.drawdown_usd:.2f}$, realized={realized_pnl_total:+.2f}$, "
                    f"mtm={snap.unrealized_pnl_usd:+.2f}$)"
                )
                await self._trigger_kill_switch(reason, snapshot=snap)
                return True
            logger.warning(
                "KILL-SWITCH предупреждение (Drawdown %s тик %d/%d): peak $%.2f -> $%.2f (-%.1f%% >= -%.1f%%, dd=-%.2f$, realized=%+.2f$, mtm=%+.2f$)",
                dd_mode_tag,
                self._ks_dd_mtm_breach_ticks,
                debounce_ticks,
                peak_eq,
                snap.equity_usd,
                snap.drawdown_pct,
                self.cfg.max_drawdown_pct,
                snap.drawdown_usd,
                realized_pnl_total,
                snap.unrealized_pnl_usd,
            )
        elif self._ks_dd_mtm_breach_ticks > 0:
            logger.info(
                "KILL-SWITCH Drawdown MTM предупреждение снято (был тик %d/%d): peak $%.2f -> $%.2f (-%.1f%% < -%.1f%%)",
                self._ks_dd_mtm_breach_ticks,
                debounce_ticks,
                peak_eq,
                snap.equity_usd,
                snap.drawdown_pct,
                self.cfg.max_drawdown_pct,
            )
            self._ks_dd_mtm_breach_ticks = 0

        return False

    async def _reanchor_hwm_on_manual_resume(
        self,
        *,
        prev_reason: str,
        source: str,
        now_epoch: float | None = None,
    ) -> tuple[bool, PortfolioSnapshot, str]:
        """Re-anchor peak_equity_usd, daily_start_equity_usd, and rolling_24h_peak on manual resume.

        Prevents an immediate Kill-Switch re-trigger on tick 1 after manual resume from a
        `peak_drawdown` / `daily_loss` pause (whether resumed via Telegram `/resume` or externally
        via Dashboard / TG Hub control bridge writing `is_active: 0 -> 1` in SQLite).
        """
        self._consecutive_api_errors = 0
        self._ks_daily_mtm_breach_ticks = 0
        self._ks_dd_mtm_breach_ticks = 0
        await self.db.advance_all_wallets_ts(int(time.time() if now_epoch is None else now_epoch))

        snap = await self.compute_portfolio_snapshot(update_watermarks=False, now_epoch=now_epoch)
        honest_eq = float(snap.equity_usd)
        old_peak = float(snap.state.peak_equity_usd)
        old_daily_start = float(snap.state.daily_start_equity_usd)
        old_24h_peak = float(snap.rolling_24h_peak_equity_usd)
        old_daily_base = max(old_daily_start, old_24h_peak)

        old_dd_pct = ((old_peak - honest_eq) / old_peak * 100.0) if old_peak > 0 else 0.0
        old_daily_pnl_pct = (
            ((honest_eq - old_daily_base) / old_daily_base * 100.0) if old_daily_base > 0 else 0.0
        )

        reason_low = (prev_reason or "").lower()
        was_ks_dd = ("max drawdown" in reason_low) or ("peak_drawdown" in reason_low)
        was_ks_daily = ("daily loss" in reason_low) or ("daily_loss" in reason_low)
        dd_would_retrigger = old_dd_pct >= float(self.cfg.max_drawdown_pct) - 1e-9
        daily_would_retrigger = old_daily_pnl_pct <= -float(self.cfg.daily_loss_limit_pct) + 1e-9

        should_reanchor = was_ks_dd or was_ks_daily or dd_would_retrigger or daily_would_retrigger
        if should_reanchor:
            await self.db.update_equity_watermarks(
                bot_id=self.cfg.bot_id,
                peak_equity_usd=honest_eq,
                daily_start_equity_usd=honest_eq,
                daily_reset_date=self._today_local_str(),
            )
            await self.db.reset_rolling_24h_peak_equity(
                self.cfg.bot_id,
                honest_eq,
                now_epoch=now_epoch,
            )
            await self.db.clear_last_pause_reason(self.cfg.bot_id)
            logger.warning(
                "MANUAL_RESUME_REANCHOR_HWM [%s] (source=%s, prev_reason=%r): "
                "peak_equity $%.2f -> $%.2f, daily_start $%.2f -> $%.2f, rolling_24h_peak $%.2f -> $%.2f "
                "(old_dd=-%.1f%%, old_daily=%+.1f%%)",
                self.cfg.bot_id,
                source,
                (prev_reason or "")[:120],
                old_peak,
                honest_eq,
                old_daily_start,
                honest_eq,
                old_24h_peak,
                honest_eq,
                old_dd_pct,
                old_daily_pnl_pct,
            )
            snap = await self.compute_portfolio_snapshot(update_watermarks=False, now_epoch=now_epoch)
            reset_note = (
                f"\nHWM и дневная база перепривязаны к текущей честной equity (${honest_eq:,.2f})."
            )
            return True, snap, reset_note

        await self.db.clear_last_pause_reason(self.cfg.bot_id)
        return False, snap, ""

    async def _check_manual_resume_reanchor(
        self,
        *,
        source: str = "external_db",
        now_epoch: float | None = None,
    ) -> bool:
        """Detect external DB transition `is_active: 0 -> 1` (e.g. TG Hub / Dashboard) and re-anchor HWM."""
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            return False

        if not state.is_active:
            self._last_known_is_active = False
            self._last_known_pause_reason = (
                state.pause_reason or state.last_pause_reason or self._last_known_pause_reason
            )
            return False

        transitioned_from_pause = (self._last_known_is_active is False) or bool(
            (state.last_pause_reason or "").strip()
        )
        if transitioned_from_pause:
            prev_reason = self._last_known_pause_reason or state.last_pause_reason or ""
            reanchored, _snap, _note = await self._reanchor_hwm_on_manual_resume(
                prev_reason=prev_reason,
                source=source,
                now_epoch=now_epoch,
            )
            self._last_known_is_active = True
            self._last_known_pause_reason = None
            return reanchored

        self._last_known_is_active = True
        return False

    async def kill_switch_loop(self) -> None:
        logger.info(
            "Запущен мониторинг Kill-Switch (интервал %.0f сек; дневной лимит -%.1f%% от max(day_start,24h_peak), "
            "макс. просадка -%.1f%%, peak=realized, mtm_debounce=%d тика, fact_dd_debounce=%s)",
            self.cfg.kill_switch_check_interval_sec,
            self.cfg.daily_loss_limit_pct,
            self.cfg.max_drawdown_pct,
            self._ks_mtm_debounce_ticks,
            "on" if self.cfg.ks_debounce_fact_drawdown else "off",
        )
        await self._sleep_cancelable(10.0)
        while not self.stop_event.is_set():
            try:
                await self._check_manual_resume_reanchor(source="kill_switch_loop")
                snap = await self.compute_portfolio_snapshot(update_watermarks=True)
                await self._evaluate_kill_switch_snapshot(snap)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Ошибка в kill_switch_loop: %s", exc)
            await self._sleep_cancelable(self.cfg.kill_switch_check_interval_sec)

    # ------------------------------------------------------------------
    # Loop 3b: Periodic On-Chain & Data API Reconciliation (P1-2 + P0-2)
    # ------------------------------------------------------------------
    async def reconcile_onchain_loop(self) -> None:
        logger.info(
            "Запущена фоновая сверка on-chain/CLOB (интервал %.0f сек, порог дрейфа max($%.2f, %.1f%%))",
            self.cfg.reconcile_interval_sec,
            self.cfg.reconcile_cash_drift_min_usd,
            self.cfg.reconcile_cash_drift_pct * 100.0,
        )
        # First pass runs shortly after startup so drift/ghosts are detected immediately
        await self._sleep_cancelable(20.0)
        while not self.stop_event.is_set():
            sleep_sec = float(self.cfg.reconcile_interval_sec)
            try:
                res = await self.reconcile_onchain_state()
                if isinstance(res, dict) and res.get("pending_positive_drift"):
                    sleep_sec = min(sleep_sec, float(getattr(self, "_reconcile_pos_drift_recheck_sec", 90.0)))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Ошибка в reconcile_onchain_loop: %s", exc)
            await self._sleep_cancelable(sleep_sec)

    async def _reconcile_pending_orders(
        self,
        onchain_active_by_tok: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Inspect unresolved `pending_orders` via CLOB get_order/cancel/open_orders & on-chain state."""
        unresolved_alerts: list[dict[str, Any]] = []
        pending_rows = await self.db.get_pending_orders(
            self.cfg.bot_id, statuses=("PENDING_RECONCILE", "COMMIT_FAILED")
        )
        if not pending_rows or self.executor is None:
            return unresolved_alerts

        open_orders = await self.executor.get_open_orders()
        open_order_ids = {
            str(o.get("id") or o.get("orderID") or o.get("order_id") or "")
            for o in open_orders
            if isinstance(o, dict)
        }

        for row in pending_rows:
            pid = int(row["id"])
            st = str(row.get("status") or "")
            oid = str(row.get("order_id") or "").strip()
            tok = str(row.get("token_id") or "").strip()
            side = str(row.get("side") or "").upper()

            if st == "COMMIT_FAILED":
                unresolved_alerts.append(row)
                continue

            if oid:
                if oid in open_order_ids:
                    await self.executor.cancel_order(oid)
                recon = await self.executor.reconcile_fill(oid)
                if recon.ok and recon.filled_shares > 0.0:
                    await self.db.update_pending_order(
                        pid,
                        status="COMMIT_FAILED",
                        order_id=oid,
                        filled_shares=recon.filled_shares,
                        filled_usd=recon.filled_usd,
                        note=f"reconcile_found_uncommitted_fill ({recon.filled_shares:.4f}sh)",
                    )
                    unresolved_alerts.append({**row, "status": "COMMIT_FAILED", "filled_shares": recon.filled_shares})
                    continue
                if recon.ok and recon.filled_shares <= 0.0 and oid not in open_order_ids:
                    await self.db.update_pending_order(
                        pid,
                        status="CLOSED_UNFILLED",
                        order_id=oid,
                        note=f"reconciled_zero_fill (status={recon.status})",
                    )
                    continue

            # No order_id (e.g. network timeout during POST /order): cross-check open orders & on-chain position
            tok_open_on_clob = any(
                isinstance(o, dict) and str(o.get("asset_id") or o.get("token_id") or "") == tok
                for o in open_orders
            )
            if tok_open_on_clob:
                for o in open_orders:
                    if isinstance(o, dict) and str(o.get("asset_id") or o.get("token_id") or "") == tok:
                        found_oid = str(o.get("id") or o.get("orderID") or o.get("order_id") or "")
                        if found_oid:
                            await self.executor.cancel_order(found_oid)
                continue

            if side == "BUY" and tok in onchain_active_by_tok:
                # Token exists on-chain; check whether DB already tracks it
                db_open = await self.db.get_open_positions(self.cfg.bot_id)
                if not any(p.token_id == tok for p in db_open):
                    unresolved_alerts.append(row)
                else:
                    await self.db.update_pending_order(
                        pid,
                        status="COMMITTED",
                        note="reconciled_present_in_db",
                    )
            else:
                await self.db.update_pending_order(
                    pid,
                    status="CLOSED_UNFILLED",
                    note="reconciled_absent_onchain_and_open_orders",
                )
        return unresolved_alerts

    async def reconcile_onchain_state(
        self,
        *,
        allow_resolve_catchup: bool = True,
    ) -> dict[str, Any]:
        """Compare live CLOB pUSD + Data API `/v2/positions` against `live_copy.db` (P1-2 + P0-2).

        Triggers `CRITICAL` + `kill_switch: reconcile_drift` on:
        - Any ghost on-chain position (`current_size >= 0.01`, `redeemable=False`) absent in DB `OPEN`.
        - Cash drift `|(pUSD + redeemable_usd) - DB cash| > max($1.00, 1% of equity)`.
        - Any unresolved `COMMIT_FAILED` live fill in `pending_orders`.
        """
        if not self._is_micro_live or self.executor is None:
            return {"ok": True, "skipped": True, "reason": "not_micro_live"}

        if self._in_flight_txs or self._critical_order_tasks:
            return {"ok": True, "skipped": True, "reason": "in_flight_orders"}

        funder = (
            self.executor.credentials.funder_address or self.executor.credentials.wallet_address
        ).strip().lower()
        if not funder:
            return {"ok": False, "skipped": True, "reason": "missing_funder_address"}

        dust_floor = max(float(getattr(self.cfg, "reconcile_dust_shares", 0.01) or 0.01), 0.01)

        async def _fetch_snapshot() -> tuple[float | None, list[dict[str, Any]], BotState | None, list[Position]]:
            pusd = await self._get_live_usdc_balance(force=True, exact=True)
            onchain_rows, _ = await self.api.get_user_positions(
                user=funder,
                status="OPEN",
                limit=100,
            )
            async with self._trade_lock:
                st = await self.db.get_bot_state(self.cfg.bot_id)
                db_open = await self.db.get_open_positions(self.cfg.bot_id)
            return pusd, onchain_rows, st, db_open

        clob_pusd, onchain_rows, state, db_open = await _fetch_snapshot()
        if state is None or clob_pusd is None:
            logger.warning(
                "reconcile_onchain_state пропущена: state=%s clob_pusd=%s",
                state is not None,
                clob_pusd,
            )
            return {"ok": False, "skipped": True, "reason": "missing_balance_or_state"}

        # Abort check if a trade entered flight during network I/O
        if self._in_flight_txs or self._critical_order_tasks:
            return {"ok": True, "skipped": True, "reason": "in_flight_orders_during_fetch"}

        def _partition_onchain(
            rows: list[dict[str, Any]],
            db_open_tokens: set[str],
        ) -> tuple[dict[str, dict[str, Any]], set[str], float, list[dict[str, Any]]]:
            active: dict[str, dict[str, Any]] = {}
            redeemable_toks: set[str] = set()
            redeemable_counted_rows: list[dict[str, Any]] = []
            redeem_val = 0.0
            for p in rows:
                if not isinstance(p, dict):
                    continue
                tok = str(p.get("token_id") or p.get("asset") or p.get("asset_id") or "").strip()
                sz = float(p.get("current_size") or 0.0)
                is_red = bool(p.get("redeemable", False)) or str(p.get("status") or "").upper() == "REDEEMABLE"
                if is_red:
                    if tok:
                        redeemable_toks.add(tok)
                    # Only count unredeemed winning value as cash-equivalent if DB already closed & credited it.
                    # If the position is still OPEN in DB, neither pUSD nor DB_cash includes its payout yet.
                    if tok not in db_open_tokens:
                        val = float(p.get("current_value") or 0.0)
                        if val > 0.0:
                            redeem_val += val
                            redeemable_counted_rows.append(p)
                    continue
                if tok and sz >= dust_floor:
                    active[tok] = p
            return active, redeemable_toks, round(redeem_val, 6), redeemable_counted_rows

        def _recompute_metrics(
            pusd_val: float,
            rows: list[dict[str, Any]],
            st: BotState,
            open_rows: list[Position],
        ) -> tuple[
            dict[str, Position],
            dict[str, dict[str, Any]],
            set[str],
            float,
            list[dict[str, Any]],
            list[Position],
            list[Position],
            float,
            float,
        ]:
            by_tok = {p.token_id: p for p in open_rows}
            active_map, red_toks, red_usd, red_counted_rows = _partition_onchain(rows, set(by_tok.keys()))
            missing = [p for p in open_rows if p.token_id not in active_map and p.shares >= dust_floor]
            vanished = [p for p in missing if p.token_id not in red_toks]
            open_cost = sum(p.cost_usd for p in open_rows)
            eq_est = max(st.cash_usd + open_cost, pusd_val)
            d_limit = max(
                float(self.cfg.reconcile_cash_drift_min_usd),
                eq_est * float(self.cfg.reconcile_cash_drift_pct),
            )
            r_drift = (pusd_val + red_usd) - st.cash_usd
            return by_tok, active_map, red_toks, red_usd, red_counted_rows, missing, vanished, d_limit, r_drift

        (
            db_by_tok,
            onchain_active,
            _redeemable_toks,
            redeemable_usd,
            redeemable_counted_rows,
            missing_onchain,
            vanished_onchain,
            drift_limit,
            raw_drift,
        ) = _recompute_metrics(clob_pusd, onchain_rows, state, db_open)

        redeem_resolved_count = 0
        self._last_redeem_manual_sell_detected = False
        self._last_redeem_anomalous_detected = False

        # If a market just resolved & auto-redeemed before resolution_loop caught it, run catch-up!
        if allow_resolve_catchup and (missing_onchain or abs(raw_drift) > drift_limit):
            resolved_now = await self.check_resolutions_once(check_onchain_redeems=False)
            if resolved_now > 0:
                clob_pusd, onchain_rows, state, db_open = await _fetch_snapshot()
                if state is None or clob_pusd is None:
                    return {"ok": False, "skipped": True, "reason": "post_resolve_fetch_failed"}
                if self._in_flight_txs or self._critical_order_tasks:
                    return {"ok": True, "skipped": True, "reason": "in_flight_orders_during_resolve_fetch"}
                (
                    db_by_tok,
                    onchain_active,
                    _redeemable_toks,
                    redeemable_usd,
                    redeemable_counted_rows,
                    missing_onchain,
                    vanished_onchain,
                    drift_limit,
                    raw_drift,
                ) = _recompute_metrics(clob_pusd, onchain_rows, state, db_open)

            # AutoRedeem race guard: CLOB/Gamma can lag on-chain AutoRedeem by 1-4 min.
            # Before declaring reconcile_drift, if pUSD > DB cash (or DB OPEN positions vanished
            # completely from /v2/positions), verify confirmed on-chain type='REDEEM' events in
            # Data API /v2/activity, close matching positions as RESOLVE, and recompute drift.
            if missing_onchain and (
                clob_pusd > state.cash_usd + 1e-4 or raw_drift > drift_limit or vanished_onchain
            ):
                redeemed_now = await self._resolve_from_onchain_redeems(
                    missing_onchain,
                    funder=funder,
                )
                if redeemed_now > 0:
                    redeem_resolved_count = redeemed_now
                    clob_pusd, onchain_rows, state, db_open = await _fetch_snapshot()
                    if state is None or clob_pusd is None:
                        return {"ok": False, "skipped": True, "reason": "post_redeem_fetch_failed"}
                    if self._in_flight_txs or self._critical_order_tasks:
                        return {"ok": True, "skipped": True, "reason": "in_flight_orders_during_redeem_fetch"}
                    (
                        db_by_tok,
                        onchain_active,
                        _redeemable_toks,
                        redeemable_usd,
                        redeemable_counted_rows,
                        missing_onchain,
                        vanished_onchain,
                        drift_limit,
                        raw_drift,
                    ) = _recompute_metrics(clob_pusd, onchain_rows, state, db_open)

        # Reconcile pending_orders journal
        unresolved_pending = await self._reconcile_pending_orders(onchain_active)

        # Detect ghost on-chain positions (active on-chain >= 0.01 share, redeemable=False, NOT in DB OPEN)
        ghost_positions: list[dict[str, Any]] = []
        min_sellable_sh = float(self.cfg.min_sell_shares or 5.0)
        for tok, p in onchain_active.items():
            if tok not in db_by_tok:
                cur_sz = float(p.get("current_size") or 0.0)
                if cur_sz < min_sellable_sh:
                    # Exclude verified unsellable sub-min_order_size dust left after a completed SELL
                    cur_dust = await self.db.conn.execute(
                        """
                        SELECT 1 FROM trades_log
                         WHERE bot_id = ? AND action = 'SELL' AND token_id = ?
                           AND note LIKE '%dust_closed_rem=%'
                         LIMIT 1
                        """,
                        (self.cfg.bot_id, tok),
                    )
                    if await cur_dust.fetchone() is not None:
                        continue
                ghost_positions.append(
                    {
                        "token_id": tok,
                        "title": str(p.get("title") or "")[:50],
                        "outcome": str(p.get("outcome") or ""),
                        "current_size": cur_sz,
                        "current_value": float(p.get("current_value") or 0.0),
                    }
                )

        acct = await self.db.check_accounting_invariant(self.cfg.bot_id)
        accounting_ok = bool(acct.get("accounting_ok", True))
        cash_drift_exceeded = abs(raw_drift) > drift_limit + 1e-9

        problems: list[str] = []
        if ghost_positions:
            g_desc = ", ".join(
                f"{g['title'][:28]}[{g['outcome']}]={g['current_size']:.2f}sh" for g in ghost_positions[:3]
            )
            problems.append(f"ghost_positions={len(ghost_positions)} ({g_desc})")
        if cash_drift_exceeded:
            problems.append(
                f"cash_drift={raw_drift:+.2f}$ (pUSD=${clob_pusd:.2f}+red=${redeemable_usd:.2f} vs "
                f"DB=${state.cash_usd:.2f}, limit=${drift_limit:.2f})"
            )
        if unresolved_pending:
            problems.append(f"unresolved_pending_orders={len(unresolved_pending)}")
        if not accounting_ok:
            problems.append(f"accounting_invariant_failed (diff={float(acct.get('diff_usd') or 0.0):+.4f}$)")

        missing_shares_max_payout = round(sum(float(p.shares) for p in missing_onchain), 6)
        pos_drift_tol = float(getattr(self, "_reconcile_pos_drift_tol_usd", 0.50))
        debounce_ticks = max(1, int(getattr(self, "_reconcile_pos_drift_debounce_ticks", 2)))

        # Incident 2026-12-26 fix: extend explainable positive drift coverage beyond `missing_onchain`
        # to cover `redeemable > 0` races:
        #   (a) DB OPEN positions matching counted redeemable rows (by token_id or condition_id), AND
        #   (b) DB positions JUST resolved via RESOLVE within the recent window whose stale
        #       `redeemable=True` entry still lingers in Data API `/v2/positions` right after AutoRedeem
        #       already credited `pUSD` (avoiding Tick-1 false Kill-Switch from double-counting `pUSD + red`).
        open_explainable_by_id: dict[int, Position] = {p.id: p for p in missing_onchain}
        redeemable_open_matched_count = 0
        stale_redeemable_closed_cap_usd = 0.0
        stale_redeemable_closed_count = 0

        if cash_drift_exceeded and raw_drift > 0.0 and redeemable_usd > 0.0 and redeemable_counted_rows:
            red_tok_vals: dict[str, float] = {}
            red_cid_vals: dict[str, float] = {}
            for r in redeemable_counted_rows:
                val = float(r.get("current_value") or 0.0)
                if val <= 0.0:
                    continue
                rtok = str(r.get("token_id") or r.get("asset") or r.get("asset_id") or "").strip()
                rcid = str(r.get("condition_id") or r.get("conditionId") or "").strip().lower()
                if rtok:
                    red_tok_vals[rtok] = red_tok_vals.get(rtok, 0.0) + val
                if rcid:
                    red_cid_vals[rcid] = red_cid_vals.get(rcid, 0.0) + val

            # (a) Match OPEN DB positions corresponding to counted `redeemable > 0` rows
            for p in db_open:
                if p.shares < dust_floor or p.id in open_explainable_by_id:
                    continue
                p_cid = (p.condition_id or "").strip().lower()
                if (p.token_id and p.token_id in red_tok_vals) or (p_cid and p_cid in red_cid_vals):
                    open_explainable_by_id[p.id] = p
                    redeemable_open_matched_count += 1

            # (b) Match recently RESOLVE-closed DB positions whose stale `redeemable=True` row
            #     still sits in `/v2/positions` cache while AutoRedeem already paid into `pUSD`
            if red_tok_vals or red_cid_vals:
                now_epoch = time.time()
                recent_win_sec = max(
                    60.0, float(getattr(self, "_reconcile_recent_resolve_window_sec", 900.0))
                )
                clauses: list[str] = []
                params: list[Any] = [self.cfg.bot_id]
                if red_tok_vals:
                    placeholders = ",".join("?" for _ in red_tok_vals)
                    clauses.append(f"token_id IN ({placeholders})")
                    params.extend(red_tok_vals.keys())
                if red_cid_vals:
                    placeholders = ",".join("?" for _ in red_cid_vals)
                    clauses.append(f"LOWER(condition_id) IN ({placeholders})")
                    params.extend(red_cid_vals.keys())
                cur_recent = await self.db.conn.execute(
                    f"""
                    SELECT id, token_id, condition_id, shares, closed_at
                      FROM positions
                     WHERE bot_id = ?
                       AND status = 'CLOSED'
                       AND closed_at IS NOT NULL
                       AND ({' OR '.join(clauses)})
                     ORDER BY id DESC
                    """,
                    tuple(params),
                )
                recent_rows = await cur_recent.fetchall()
                seen_closed_ids: set[int] = set()
                for row in recent_rows:
                    cid_id = int(row["id"])
                    if cid_id in seen_closed_ids:
                        continue
                    closed_ts = _parse_utc_epoch(row["closed_at"])
                    if closed_ts is None or (now_epoch - closed_ts) > recent_win_sec or (closed_ts - now_epoch) > 60.0:
                        continue
                    rtok = str(row["token_id"] or "").strip()
                    rcid = str(row["condition_id"] or "").strip().lower()
                    c_shares = float(row["shares"] or 0.0)
                    if c_shares < dust_floor:
                        continue
                    # Confirm position was closed by RESOLVE (never an external manual SELL!)
                    cur_res = await self.db.conn.execute(
                        """
                        SELECT timestamp
                          FROM trades_log
                         WHERE bot_id = ?
                           AND action = 'RESOLVE'
                           AND token_id = ?
                         ORDER BY id DESC
                         LIMIT 1
                        """,
                        (self.cfg.bot_id, rtok),
                    )
                    res_row = await cur_res.fetchone()
                    if res_row is None:
                        continue
                    res_ts = _parse_utc_epoch(res_row["timestamp"])
                    if res_ts is None or (now_epoch - res_ts) > recent_win_sec:
                        continue
                    matched_red_val = red_tok_vals.get(rtok, 0.0)
                    if matched_red_val <= 0.0 and rcid:
                        matched_red_val = red_cid_vals.get(rcid, 0.0)
                    if matched_red_val <= 0.0:
                        continue
                    seen_closed_ids.add(cid_id)
                    stale_redeemable_closed_cap_usd += min(c_shares, matched_red_val)
                    stale_redeemable_closed_count += 1
                stale_redeemable_closed_cap_usd = round(stale_redeemable_closed_cap_usd, 6)

        open_explainable_shares = round(sum(float(p.shares) for p in open_explainable_by_id.values()), 6)
        explainable_shares_max_payout = round(open_explainable_shares + stale_redeemable_closed_cap_usd, 6)
        explainable_position_count = len(open_explainable_by_id) + stale_redeemable_closed_count

        # Guard: a recently CLOSED position can only explain stale `redeemable_usd`, never excess `clob_pusd > DB_cash`
        pusd_excess_usd = max(0.0, clob_pusd - state.cash_usd)
        pusd_excess_explained = (pusd_excess_usd <= drift_limit + 1e-9) or (
            len(open_explainable_by_id) > 0
            and pusd_excess_usd <= open_explainable_shares + pos_drift_tol + 1e-9
        )

        explainable_positive_drift = (
            cash_drift_exceeded
            and raw_drift > 0.0
            and explainable_position_count > 0
            and raw_drift <= explainable_shares_max_payout + pos_drift_tol + 1e-9
            and pusd_excess_explained
            and not ghost_positions
            and not unresolved_pending
            and accounting_ok
            and not self._last_redeem_manual_sell_detected
            and not self._last_redeem_anomalous_detected
        )

        result = {
            "ok": not problems,
            "clob_pusd": clob_pusd,
            "redeemable_usd": redeemable_usd,
            "db_cash_usd": state.cash_usd,
            "cash_drift_usd": round(raw_drift, 6),
            "drift_limit_usd": round(drift_limit, 4),
            "onchain_open_count": len(onchain_active),
            "db_open_count": len(db_open),
            "missing_onchain_count": len(missing_onchain),
            "missing_shares_max_payout_usd": missing_shares_max_payout,
            "redeemable_open_matched_count": redeemable_open_matched_count,
            "stale_redeemable_closed_count": stale_redeemable_closed_count,
            "explainable_shares_max_payout_usd": explainable_shares_max_payout,
            "ghost_positions": ghost_positions,
            "unresolved_pending": len(unresolved_pending),
            "redeem_resolved_count": redeem_resolved_count,
            "accounting": acct,
            "problems": problems,
            "pending_positive_drift": False,
            "positive_drift_ticks": self._reconcile_pos_drift_ticks,
        }

        if problems:
            detail = "; ".join(problems)
            # 2-tick anti-debounce strictly for explainable positive AutoRedeem / redeemable drift:
            # Polymarket on-chain AutoRedeem can credit pUSD (or leave stale redeemable>0) 60-90s
            # around CLOB winner / Data API /v2/positions sync.
            # Negative drift, unexplained surplus, ghosts, manual SELL, or accounting mismatch ALWAYS trip immediately!
            if explainable_positive_drift and state.is_active:
                self._reconcile_pos_drift_ticks += 1
                result["positive_drift_ticks"] = self._reconcile_pos_drift_ticks
                if self._reconcile_pos_drift_ticks < debounce_ticks:
                    result["pending_positive_drift"] = True
                    recheck_sec = min(
                        float(self.cfg.reconcile_interval_sec),
                        float(getattr(self, "_reconcile_pos_drift_recheck_sec", 90.0)),
                    )
                    logger.warning(
                        "RECONCILE_POSITIVE_DRIFT_PENDING_RESOLVE [%s]: тик %d/%d — %s | "
                        "missing_onchain=%d red_open=%d stale_red_closed=%d (max_payout=$%.2f) "
                        "onchain_open=%d db_open=%d ghosts=0 accounting_ok=True "
                        "(ждём повторную сверку через %.0fs до подтверждения AutoRedeem/clob_winner)",
                        self.cfg.bot_id,
                        self._reconcile_pos_drift_ticks,
                        debounce_ticks,
                        detail,
                        len(missing_onchain),
                        redeemable_open_matched_count,
                        stale_redeemable_closed_count,
                        explainable_shares_max_payout,
                        len(onchain_active),
                        len(db_open),
                        recheck_sec,
                    )
                    return result
                self._reconcile_pos_drift_ticks = 0
            else:
                self._reconcile_pos_drift_ticks = 0

            logger.critical(
                "RECONCILE_DRIFT [%s]: %s | onchain_open=%d db_open=%d accounting_ok=%s (diff=%+.4f$)",
                self.cfg.bot_id,
                detail,
                len(onchain_active),
                len(db_open),
                accounting_ok,
                float(acct.get("diff_usd") or 0.0),
            )
            if state.is_active:
                await self._trigger_kill_switch(f"kill_switch: reconcile_drift ({detail})")
            return result

        if self._reconcile_pos_drift_ticks > 0:
            self._reconcile_pos_drift_ticks = 0
            result["positive_drift_ticks"] = 0

        logger.info(
            "RECONCILE_OK [%s]: pUSD=$%.2f + redeemable=$%.2f vs DB_cash=$%.2f (delta=%+.4f$, limit=$%.2f) | "
            "open_pos: onchain=%d db=%d (ghosts=0) | accounting_ok=%s (diff=%+.4f$)",
            self.cfg.bot_id,
            clob_pusd,
            redeemable_usd,
            state.cash_usd,
            raw_drift,
            drift_limit,
            len(onchain_active),
            len(db_open),
            accounting_ok,
            float(acct.get("diff_usd") or 0.0),
        )
        return result

    # ------------------------------------------------------------------
    # Loop 4: Daily 22:00 Summary Report
    # ------------------------------------------------------------------
    async def daily_report_loop(self) -> None:
        logger.info(
            "Запланирована ежедневная сводка в %02d:%02d (%s)",
            self.cfg.daily_report_hour,
            self.cfg.daily_report_minute,
            self.cfg.timezone,
        )
        while not self.stop_event.is_set():
            now_local = datetime.now(self.tz)
            target = now_local.replace(
                hour=self.cfg.daily_report_hour,
                minute=self.cfg.daily_report_minute,
                second=0,
                microsecond=0,
            )
            if target <= now_local:
                target += timedelta(days=1)
            wait_sec = max(1.0, (target - now_local).total_seconds())
            await self._sleep_cancelable(wait_sec)
            if self.stop_event.is_set():
                break
            try:
                msg = await self.build_daily_summary()
                await self.tg.send_message(msg)
                logger.info("Ежедневная сводка отправлена в Telegram.")
            except Exception as exc:
                logger.error("Ошибка отправки ежедневной сводки: %s", exc)
            # Avoid double firing within the same second
            await self._sleep_cancelable(5.0)

    async def build_daily_summary(self) -> str:
        snap = await self.compute_portfolio_snapshot(update_watermarks=True)
        since_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stats_24h = await self.db.get_stats(self.cfg.bot_id, since_iso=since_24h)
        local_date = datetime.now(self.tz).strftime("%Y-%m-%d %H:%M")

        status_str = "🟢 Работает" if snap.state.is_active else f"⏸ Пауза ({esc(snap.state.pause_reason)})"
        avg_slip = stats_24h["avg_buy_slippage_pct"]
        slip_str = f"{avg_slip:+.2f}%" if avg_slip is not None else "—"

        return (
            f"📊 <b>Ежедневная сводка ({esc(local_date)} {esc(self.cfg.timezone)})</b>\n"
            f"<b>Бот:</b> <code>{esc(self.cfg.bot_id)}</code> | {status_str}\n\n"
            f"💵 <b>Свободный кэш:</b> ${snap.state.cash_usd:,.2f}\n"
            f"📦 <b>Открытые позиции ({len(snap.valuations)}):</b> ${snap.open_value_usd:,.2f} "
            f"(вложено: ${snap.open_cost_usd:,.2f})\n"
            f"🏦 <b>Общая Equity:</b> <b>${snap.equity_usd:,.2f}</b>\n\n"
            f"📈 <b>Дневной PnL:</b> <b>{snap.daily_pnl_usd:+.2f}$ ({snap.daily_pnl_pct:+.2f}%)</b>\n"
            f"🏆 <b>Общий PnL:</b> <b>{snap.total_pnl_usd:+.2f}$ ({snap.total_pnl_pct:+.2f}%)</b>\n"
            f"📉 <b>Просадка от пика (${snap.state.peak_equity_usd:,.2f}):</b> -{snap.drawdown_pct:.2f}% "
            f"(-${snap.drawdown_usd:,.2f})\n\n"
            f"<b>Активность за 24ч:</b>\n"
            f"• Открыто сделок (BUY): <b>{stats_24h['buys']}</b> (ср. slippage: {slip_str})\n"
            f"• Закрыто (SELL / RESOLVE): <b>{stats_24h['sells']}</b> / <b>{stats_24h['resolves']}</b>\n"
            f"• Пропущено из-за проскальзывания (SKIP_SLIPPAGE): <b>{stats_24h['skip_slippage']}</b>\n"
            f"• Пропущено по горизонту >{self.cfg.max_days_to_resolution:g}д (SKIP_HORIZON): <b>{stats_24h.get('skip_horizon', 0)}</b>\n"
            f"• Пропущено встречных ставок (SKIP_OPPOSITE_SIDE): <b>{stats_24h.get('skip_opposite_side', 0)}</b>\n"
            f"• Встречная ставка бота (SKIP_CROSS_BOT_OPPOSITE): <b>{stats_24h.get('skip_cross_bot_opposite', 0)}</b>\n"
            f"• Лимит позиций кита (SKIP_WHALE_CAP): <b>{stats_24h.get('skip_whale_cap', 0)}</b>\n"
            f"• Лимит на рынок (SKIP_MARKET_CAP): <b>{stats_24h.get('skip_market_cap', 0)}</b>\n"
            f"• Анти-дубль сплит-филлов (SKIP_DEDUP_COOLDOWN): <b>{stats_24h.get('skip_dedup_cooldown', 0)}</b>\n"
            f"• Отсеяно фильтрами (SKIP_FILTER): <b>{stats_24h['skip_filter']}</b>"
        )

    # ------------------------------------------------------------------
    # Telegram Command Handlers
    # ------------------------------------------------------------------
    async def cmd_help(self, _args: str) -> str:
        return (
            "🤖 <b>Команды управления симулятором</b>\n\n"
            "/status — баланс, equity, PnL, статус бота\n"
            "/positions — список открытых виртуальных позиций\n"
            "/stats — статистика сделок, винрейт, slippage\n"
            "/pause — поставить копирование на паузу\n"
            "/resume — возобновить работу бота"
        )

    async def cmd_status(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(update_watermarks=True)
        wallets = await self.db.get_active_wallets()
        status_str = "🟢 Работает" if snap.state.is_active else f"⏸ Пауза ({esc(snap.state.pause_reason)})"
        return (
            f"📌 <b>Статус бота</b> (<code>{esc(self.cfg.bot_id)}</code>)\n"
            f"<b>Режим:</b> Paper Mode | {status_str}\n"
            f"<b>Кошельков в трекинге:</b> {len(wallets)}\n\n"
            f"💵 <b>Свободный кэш:</b> ${snap.state.cash_usd:,.2f}\n"
            f"📦 <b>Открытые позиции ({len(snap.valuations)}):</b> ${snap.open_value_usd:,.2f} "
            f"(нереализ. PnL: {snap.unrealized_pnl_usd:+.2f}$)\n"
            f"🏦 <b>Equity:</b> <b>${snap.equity_usd:,.2f}</b> (старт: ${snap.state.initial_balance_usd:,.2f})\n\n"
            f"📈 <b>Дневной PnL:</b> {snap.daily_pnl_usd:+.2f}$ ({snap.daily_pnl_pct:+.2f}%)\n"
            f"🏆 <b>Общий PnL:</b> {snap.total_pnl_usd:+.2f}$ ({snap.total_pnl_pct:+.2f}%)\n"
            f"📉 <b>Пик / Просадка:</b> ${snap.state.peak_equity_usd:,.2f} / -{snap.drawdown_pct:.2f}%"
        )

    async def cmd_positions(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(update_watermarks=False)
        if not snap.valuations:
            return "📦 Открытых виртуальных позиций сейчас нет."

        lines = [
            f"📦 <b>Открытые позиции ({len(snap.valuations)})</b> — "
            f"вложено ${snap.open_cost_usd:,.2f} | оценка ${snap.open_value_usd:,.2f}:\n"
        ]
        total_cost = 0.0
        total_shares = 0.0
        for idx, v in enumerate(snap.valuations, start=1):
            p = v.position
            total_cost += p.cost_usd
            total_shares += p.shares
            pnl_pct = (v.unrealized_pnl_usd / p.cost_usd * 100.0) if p.cost_usd > 0 else 0.0
            src_note = "" if v.price_source == "best_bid" else f" [{v.price_source}]"
            win_line = format_position_win_potential_line(shares=p.shares, cost_usd=p.cost_usd)
            lines.append(
                f"{idx}. <b>{esc(p.market_question[:75])}</b>\n"
                f"   Исход: <b>{esc(p.outcome)}</b> | Кит: {esc(self._wallet_label(p.source_wallet))}\n"
                f"   Акций: {p.shares:.2f} | Вход: ${p.avg_entry_price:.4f} → Bid: ${v.mark_price:.4f}{src_note}\n"
                f"   Цена поз.: ${v.mark_value_usd:.2f} (влож. ${p.cost_usd:.2f}) | "
                f"PnL: <b>{v.unrealized_pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)</b>\n"
                f"   {win_line}"
            )
        lines.append(f"\n{format_positions_portfolio_summary(total_cost_usd=total_cost, total_shares=total_shares)}")
        return "\n".join(lines)

    async def cmd_stats(self, _args: str) -> str:
        st = await self.db.get_stats(self.cfg.bot_id)
        wallet_stats = await self.db.get_wallet_stats(self.cfg.bot_id)
        snap = await self.compute_portfolio_snapshot(update_watermarks=False)

        # Aggregate live unrealized PnL & open position counts per source wallet
        unrealized_by_wallet: dict[str, float] = {}
        open_cnt_by_wallet: dict[str, int] = {}
        for v in snap.valuations:
            w_addr = v.position.source_wallet.lower()
            unrealized_by_wallet[w_addr] = unrealized_by_wallet.get(w_addr, 0.0) + v.unrealized_pnl_usd
            open_cnt_by_wallet[w_addr] = open_cnt_by_wallet.get(w_addr, 0) + 1

        avg_buy_slip = (
            f"{st['avg_buy_slippage_pct']:+.2f}%" if st["avg_buy_slippage_pct"] is not None else "—"
        )
        avg_skip_slip = (
            f"{st['avg_skip_slippage_pct']:+.2f}%" if st["avg_skip_slippage_pct"] is not None else "—"
        )

        lines = [
            f"📈 <b>Статистика симуляции</b> (<code>{esc(self.cfg.bot_id)}</code>)\n",
            f"• Исполнено BUY: <b>{st['buys']}</b>",
            f"• Закрыто SELL / RESOLVE: <b>{st['sells']}</b> / <b>{st['resolves']}</b>",
            f"• Победы / Убытки: <b>{st['wins']}</b> / <b>{st['losses']}</b> "
            f"(Винрейт: <b>{st['win_rate_pct']:.1f}%</b>)",
            f"• Реализованный PnL: <b>{st['realized_pnl_usd']:+.2f}$</b> "
            f"| Нереализ.: <b>{snap.unrealized_pnl_usd:+.2f}$</b>",
            f"• Комиссии симуляции (1.25%): ${st['total_fees_usd']:.2f}",
            f"• Пропущено SKIP_SLIPPAGE: <b>{st['skip_slippage']}</b> (ср. slip: {avg_skip_slip})",
            f"• Пропущено SKIP_HORIZON (>{self.cfg.max_days_to_resolution:g}д): <b>{st.get('skip_horizon', 0)}</b>",
            f"• Пропущено встречных ставок (SKIP_OPPOSITE_SIDE): <b>{st.get('skip_opposite_side', 0)}</b>",
            f"• Встречная ставка бота (SKIP_CROSS_BOT_OPPOSITE): <b>{st.get('skip_cross_bot_opposite', 0)}</b>",
            f"• Лимит позиций кита (SKIP_WHALE_CAP): <b>{st.get('skip_whale_cap', 0)}</b>",
            f"• Лимит на рынок (SKIP_MARKET_CAP): <b>{st.get('skip_market_cap', 0)}</b>",
            f"• Анти-дубль сплит-филлов (SKIP_DEDUP_COOLDOWN): <b>{st.get('skip_dedup_cooldown', 0)}</b>",
            f"• Пропущено SKIP_FILTER: <b>{st['skip_filter']}</b>",
            f"• Средний slippage по исполненным BUY: <b>{avg_buy_slip}</b>",
        ]

        if wallet_stats:
            # Sort by total PnL (realized + unrealized) descending so leaders & laggards are obvious
            enriched = []
            for ws in wallet_stats:
                addr = ws["address"]
                unreal = unrealized_by_wallet.get(addr, 0.0)
                open_cnt = open_cnt_by_wallet.get(addr, 0)
                total_w_pnl = ws["realized_pnl_usd"] + unreal
                enriched.append((total_w_pnl, unreal, open_cnt, ws))
            enriched.sort(key=lambda item: (item[0], item[3]["buys"]), reverse=True)

            lines.append("\n👥 <b>Разбивка по кошелькам (PnL и SKIP_SLIPPAGE):</b>")
            for idx, (total_w_pnl, unreal, open_cnt, ws) in enumerate(enriched, start=1):
                w_slip = (
                    f"{ws['avg_buy_slippage_pct']:+.2f}%"
                    if ws["avg_buy_slippage_pct"] is not None
                    else "—"
                )
                badge = "🟢" if total_w_pnl > 0 else ("🔴" if total_w_pnl < 0 else "⚪️")
                lines.append(
                    f"{idx}. {badge} <b>{esc(ws['label'])}</b> (<code>{short_addr(ws['address'])}</code>)\n"
                    f"   PnL: <b>{total_w_pnl:+.2f}$</b> "
                    f"(реализ. {ws['realized_pnl_usd']:+.2f}$ | откр. {unreal:+.2f}$, поз.: {open_cnt})\n"
                    f"   BUY: {ws['buys']} | W/L: {ws['wins']}/{ws['losses']} | "
                    f"SKIP_SLIPPAGE: <b>{ws['skip_slippage']}</b> | ср. slip: {w_slip}"
                )

        return "\n".join(lines)

    async def cmd_pause(self, _args: str) -> str:
        await self.db.set_bot_active(
            self.cfg.bot_id,
            is_active=False,
            pause_reason="Manual pause via Telegram",
        )
        self._last_known_is_active = False
        self._last_known_pause_reason = "Manual pause via Telegram"
        logger.info("Бот поставлен на ручную паузу через Telegram.")
        return "⏸ Бот поставлен на паузу. Новые входы остановлены. Для запуска отправьте /resume"

    async def cmd_resume(self, _args: str) -> str:
        state = await self.db.get_bot_state(self.cfg.bot_id)
        prev_reason = (
            (state.pause_reason or state.last_pause_reason or self._last_known_pause_reason or "")
            if state
            else ""
        )

        _reanchored, snap, reset_note = await self._reanchor_hwm_on_manual_resume(
            prev_reason=prev_reason,
            source="telegram_cmd",
        )
        await self.db.set_bot_active(
            self.cfg.bot_id,
            is_active=True,
            pause_reason=None,
            clear_last_pause_reason=True,
        )
        self._last_known_is_active = True
        self._last_known_pause_reason = None
        logger.info("Бот возобновлён через Telegram (prev_reason=%r).", prev_reason)
        return (
            f"🟢 Бот возобновлён! Текущая equity: <b>${snap.equity_usd:,.2f}</b>.\n"
            f"Метка времени кошельков обновлена на текущий момент (старые сделки за время паузы пропущены)."
            f"{reset_note}"
        )


# ----------------------------------------------------------------------
# Self-contained Live Dry-Run Verification (--dry-run)
# ----------------------------------------------------------------------
async def run_dry_run_test(cfg: BotConfig) -> None:
    """Verify live APIs (Geoblock, Data API v2, CLOB /book, Gamma /markets),
    VWAP & slippage simulation, and SQLite write/read/dedup invariants on a temporary DB.
    """
    print("=" * 78)
    print("POLYMARKET PAPER-MODE COPY-TRADER — LIVE DRY-RUN VERIFICATION")
    print("=" * 78)

    with tempfile.TemporaryDirectory(prefix="poly_sim_dryrun_") as tmpdir:
        tmp_db_path = Path(tmpdir) / "sim_bots_dryrun.db"
        db = SimDatabase(tmp_db_path)
        await db.connect()

        async with PolymarketClient(timeout=15.0, max_retries=2) as api:
            # 1. Geoblock
            geo = await api.check_geoblock()
            print(f"[1/6] Geoblock OK: blocked={geo['blocked']} ip={geo['ip']} country={geo['country']}/{geo['region']}")

            # 2. Data API v2 leaderboard + activity
            lb_items, _ = await api.get_leaderboard(time_period="month", limit=3)
            assert lb_items, "Leaderboard returned empty list"
            sample_wallet = str(lb_items[0]["user_id"]).lower()
            act_items, _ = await api.get_user_activity(user=sample_wallet, activity_type="TRADE", limit=5)
            print(
                f"[2/6] Data API v2 OK: top_wallet={sample_wallet} "
                f"(pnl=${lb_items[0]['pnl']:,.0f}, recent_trades={len(act_items)})"
            )

            # 3. Gamma active market + live CLOB orderbook VWAP BUY & SELL
            active_mkts = await api.get_active_markets(limit=5)
            chosen_market = None
            chosen_token = None
            chosen_outcome = None
            chosen_book = None
            for m in active_mkts:
                raw_tids = m.get("clobTokenIds")
                raw_outs = m.get("outcomes")
                import json as _json

                tids = _json.loads(raw_tids) if isinstance(raw_tids, str) else (raw_tids or [])
                outs = _json.loads(raw_outs) if isinstance(raw_outs, str) else (raw_outs or [])
                if not tids:
                    continue
                b = await api.get_orderbook(str(tids[0]))
                if b and b.get("asks") and b.get("bids"):
                    chosen_market = m
                    chosen_token = str(tids[0])
                    chosen_outcome = str(outs[0]) if outs else "Yes"
                    chosen_book = b
                    break

            assert chosen_market and chosen_token and chosen_book, "Could not fetch a live liquid orderbook"
            best_bid = get_best_bid(chosen_book)
            asks_sorted = sorted((float(x["price"]) for x in chosen_book["asks"]))
            best_ask = asks_sorted[0]
            print(
                f"[3/6] Live CLOB /book OK: '{chosen_market['question'][:55]}' [{chosen_outcome}] "
                f"best_bid=${best_bid:.4f}, best_ask=${best_ask:.4f} "
                f"(raw asks[0]={chosen_book['asks'][0]['price']} -> sorted best_ask={best_ask:.4f})"
            )

            # 4. Simulate BUY pass + BUY skip slippage + SELL
            # 4a. Normal BUY (whale entered at best_ask -> slippage ~0% -> PASS)
            buy_ok = simulate_buy_from_book(
                book=chosen_book,
                order_usd=cfg.trade_size_usd,
                wallet_price=best_ask,
                fee_rate=cfg.fee_rate,
                max_slippage_pct=cfg.max_slippage_pct,
                max_slippage_abs=cfg.max_slippage_abs,
            )
            assert buy_ok.ok and buy_ok.vwap_price is not None and buy_ok.slippage_pct is not None, (
                f"Expected BUY to pass: {buy_ok}"
            )

            # 4b. High-slippage BUY (whale entered 10 cents cheaper -> SKIP_SLIPPAGE)
            cheap_whale_px = max(0.05, best_ask - 0.10)
            buy_skip = simulate_buy_from_book(
                book=chosen_book,
                order_usd=cfg.trade_size_usd,
                wallet_price=cheap_whale_px,
                fee_rate=cfg.fee_rate,
                max_slippage_pct=cfg.max_slippage_pct,
                max_slippage_abs=cfg.max_slippage_abs,
            )
            assert not buy_skip.ok and "slippage_exceeded" in buy_skip.reason, f"Expected SKIP_SLIPPAGE: {buy_skip}"
            print(
                f"[4/6] Orderbook VWAP OK: PASS buy vwap=${buy_ok.vwap_price:.4f} "
                f"(slip={buy_ok.slippage_pct:+.2f}%, shares={buy_ok.shares:.2f}, fee=${buy_ok.fee_usd:.2f}); "
                f"REJECT buy vwap=${buy_skip.vwap_price:.4f} ({buy_skip.reason})"
            )

            # 5. Test SQLite writes, tx_hash dedup, SELL, and Gamma RESOLVE
            state = await db.ensure_bot_state(cfg.bot_id, cfg.initial_balance_usd, "2026-12-11")
            assert abs(state.cash_usd - cfg.initial_balance_usd) < 1e-6

            await db.upsert_wallet(sample_wallet, "dryrun_whale", True, int(time.time()))

            # Commit BUY
            committed, cash_after_buy = await db.commit_buy(
                bot_id=cfg.bot_id,
                source_wallet=sample_wallet,
                tx_hash="0xdryrun_buy_1",
                condition_id=str(chosen_market["conditionId"]),
                market_question=str(chosen_market["question"]),
                token_id=chosen_token,
                outcome=chosen_outcome,
                wallet_price=best_ask,
                sim_price=buy_ok.vwap_price,
                slippage_pct=buy_ok.slippage_pct,
                gross_usd=buy_ok.gross_usd,
                shares=buy_ok.shares,
                fee_usd=buy_ok.fee_usd,
                note="dry_run_buy",
            )
            assert committed and abs(cash_after_buy - (cfg.initial_balance_usd - cfg.trade_size_usd)) < 1e-6

            # Duplicate tx_hash MUST be rejected
            dup_committed, _ = await db.commit_buy(
                bot_id=cfg.bot_id,
                source_wallet=sample_wallet,
                tx_hash="0xdryrun_buy_1",
                condition_id=str(chosen_market["conditionId"]),
                market_question=str(chosen_market["question"]),
                token_id=chosen_token,
                outcome=chosen_outcome,
                wallet_price=best_ask,
                sim_price=buy_ok.vwap_price,
                slippage_pct=buy_ok.slippage_pct,
                gross_usd=buy_ok.gross_usd,
                shares=buy_ok.shares,
                fee_usd=buy_ok.fee_usd,
                note="dup_must_fail",
            )
            assert not dup_committed, "Duplicate tx_hash should have been blocked!"

            # Log SKIP_SLIPPAGE and SKIP_FILTER
            assert await db.record_skip(
                bot_id=cfg.bot_id,
                action="SKIP_SLIPPAGE",
                source_wallet=sample_wallet,
                tx_hash="0xdryrun_skip_slip",
                market_question=str(chosen_market["question"]),
                token_id=chosen_token,
                outcome=chosen_outcome,
                wallet_price=cheap_whale_px,
                sim_price=buy_skip.vwap_price,
                slippage_pct=buy_skip.slippage_pct,
                size_usd=cfg.trade_size_usd,
                note=buy_skip.reason,
            )
            assert await db.record_skip(
                bot_id=cfg.bot_id,
                action="SKIP_FILTER",
                source_wallet=sample_wallet,
                tx_hash="0xdryrun_skip_filter",
                market_question=str(chosen_market["question"]),
                token_id=chosen_token,
                outcome=chosen_outcome,
                wallet_price=0.95,
                sim_price=None,
                slippage_pct=None,
                size_usd=100.0,
                note="price_out_of_range",
            )

            # Partial SELL (50%)
            pos = await db.get_open_position_for_wallet_token(cfg.bot_id, sample_wallet, chosen_token)
            assert pos is not None
            sell_sim = simulate_sell_from_book(
                book=chosen_book,
                shares_to_sell=pos.shares * 0.5,
                wallet_price=best_bid or best_ask,
                fee_rate=cfg.fee_rate,
            )
            assert sell_sim.ok and sell_sim.vwap_price is not None and sell_sim.slippage_pct is not None
            sell_ok, sell_pnl, cash_after_sell = await db.commit_sell(
                bot_id=cfg.bot_id,
                position_id=pos.id,
                source_wallet=sample_wallet,
                tx_hash="0xdryrun_sell_1",
                market_question=pos.market_question,
                token_id=pos.token_id,
                outcome=pos.outcome,
                wallet_price=best_bid or best_ask,
                sim_price=sell_sim.vwap_price,
                slippage_pct=sell_sim.slippage_pct,
                shares_sold=sell_sim.shares_sold,
                gross_proceeds_usd=sell_sim.gross_usd,
                net_proceeds_usd=sell_sim.net_usd,
                fee_usd=sell_sim.fee_usd,
                cost_basis_sold=pos.cost_usd * 0.5,
                close_completely=False,
                note="dry_run_partial_sell",
            )
            assert sell_ok

            # 6. Gamma resolved market parser + RESOLVE commit
            closed_mkts = await api._get_json(
                "https://gamma-api.polymarket.com/markets",
                params={"closed": "true", "limit": 1, "order": "volumeNum", "ascending": "false"},
            )
            assert isinstance(closed_mkts, list) and closed_mkts
            cm = closed_mkts[0]
            cm_tids = _json.loads(cm["clobTokenIds"]) if isinstance(cm["clobTokenIds"], str) else cm["clobTokenIds"]
            is_res, settle_px, res_note = parse_market_resolution(cm, str(cm_tids[0]), "")
            assert is_res and settle_px in (0.0, 1.0), f"Gamma resolution parse failed: {is_res}, {settle_px}, {res_note}"

            pos_rem = await db.get_open_position_for_wallet_token(cfg.bot_id, sample_wallet, chosen_token)
            assert pos_rem is not None
            res_ok, payout, res_pnl, final_cash = await db.commit_resolve(
                bot_id=cfg.bot_id,
                position=pos_rem,
                settlement_price=settle_px,
                note=f"dry_run_{res_note}",
            )
            assert res_ok

            # Verify strict accounting invariant: final_cash == initial_balance + total_realized_pnl
            stats = await db.get_stats(cfg.bot_id)
            expected_cash = cfg.initial_balance_usd + stats["realized_pnl_usd"]
            assert abs(final_cash - expected_cash) < 1e-6, (
                f"Accounting mismatch: final_cash={final_cash} vs expected={expected_cash}"
            )
            print(
                f"[5/6] SQLite & Accounting OK: buys={stats['buys']}, sells={stats['sells']}, "
                f"resolves={stats['resolves']}, skip_slip={stats['skip_slippage']}, "
                f"skip_filter={stats['skip_filter']}, final_cash=${final_cash:.4f} == expected=${expected_cash:.4f}"
            )
            print(
                f"[6/6] Gamma Resolution Parser OK: '{cm['question'][:50]}' -> "
                f"resolved={is_res}, price=${settle_px:.2f} ({res_note})"
            )

        await db.close()

    print("=" * 78)
    print("ALL DRY-RUN CHECKS PASSED SUCCESSFULLY!")
    print("=" * 78)


async def cli_add_wallet(cfg: BotConfig, address: str, label: str) -> None:
    addr = address.strip().lower()
    if not (addr.startswith("0x") and len(addr) == 42):
        raise SystemExit(f"Некорректный адрес кошелька: {address}")
    db = SimDatabase(cfg.db_path)
    await db.connect()
    await db.upsert_wallet(addr, label or short_addr(addr), True, int(time.time()))
    wallets = await db.get_active_wallets()
    await db.close()
    print(f"Кошелёк добавлен в {cfg.db_path}: {addr} ({label or short_addr(addr)})")
    print(f"Всего активных кошельков в БД: {len(wallets)}")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Keep httpx INFO logs quiet
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Polymarket Paper-Mode Copy-Trading Simulator Daemon")
    p.add_argument("--config", type=str, default=None, help="Путь к config.json")
    p.add_argument("--dry-run", action="store_true", help="Выполнить живой тест API, стакана и SQLite и выйти")
    p.add_argument("--add-wallet", type=str, default=None, help="Добавить 0x-адрес в tracked_wallets БД")
    p.add_argument("--label", type=str, default="", help="Метка кошелька для --add-wallet")
    return p


async def _run_daemon(cfg: BotConfig) -> None:
    bot = PolyCopyBot(cfg)
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, bot.stop_event.set)
            except NotImplementedError:
                # Windows event loop does not implement add_signal_handler
                pass
    try:
        await bot.run_forever()
    except KeyboardInterrupt:
        bot.stop_event.set()


def main() -> None:
    args = build_arg_parser().parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg.log_level)

    if args.dry_run:
        asyncio.run(run_dry_run_test(cfg))
        return

    if args.add_wallet:
        asyncio.run(cli_add_wallet(cfg, args.add_wallet, args.label))
        return

    try:
        asyncio.run(_run_daemon(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
