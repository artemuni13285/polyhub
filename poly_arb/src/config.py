"""Typed configuration loader for sim_poly_arb (strict Paper Mode, $2,000 bankroll)."""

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
class VertexVerifierConfig:
    credentials_path: str = "/app/secrets/vertex_sa.json"
    project_id: str = ""
    location: str = "global"
    model: str = "gemini-3-flash-preview"
    fallback_models: tuple[str, ...] = ("gemini-3.1-pro-preview",)
    temperature: float = 0.0
    max_output_tokens: int = 2048
    timeout_seconds: float = 35.0
    min_confidence: float = 0.95
    max_pairs_per_cycle: int = 30
    max_calls_per_day: int = 180


@dataclass(slots=True)
class ArbConfig:
    bot_id: str = "poly_arb"
    execution_mode: str = "PAPER"
    db_path: str = "/app/data/sim_arb.db"
    initial_balance_usd: float = 2000.0

    # Scan cadence
    scan_interval_seconds: int = 25
    pair_discovery_interval_seconds: int = 3600
    recheck_delay_seconds: float = 3.0
    max_events_pages: int = 6
    events_per_page: int = 100

    # Market eligibility
    max_days_to_expiry: float = 30.0
    min_hours_to_expiry: float = 1.0
    min_pair_market_liquidity_usd: float = 5000.0
    negrisk_min_outcomes: int = 3
    negrisk_max_outcomes: int = 15
    negrisk_gamma_sum_prefilter: float = 1.035

    # Arbitrage edge & horizon thresholds
    max_cost_per_set_short: float = 0.985  # <= 7d: net_edge >= 1.5%
    min_edge_short: float = 0.015
    short_horizon_days: float = 7.0
    min_edge_long: float = 0.025  # 8..30d: >= 2.5% OR APY >= 40%
    min_apy_long_pct: float = 40.0

    # Orderbook depth & fee defaults
    depth_buffer_multiplier: float = 1.5
    max_leg_slippage_abs: float = 0.03
    default_fee_rate: float = 0.01
    default_fee_exponent: float = 1.0

    # Risk management & sizing
    max_bundle_equity_pct: float = 0.05  # 5% equity = $100 at $2,000
    min_bundle_usd: float = 10.0
    max_event_exposure_pct: float = 0.10  # 10% equity = $200
    max_total_exposure_pct: float = 0.70  # 70% equity = $1,400
    min_cash_reserve_pct: float = 0.30  # 30% equity = $600
    max_new_bundles_per_cycle: int = 3

    # Early exit (ARB_EARLY_EXIT)
    early_exit_enabled: bool = True
    early_exit_profit_capture_ratio: float = 0.90  # >= 90% of guaranteed min profit
    early_exit_min_set_bid: float = 1.01  # OR net bid per set >= $1.01

    # Skip log throttle (seconds per group_key + reason)
    skip_throttle_seconds: int = 1800

    # Sub-configs
    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    vertex: VertexVerifierConfig = field(default_factory=VertexVerifierConfig)

    @classmethod
    def from_file(cls, path: str | Path) -> "ArbConfig":
        p = Path(path)
        raw: dict[str, Any] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

        ks_raw = raw.get("kill_switch") if isinstance(raw.get("kill_switch"), dict) else {}
        vx_raw = raw.get("vertex") if isinstance(raw.get("vertex"), dict) else {}

        fb_raw = os.getenv("VERTEX_FALLBACK_MODELS")
        if fb_raw is not None and fb_raw.strip():
            fallbacks = tuple(s.strip() for s in fb_raw.split(",") if s.strip())
        elif isinstance(vx_raw.get("fallback_models"), list):
            fallbacks = tuple(str(x).strip() for x in vx_raw["fallback_models"] if str(x).strip())
        else:
            fallbacks = ("gemini-3.1-pro-preview",)

        cred_path = (
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
            or os.getenv("VERTEX_SA_PATH")
            or str(vx_raw.get("credentials_path") or "/app/secrets/vertex_sa.json")
        ).strip()
        project_id = (
            os.getenv("VERTEX_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or str(vx_raw.get("project_id") or "")
        ).strip()
        location = (os.getenv("VERTEX_LOCATION") or str(vx_raw.get("location") or "global")).strip()
        model = (os.getenv("VERTEX_MODEL") or str(vx_raw.get("model") or "gemini-3-flash-preview")).strip()

        db_path = (os.getenv("DB_PATH") or str(raw.get("db_path") or "/app/data/sim_arb.db")).strip()

        # Strictly enforce PAPER mode for Stage 1
        exec_mode = str(raw.get("execution_mode") or "PAPER").strip().upper()
        if exec_mode != "PAPER":
            raise ValueError(f"sim_poly_arb Stage 1 only supports execution_mode=PAPER, got {exec_mode!r}")

        return cls(
            bot_id=str(raw.get("bot_id") or "poly_arb").strip(),
            execution_mode="PAPER",
            db_path=db_path,
            initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
            scan_interval_seconds=max(10, int(raw.get("scan_interval_seconds", 25))),
            pair_discovery_interval_seconds=max(300, int(raw.get("pair_discovery_interval_seconds", 3600))),
            recheck_delay_seconds=max(0.0, float(raw.get("recheck_delay_seconds", 3.0))),
            max_events_pages=max(1, int(raw.get("max_events_pages", 6))),
            events_per_page=max(20, min(100, int(raw.get("events_per_page", 100)))),
            max_days_to_expiry=float(raw.get("max_days_to_expiry", 30.0)),
            min_hours_to_expiry=float(raw.get("min_hours_to_expiry", 1.0)),
            min_pair_market_liquidity_usd=float(raw.get("min_pair_market_liquidity_usd", 5000.0)),
            negrisk_min_outcomes=int(raw.get("negrisk_min_outcomes", 3)),
            negrisk_max_outcomes=int(raw.get("negrisk_max_outcomes", 15)),
            negrisk_gamma_sum_prefilter=float(raw.get("negrisk_gamma_sum_prefilter", 1.035)),
            max_cost_per_set_short=float(raw.get("max_cost_per_set_short", 0.985)),
            min_edge_short=float(raw.get("min_edge_short", 0.015)),
            short_horizon_days=float(raw.get("short_horizon_days", 7.0)),
            min_edge_long=float(raw.get("min_edge_long", 0.025)),
            min_apy_long_pct=float(raw.get("min_apy_long_pct", 40.0)),
            depth_buffer_multiplier=float(raw.get("depth_buffer_multiplier", 1.5)),
            max_leg_slippage_abs=float(raw.get("max_leg_slippage_abs", 0.03)),
            default_fee_rate=float(raw.get("default_fee_rate", 0.01)),
            default_fee_exponent=float(raw.get("default_fee_exponent", 1.0)),
            max_bundle_equity_pct=float(raw.get("max_bundle_equity_pct", 0.05)),
            min_bundle_usd=float(raw.get("min_bundle_usd", 10.0)),
            max_event_exposure_pct=float(raw.get("max_event_exposure_pct", 0.10)),
            max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.70)),
            min_cash_reserve_pct=float(raw.get("min_cash_reserve_pct", 0.30)),
            max_new_bundles_per_cycle=max(1, int(raw.get("max_new_bundles_per_cycle", 3))),
            early_exit_enabled=bool(raw.get("early_exit_enabled", True)),
            early_exit_profit_capture_ratio=float(raw.get("early_exit_profit_capture_ratio", 0.90)),
            early_exit_min_set_bid=float(raw.get("early_exit_min_set_bid", 1.01)),
            skip_throttle_seconds=max(60, int(raw.get("skip_throttle_seconds", 1800))),
            kill_switch=KillSwitchConfig(
                max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.10)),
                max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.15)),
                max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 10)),
            ),
            vertex=VertexVerifierConfig(
                credentials_path=cred_path,
                project_id=project_id,
                location=location,
                model=model,
                fallback_models=fallbacks,
                temperature=float(vx_raw.get("temperature", 0.0)),
                max_output_tokens=int(vx_raw.get("max_output_tokens", 2048)),
                timeout_seconds=float(vx_raw.get("timeout_seconds", 35.0)),
                min_confidence=float(vx_raw.get("min_confidence", 0.95)),
                max_pairs_per_cycle=max(1, int(vx_raw.get("max_pairs_per_cycle", 30))),
                max_calls_per_day=max(1, int(vx_raw.get("max_calls_per_day", 180))),
            ),
        )
