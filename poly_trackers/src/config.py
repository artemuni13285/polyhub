"""Typed configuration loader for sim_poly_trackers (strict Paper Mode, $2,000 bankroll)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_loss_pct: float = 0.10
    max_drawdown_pct: float = 0.15
    max_consecutive_api_errors: int = 10


@dataclass(slots=True)
class TrackersConfig:
    bot_id: str = "poly_trackers"
    execution_mode: str = "PAPER"
    db_path: str = "/app/data/sim_trackers.db"
    initial_balance_usd: float = 2000.0

    # Scan cadence & official XTracker settings
    scan_interval_seconds: int = 120
    recheck_delay_seconds: float = 3.0
    xtracker_base_url: str = "https://xtracker.polymarket.com"
    history_lookback_days: int = 45
    history_refresh_hours: float = 6.0

    # Freshness & window timing guards
    max_tracker_stale_minutes: float = 20.0
    min_hours_elapsed: float = 6.0
    min_minutes_remaining: float = 120.0

    # Probabilistic bucket entry rules
    prob_min_price: float = 0.15
    prob_max_price: float = 0.90
    prob_min_edge_short: float = 0.06  # <= 72h remaining
    prob_min_edge_long: float = 0.08  # > 72h remaining
    long_horizon_hours: float = 72.0

    # Deterministic dead-bucket NO entry rules (N_now > U -> P(NO) = 1.0)
    dead_no_max_price: float = 0.992
    dead_no_min_net_roi: float = 0.008

    # Orderbook depth & fees
    depth_buffer_multiplier: float = 1.5
    default_fee_rate: float = 0.01
    default_fee_exponent: float = 1.0

    # Fractional Kelly sizing & strict correlation/event caps
    kelly_fraction: float = 0.15
    min_position_usd: float = 15.0
    max_position_equity_pct: float = 0.03  # 3.0% equity = $60 at $2,000
    max_event_exposure_pct: float = 0.03  # 3.0% equity = $60 per event for PROB bets
    max_open_positions_per_event: int = 1  # Strictly max 1 PROB bucket per event (anti-correlation)
    max_open_buckets_per_event: int = 1  # Backwards-compatible alias for max_open_positions_per_event
    max_total_exposure_pct: float = 0.65  # 65% = $1,300
    min_cash_reserve_pct: float = 0.35  # 35% = $700
    max_new_entries_per_cycle: int = 3

    # Model-driven Take-Profit (`TRACKER_TP`) & post-TP re-entry cooldown
    tp_enabled: bool = True
    tp_model_edge_margin: float = 0.03  # net_bid >= p_model_now + 0.03
    tp_min_profit_pct: float = 0.05  # AND >= +5% net profit
    tp_event_cooldown_minutes: float = 30.0  # Cooldown on same event_slug after TRACKER_TP

    # Skip log throttle
    skip_throttle_seconds: int = 1800

    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)

    @classmethod
    def from_file(cls, path: str | Path) -> "TrackersConfig":
        p = Path(path)
        raw: dict[str, Any] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        ks_raw = raw.get("kill_switch") if isinstance(raw.get("kill_switch"), dict) else {}

        db_path = (os.getenv("DB_PATH") or str(raw.get("db_path") or "/app/data/sim_trackers.db")).strip()
        exec_mode = str(raw.get("execution_mode") or "PAPER").strip().upper()
        if exec_mode != "PAPER":
            raise ValueError(f"sim_poly_trackers Stage 3 only supports execution_mode=PAPER, got {exec_mode!r}")

        return cls(
            bot_id=str(raw.get("bot_id") or "poly_trackers").strip(),
            execution_mode="PAPER",
            db_path=db_path,
            initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
            scan_interval_seconds=max(30, int(raw.get("scan_interval_seconds", 120))),
            recheck_delay_seconds=max(0.0, float(raw.get("recheck_delay_seconds", 3.0))),
            xtracker_base_url=str(raw.get("xtracker_base_url") or "https://xtracker.polymarket.com").rstrip("/"),
            history_lookback_days=max(14, min(90, int(raw.get("history_lookback_days", 45)))),
            history_refresh_hours=max(1.0, float(raw.get("history_refresh_hours", 6.0))),
            max_tracker_stale_minutes=float(raw.get("max_tracker_stale_minutes", 20.0)),
            min_hours_elapsed=float(raw.get("min_hours_elapsed", 6.0)),
            min_minutes_remaining=float(raw.get("min_minutes_remaining", 120.0)),
            prob_min_price=float(raw.get("prob_min_price", 0.15)),
            prob_max_price=float(raw.get("prob_max_price", 0.90)),
            prob_min_edge_short=float(raw.get("prob_min_edge_short", 0.06)),
            prob_min_edge_long=float(raw.get("prob_min_edge_long", 0.08)),
            long_horizon_hours=float(raw.get("long_horizon_hours", 72.0)),
            dead_no_max_price=float(raw.get("dead_no_max_price", 0.992)),
            dead_no_min_net_roi=float(raw.get("dead_no_min_net_roi", 0.008)),
            depth_buffer_multiplier=float(raw.get("depth_buffer_multiplier", 1.5)),
            default_fee_rate=float(raw.get("default_fee_rate", 0.01)),
            default_fee_exponent=float(raw.get("default_fee_exponent", 1.0)),
            kelly_fraction=float(raw.get("kelly_fraction", 0.15)),
            min_position_usd=float(raw.get("min_position_usd", 15.0)),
            max_position_equity_pct=float(raw.get("max_position_equity_pct", 0.03)),
            max_event_exposure_pct=float(raw.get("max_event_exposure_pct", 0.03)),
            max_open_positions_per_event=max(
                1,
                int(raw.get("max_open_positions_per_event", raw.get("max_open_buckets_per_event", 1))),
            ),
            max_open_buckets_per_event=max(
                1,
                int(raw.get("max_open_positions_per_event", raw.get("max_open_buckets_per_event", 1))),
            ),
            max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.65)),
            min_cash_reserve_pct=float(raw.get("min_cash_reserve_pct", 0.35)),
            max_new_entries_per_cycle=max(1, int(raw.get("max_new_entries_per_cycle", 3))),
            tp_enabled=bool(raw.get("tp_enabled", True)),
            tp_model_edge_margin=float(raw.get("tp_model_edge_margin", 0.03)),
            tp_min_profit_pct=float(raw.get("tp_min_profit_pct", 0.05)),
            tp_event_cooldown_minutes=max(0.0, float(raw.get("tp_event_cooldown_minutes", 30.0))),
            skip_throttle_seconds=max(60, int(raw.get("skip_throttle_seconds", 1800))),
            kill_switch=KillSwitchConfig(
                max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.10)),
                max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.15)),
                max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 10)),
            ),
        )
