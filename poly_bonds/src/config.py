"""Typed configuration loader for sim_poly_bonds (strict Paper Mode, $2,000 bankroll)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_loss_pct: float = 0.08
    max_drawdown_pct: float = 0.12
    max_consecutive_api_errors: int = 10


@dataclass(slots=True)
class VertexBondConfig:
    credentials_path: str = "/app/secrets/vertex_sa.json"
    project_id: str = ""
    location: str = "global"
    model: str = "gemini-3-flash-preview"
    fallback_models: tuple[str, ...] = ("gemini-3.1-pro-preview",)
    temperature: float = 0.0
    max_output_tokens: int = 2048
    timeout_seconds: float = 45.0
    min_confidence: float = 0.98
    max_verifications_per_cycle: int = 15
    max_verifications_per_day: int = 150


@dataclass(slots=True)
class BondsConfig:
    bot_id: str = "poly_bonds"
    execution_mode: str = "PAPER"
    db_path: str = "/app/data/sim_bonds.db"
    initial_balance_usd: float = 2000.0

    # Scan cadence & Gamma pagination
    scan_interval_seconds: int = 60
    recheck_delay_seconds: float = 3.0
    max_markets_pages_soon: int = 3
    max_markets_pages_top: int = 3
    markets_per_page: int = 100

    # Step 1 Python Prefilter & UMA anti-dispute
    min_price: float = 0.94
    max_price: float = 0.992
    min_net_roi: float = 0.008  # >= 0.8% net ROI after real Gamma feeSchedule
    min_market_volume_usd: float = 10000.0
    max_hours_to_end: float = 72.0
    max_spread: float = 0.03
    max_opposite_best_bid: float = 0.08
    depth_buffer_multiplier: float = 1.5
    default_fee_rate: float = 0.01
    default_fee_exponent: float = 1.0

    # Risk & Position Sizing (asymmetric-risk caps)
    max_position_equity_pct: float = 0.04  # 4% equity = $80 at $2,000
    min_position_usd: float = 15.0
    max_event_exposure_pct: float = 0.04  # 4% per event = $80
    max_total_exposure_pct: float = 0.75  # 75% max exposure = $1,500
    min_cash_reserve_pct: float = 0.25  # 25% cash reserve = $500
    max_new_entries_per_cycle: int = 3

    # Active position protection & early exit
    dispute_stop_bid_threshold: float = 0.85  # Emergency exit (BOND_DISPUTE_STOP)
    early_exit_net_bid_threshold: float = 0.997  # Early profit lock (BOND_EARLY_EXIT)
    early_exit_enabled: bool = True

    # Verification cache TTLs
    not_confirmed_cache_hours: float = 4.0
    confirmed_cache_hours: float = 24.0
    skip_throttle_seconds: int = 1800

    # Sub-configs
    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    vertex: VertexBondConfig = field(default_factory=VertexBondConfig)

    @classmethod
    def from_file(cls, path: str | Path) -> "BondsConfig":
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
        db_path = (os.getenv("DB_PATH") or str(raw.get("db_path") or "/app/data/sim_bonds.db")).strip()

        exec_mode = str(raw.get("execution_mode") or "PAPER").strip().upper()
        if exec_mode != "PAPER":
            raise ValueError(f"sim_poly_bonds Stage 2 only supports execution_mode=PAPER, got {exec_mode!r}")

        return cls(
            bot_id=str(raw.get("bot_id") or "poly_bonds").strip(),
            execution_mode="PAPER",
            db_path=db_path,
            initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
            scan_interval_seconds=max(15, int(raw.get("scan_interval_seconds", 60))),
            recheck_delay_seconds=max(0.0, float(raw.get("recheck_delay_seconds", 3.0))),
            max_markets_pages_soon=max(1, int(raw.get("max_markets_pages_soon", 3))),
            max_markets_pages_top=max(1, int(raw.get("max_markets_pages_top", 3))),
            markets_per_page=max(20, min(100, int(raw.get("markets_per_page", 100)))),
            min_price=float(raw.get("min_price", 0.94)),
            max_price=float(raw.get("max_price", 0.992)),
            min_net_roi=float(raw.get("min_net_roi", 0.008)),
            min_market_volume_usd=float(raw.get("min_market_volume_usd", 10000.0)),
            max_hours_to_end=float(raw.get("max_hours_to_end", 72.0)),
            max_spread=float(raw.get("max_spread", 0.03)),
            max_opposite_best_bid=float(raw.get("max_opposite_best_bid", 0.08)),
            depth_buffer_multiplier=float(raw.get("depth_buffer_multiplier", 1.5)),
            default_fee_rate=float(raw.get("default_fee_rate", 0.01)),
            default_fee_exponent=float(raw.get("default_fee_exponent", 1.0)),
            max_position_equity_pct=float(raw.get("max_position_equity_pct", 0.04)),
            min_position_usd=float(raw.get("min_position_usd", 15.0)),
            max_event_exposure_pct=float(raw.get("max_event_exposure_pct", 0.04)),
            max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.75)),
            min_cash_reserve_pct=float(raw.get("min_cash_reserve_pct", 0.25)),
            max_new_entries_per_cycle=max(1, int(raw.get("max_new_entries_per_cycle", 3))),
            dispute_stop_bid_threshold=float(raw.get("dispute_stop_bid_threshold", 0.85)),
            early_exit_net_bid_threshold=float(raw.get("early_exit_net_bid_threshold", 0.997)),
            early_exit_enabled=bool(raw.get("early_exit_enabled", True)),
            not_confirmed_cache_hours=float(raw.get("not_confirmed_cache_hours", 4.0)),
            confirmed_cache_hours=float(raw.get("confirmed_cache_hours", 24.0)),
            skip_throttle_seconds=max(60, int(raw.get("skip_throttle_seconds", 1800))),
            kill_switch=KillSwitchConfig(
                max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.08)),
                max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.12)),
                max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 10)),
            ),
            vertex=VertexBondConfig(
                credentials_path=cred_path,
                project_id=project_id,
                location=location,
                model=model,
                fallback_models=fallbacks,
                temperature=float(vx_raw.get("temperature", 0.0)),
                max_output_tokens=int(vx_raw.get("max_output_tokens", 2048)),
                timeout_seconds=float(vx_raw.get("timeout_seconds", 45.0)),
                min_confidence=float(vx_raw.get("min_confidence", 0.98)),
                max_verifications_per_cycle=max(1, int(vx_raw.get("max_verifications_per_cycle", 15))),
                max_verifications_per_day=max(1, int(vx_raw.get("max_verifications_per_day", 150))),
            ),
        )
