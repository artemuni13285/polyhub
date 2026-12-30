"""Typed configuration loader for sim_poly_maker (strict Paper Mode, $5,000 bankroll)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_loss_pct: float = 0.05
    max_drawdown_pct: float = 0.10
    max_consecutive_api_errors: int = 15


@dataclass(slots=True)
class MacroCalendarEvent:
    name: str
    ts_utc: str


@dataclass(slots=True)
class QuotingConfig:
    spread_offset_ratio: float = 0.50
    unload_offset_ratio: float = 0.25
    requote_mid_delta_usd: float = 0.005
    requote_min_interval_seconds: float = 2.0
    cancel_latency_ms: int = 500
    daily_min_payout_usd: float = 1.00
    single_sided_penalty_c: float = 3.0
    single_sided_min_mid: float = 0.10
    single_sided_max_mid: float = 0.90


@dataclass(slots=True)
class ScannerConfig:
    tier_a_only: bool = True
    min_dte_days: float = 14.0
    rotate_min_dte_days: float = 7.0
    min_midpoint: float = 0.15
    max_midpoint: float = 0.85
    min_rewards_max_spread_usd: float = 0.025
    max_one_day_price_change: float = 0.05
    min_volume_24h_usd: float = 500.0
    max_live_spread_usd: float = 0.030
    max_rewards_min_size: float = 500.0
    min_size_safety_mult: float = 1.25
    vol_lookback_hours: int = 72
    vol_min_points: int = 12
    max_1h_jump_usd: float = 0.025
    max_jumps_ge_2c: int = 1
    tier_a_min_daily_pool_usd: float = 150.0
    tier_a_min_comp_buffer_usd: float = 80000.0
    tier_a_preferred_comp_buffer_usd: float = 100000.0
    tier_a_max_1h_jump_usd: float = 0.025
    tier_a_max_jumps_ge_2c: int = 1
    tier_a_min_est_daily_reward_usd: float = 1.00
    tier_b_min_daily_pool_usd: float = 35.0
    tier_b_max_daily_pool_usd: float = 250.0
    tier_b_min_comp_usd: float = 2000.0
    tier_b_max_comp_usd: float = 60000.0
    tier_b_min_est_daily_reward_usd: float = 3.00
    rotate_min_est_daily_reward_usd: float = 1.00
    max_markets_per_event: int = 1
    max_sampling_pages: int = 12
    max_vol_audit_candidates: int = 80


@dataclass(slots=True)
class RiskConfig:
    circuit_breaker_window_seconds: int = 60
    circuit_breaker_jump_usd: float = 0.020
    circuit_breaker_cooldown_minutes: int = 30
    unload_settle_delay_sec: int = 45
    calendar_stop_before_minutes: int = 30
    calendar_stop_after_minutes: int = 30
    inventory_skew_cap_pct: float = 0.50
    adverse_unload_loss_per_share: float = 0.05
    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    macro_events: tuple[MacroCalendarEvent, ...] = ()


@dataclass(slots=True)
class MakerConfig:
    bot_id: str = "poly_maker"
    execution_mode: str = "PAPER"
    db_path: str = "/app/data/sim_maker.db"
    initial_balance_usd: float = 5000.0
    total_slots: int = 5
    tier_a_slots: int = 5
    tier_b_slots: int = 0
    slot_capital_usd: float = 1000.0
    max_slot_capital_usd: float = 1650.0
    scan_interval_seconds: int = 21600
    reward_tick_interval_seconds: int = 60
    rest_fallback_interval_seconds: int = 10
    quoting: QuotingConfig = field(default_factory=QuotingConfig)
    scanner: ScannerConfig = field(default_factory=ScannerConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)

    @classmethod
    def from_file(cls, path: str | Path) -> "MakerConfig":
        raw: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
        q_raw = raw.get("quoting") if isinstance(raw.get("quoting"), dict) else {}
        s_raw = raw.get("scanner") if isinstance(raw.get("scanner"), dict) else {}
        r_raw = raw.get("risk") if isinstance(raw.get("risk"), dict) else {}
        ks_raw = r_raw.get("kill_switch") if isinstance(r_raw.get("kill_switch"), dict) else {}

        macro_events: list[MacroCalendarEvent] = []
        for item in r_raw.get("macro_events") or []:
            if isinstance(item, dict) and item.get("name") and item.get("ts_utc"):
                macro_events.append(
                    MacroCalendarEvent(
                        name=str(item["name"]).strip(),
                        ts_utc=str(item["ts_utc"]).strip(),
                    )
                )

        mode = str(os.getenv("EXECUTION_MODE") or raw.get("execution_mode") or "PAPER").strip().upper()
        if mode != "PAPER":
            raise ValueError(f"sim_poly_maker strictly enforces EXECUTION_MODE=PAPER (got {mode!r})")

        db_path = str(os.getenv("DB_PATH") or raw.get("db_path") or "/app/data/sim_maker.db").strip()

        quoting = QuotingConfig(
            spread_offset_ratio=float(q_raw.get("spread_offset_ratio", 0.50)),
            unload_offset_ratio=float(q_raw.get("unload_offset_ratio", 0.25)),
            requote_mid_delta_usd=float(q_raw.get("requote_mid_delta_usd", 0.005)),
            requote_min_interval_seconds=float(q_raw.get("requote_min_interval_seconds", 2.0)),
            cancel_latency_ms=int(q_raw.get("cancel_latency_ms", 500)),
            daily_min_payout_usd=float(q_raw.get("daily_min_payout_usd", 1.00)),
            single_sided_penalty_c=float(q_raw.get("single_sided_penalty_c", 3.0)),
            single_sided_min_mid=float(q_raw.get("single_sided_min_mid", 0.10)),
            single_sided_max_mid=float(q_raw.get("single_sided_max_mid", 0.90)),
        )

        scanner = ScannerConfig(
            tier_a_only=bool(s_raw.get("tier_a_only", True)),
            min_dte_days=float(s_raw.get("min_dte_days", 14.0)),
            rotate_min_dte_days=float(s_raw.get("rotate_min_dte_days", 7.0)),
            min_midpoint=float(s_raw.get("min_midpoint", 0.15)),
            max_midpoint=float(s_raw.get("max_midpoint", 0.85)),
            min_rewards_max_spread_usd=float(s_raw.get("min_rewards_max_spread_usd", 0.025)),
            max_one_day_price_change=float(s_raw.get("max_one_day_price_change", 0.05)),
            min_volume_24h_usd=float(s_raw.get("min_volume_24h_usd", 500.0)),
            max_live_spread_usd=float(s_raw.get("max_live_spread_usd", 0.030)),
            max_rewards_min_size=float(s_raw.get("max_rewards_min_size", 500.0)),
            min_size_safety_mult=float(s_raw.get("min_size_safety_mult", 1.25)),
            vol_lookback_hours=int(s_raw.get("vol_lookback_hours", 72)),
            vol_min_points=int(s_raw.get("vol_min_points", 12)),
            max_1h_jump_usd=float(s_raw.get("max_1h_jump_usd", 0.025)),
            max_jumps_ge_2c=int(s_raw.get("max_jumps_ge_2c", 1)),
            tier_a_min_daily_pool_usd=float(s_raw.get("tier_a_min_daily_pool_usd", 150.0)),
            tier_a_min_comp_buffer_usd=float(s_raw.get("tier_a_min_comp_buffer_usd", 80000.0)),
            tier_a_preferred_comp_buffer_usd=float(s_raw.get("tier_a_preferred_comp_buffer_usd", 100000.0)),
            tier_a_max_1h_jump_usd=float(s_raw.get("tier_a_max_1h_jump_usd", 0.025)),
            tier_a_max_jumps_ge_2c=int(s_raw.get("tier_a_max_jumps_ge_2c", 1)),
            tier_a_min_est_daily_reward_usd=float(s_raw.get("tier_a_min_est_daily_reward_usd", 1.00)),
            tier_b_min_daily_pool_usd=float(s_raw.get("tier_b_min_daily_pool_usd", 35.0)),
            tier_b_max_daily_pool_usd=float(s_raw.get("tier_b_max_daily_pool_usd", 250.0)),
            tier_b_min_comp_usd=float(s_raw.get("tier_b_min_comp_usd", 2000.0)),
            tier_b_max_comp_usd=float(s_raw.get("tier_b_max_comp_usd", 60000.0)),
            tier_b_min_est_daily_reward_usd=float(s_raw.get("tier_b_min_est_daily_reward_usd", 3.00)),
            rotate_min_est_daily_reward_usd=float(s_raw.get("rotate_min_est_daily_reward_usd", 1.00)),
            max_markets_per_event=int(s_raw.get("max_markets_per_event", 1)),
            max_sampling_pages=int(s_raw.get("max_sampling_pages", 12)),
            max_vol_audit_candidates=int(s_raw.get("max_vol_audit_candidates", 80)),
        )

        risk = RiskConfig(
            circuit_breaker_window_seconds=int(r_raw.get("circuit_breaker_window_seconds", 60)),
            circuit_breaker_jump_usd=float(r_raw.get("circuit_breaker_jump_usd", 0.020)),
            circuit_breaker_cooldown_minutes=int(r_raw.get("circuit_breaker_cooldown_minutes", 30)),
            unload_settle_delay_sec=max(0, int(r_raw.get("unload_settle_delay_sec", 45))),
            calendar_stop_before_minutes=int(r_raw.get("calendar_stop_before_minutes", 30)),
            calendar_stop_after_minutes=int(r_raw.get("calendar_stop_after_minutes", 30)),
            inventory_skew_cap_pct=float(r_raw.get("inventory_skew_cap_pct", 0.50)),
            adverse_unload_loss_per_share=float(r_raw.get("adverse_unload_loss_per_share", 0.05)),
            kill_switch=KillSwitchConfig(
                max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.05)),
                max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.10)),
                max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 15)),
            ),
            macro_events=tuple(macro_events),
        )

        tier_a_slots = int(raw.get("tier_a_slots", 5 if scanner.tier_a_only else 3))
        tier_b_slots = 0 if scanner.tier_a_only else int(raw.get("tier_b_slots", 2))
        slot_cap = float(raw.get("slot_capital_usd", 1000.0))
        max_slot_cap = max(slot_cap, float(raw.get("max_slot_capital_usd", 1650.0)))

        return cls(
            bot_id=str(raw.get("bot_id") or "poly_maker").strip(),
            execution_mode="PAPER",
            db_path=db_path,
            initial_balance_usd=float(raw.get("initial_balance_usd", 5000.0)),
            total_slots=int(raw.get("total_slots", 5)),
            tier_a_slots=tier_a_slots,
            tier_b_slots=tier_b_slots,
            slot_capital_usd=slot_cap,
            max_slot_capital_usd=max_slot_cap,
            scan_interval_seconds=int(raw.get("scan_interval_seconds", 21600)),
            reward_tick_interval_seconds=int(raw.get("reward_tick_interval_seconds", 60)),
            rest_fallback_interval_seconds=int(raw.get("rest_fallback_interval_seconds", 10)),
            quoting=quoting,
            scanner=scanner,
            risk=risk,
        )
