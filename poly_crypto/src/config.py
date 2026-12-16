from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_loss_pct: float = 0.05
    max_drawdown_pct: float = 0.15
    max_consecutive_api_errors: int = 5


@dataclass(slots=True)
class TelegramConfig:
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    notify_buys: bool = True
    notify_resolves: bool = True
    notify_kill_switch: bool = True
    daily_summary_hour: int = 22
    daily_summary_minute: int = 0


@dataclass(slots=True)
class CryptoBotConfig:
    bot_id: str = "poly_crypto"
    initial_balance_usd: float = 2000.0
    db_path: Path = Path("data/sim_crypto.db")
    assets: tuple[str, ...] = ("BTC", "ETH", "SOL")

    scan_interval_seconds: int = 300
    resolve_interval_seconds: int = 180
    kill_switch_interval_seconds: int = 60
    deribit_cache_ttl_seconds: int = 75
    rv_cache_ttl_seconds: int = 900

    max_feed_divergence_pct: float = 0.005
    min_hours_to_expiry: float = 6.0
    max_days_to_expiry: float = 3.0
    already_touched_buffer_pct: float = 0.0025

    min_iv: float = 0.15
    max_iv: float = 2.50
    max_front_expiry_fallback_days: float = 7.0
    rv_cap_multiplier: float = 1.15
    one_touch_atm_iv_weight: float = 0.50

    fee_schedule_rate: float = 0.01  # Polymarket CLOB V2 crypto: 0.01 * p * (1 - p) * shares
    fee_schedule_exponent: float = 1.0
    taker_fee_rate: float = 0.0125  # legacy flat fallback only if fee_schedule_rate is disabled
    max_spread: float = 0.05
    max_ask_slippage_abs: float = 0.03
    min_book_liquidity_usd: float = 100.0
    min_entry_price: float = 0.12
    max_entry_price: float = 0.88

    min_edge: float = 0.07
    max_suspect_edge: float = 0.35

    kelly_fraction: float = 0.25
    sizing_mode: str = "fixed"  # "percent" (Auto-Compounding, no upper USD cap) | "fixed" (legacy)
    min_position_pct: float = 0.01
    max_position_pct: float = 0.03
    min_order_usd: float = 5.0
    min_order_max_equity_pct: float = 0.05
    hard_max_order_usd: float | None = None
    min_trade_usd: float = 10.0
    max_trade_usd: float = 45.0
    max_exposure_per_asset_pct: dict[str, float] = field(
        default_factory=lambda: {"BTC": 0.16, "ETH": 0.16, "SOL": 0.10}
    )
    max_exposure_per_asset_usd: dict[str, float] = field(
        default_factory=lambda: {"BTC": 320.0, "ETH": 320.0, "SOL": 200.0}
    )
    max_total_exposure_pct: float = 0.50
    max_open_positions_per_asset_expiry: int = 1
    max_directional_exposure_share: float = 0.65
    directional_cap_min_positions: int = 3
    max_new_trades_per_cycle: int = 5
    take_profit_edge_buffer: float = 0.02  # Model TP: net_bid >= p_model_now + 0.02
    take_profit_multiplier: float = 2.2  # legacy (unused by model TP)
    take_profit_min_bid: float | None = None  # removed fixed 0.85 floor (audit #5)
    take_profit_one_touch_min_hours: float = 24.0
    mtm_drawdown_stop_pct: float = 0.18

    skip_edge_log_threshold: float = 0.02
    skip_log_cooldown_seconds: int = 7200
    max_skip_logs_per_cycle: int = 50

    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)

    http_timeout_seconds: float = 25.0
    clob_concurrency: int = 8

    timezone_name: str = "Asia/Tomsk"
    log_level: str = "INFO"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def asset_cap_usd(self, asset: str, current_equity_usd: float | None = None) -> float:
        if self.sizing_mode == "percent" and current_equity_usd is not None and current_equity_usd > 0.0:
            pct = float(self.max_exposure_per_asset_pct.get(asset.upper(), 0.10))
            return round(float(current_equity_usd) * max(0.0, pct), 2)
        return float(self.max_exposure_per_asset_usd.get(asset.upper(), 200.0))


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None or not raw.strip():
        return None
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return None


def load_config(
    config_path: str | Path | None = None,
    env_path: str | Path | None = None,
) -> CryptoBotConfig:
    if env_path is not None:
        load_dotenv(env_path, override=False)
    else:
        load_dotenv(override=False)

    cfg_file = Path(config_path or os.getenv("CONFIG_PATH") or "config.json")
    raw: dict[str, Any] = {}
    if cfg_file.exists():
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))

    ks_raw = raw.get("kill_switch") if isinstance(raw.get("kill_switch"), dict) else {}
    tg_raw = raw.get("telegram") if isinstance(raw.get("telegram"), dict) else {}

    tg_enabled = bool(tg_raw.get("enabled", False))
    env_tg_enabled = _parse_bool_env(os.getenv("TELEGRAM_ENABLED"))
    if env_tg_enabled is not None:
        tg_enabled = env_tg_enabled

    raw_caps = raw.get("max_exposure_per_asset_usd")
    if isinstance(raw_caps, dict) and raw_caps:
        caps = {str(k).upper(): float(v) for k, v in raw_caps.items()}
    else:
        caps = {"BTC": 320.0, "ETH": 320.0, "SOL": 200.0}

    raw_caps_pct = raw.get("max_exposure_per_asset_pct")
    if isinstance(raw_caps_pct, dict) and raw_caps_pct:
        caps_pct = {str(k).upper(): float(v) for k, v in raw_caps_pct.items()}
    else:
        caps_pct = {"BTC": 0.16, "ETH": 0.16, "SOL": 0.10}

    resolved_sizing_mode = os.getenv(
        "SIZING_MODE", str(raw.get("sizing_mode", "fixed"))
    ).strip().lower()
    if resolved_sizing_mode not in ("percent", "fixed"):
        resolved_sizing_mode = "fixed"

    raw_hard_max = raw.get("hard_max_order_usd")
    resolved_hard_max = float(raw_hard_max) if raw_hard_max is not None and float(raw_hard_max) > 0 else None

    raw_assets = raw.get("assets")
    if isinstance(raw_assets, list) and raw_assets:
        assets = tuple(str(a).upper() for a in raw_assets)
    else:
        assets = ("BTC", "ETH", "SOL")

    init_bal = float(
        raw.get("initial_balance_usd", raw.get("initial_bankroll_usd", 2000.0))
    )

    return CryptoBotConfig(
        bot_id=str(raw.get("bot_id", "poly_crypto")),
        initial_balance_usd=init_bal,
        db_path=Path(str(raw.get("db_path", "data/sim_crypto.db"))),
        assets=assets,
        scan_interval_seconds=int(raw.get("scan_interval_seconds", 300)),
        resolve_interval_seconds=int(raw.get("resolve_interval_seconds", 180)),
        kill_switch_interval_seconds=int(raw.get("kill_switch_interval_seconds", 60)),
        deribit_cache_ttl_seconds=int(raw.get("deribit_cache_ttl_seconds", 75)),
        rv_cache_ttl_seconds=int(raw.get("rv_cache_ttl_seconds", 900)),
        max_feed_divergence_pct=float(
            raw.get("max_feed_divergence_pct", raw.get("max_feed_divergence", 0.005))
        ),
        min_hours_to_expiry=float(raw.get("min_hours_to_expiry", 6.0)),
        max_days_to_expiry=float(raw.get("max_days_to_expiry", 3.0)),
        already_touched_buffer_pct=float(raw.get("already_touched_buffer_pct", 0.0025)),
        min_iv=float(raw.get("min_iv", 0.15)),
        max_iv=float(raw.get("max_iv", 2.50)),
        max_front_expiry_fallback_days=float(raw.get("max_front_expiry_fallback_days", 7.0)),
        rv_cap_multiplier=float(raw.get("rv_cap_multiplier", 1.15)),
        one_touch_atm_iv_weight=float(raw.get("one_touch_atm_iv_weight", 0.50)),
        fee_schedule_rate=float(raw.get("fee_schedule_rate", 0.01)),
        fee_schedule_exponent=float(raw.get("fee_schedule_exponent", 1.0)),
        taker_fee_rate=float(raw.get("taker_fee_rate", 0.0125)),
        max_spread=float(raw.get("max_spread", 0.05)),
        max_ask_slippage_abs=float(raw.get("max_ask_slippage_abs", 0.03)),
        min_book_liquidity_usd=float(raw.get("min_book_liquidity_usd", 100.0)),
        min_entry_price=float(raw.get("min_entry_price", 0.12)),
        max_entry_price=float(raw.get("max_entry_price", 0.88)),
        min_edge=float(raw.get("min_edge", 0.07)),
        max_suspect_edge=float(raw.get("max_suspect_edge", 0.35)),
        kelly_fraction=float(raw.get("kelly_fraction", 0.25)),
        sizing_mode=resolved_sizing_mode,
        min_position_pct=float(raw.get("min_position_pct", 0.01)),
        max_position_pct=float(raw.get("max_position_pct", 0.03)),
        min_order_usd=float(raw.get("min_order_usd", 5.0)),
        min_order_max_equity_pct=float(raw.get("min_order_max_equity_pct", 0.05)),
        hard_max_order_usd=resolved_hard_max,
        min_trade_usd=float(raw.get("min_trade_usd", 10.0)),
        max_trade_usd=float(raw.get("max_trade_usd", 45.0)),
        max_exposure_per_asset_pct=caps_pct,
        max_exposure_per_asset_usd=caps,
        max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.50)),
        max_open_positions_per_asset_expiry=int(raw.get("max_open_positions_per_asset_expiry", 1)),
        max_directional_exposure_share=float(raw.get("max_directional_exposure_share", 0.65)),
        directional_cap_min_positions=int(raw.get("directional_cap_min_positions", 3)),
        max_new_trades_per_cycle=int(raw.get("max_new_trades_per_cycle", 5)),
        take_profit_edge_buffer=float(raw.get("take_profit_edge_buffer", 0.02)),
        take_profit_multiplier=float(raw.get("take_profit_multiplier", 2.2)),
        take_profit_min_bid=(
            float(raw["take_profit_min_bid"]) if raw.get("take_profit_min_bid") is not None else None
        ),
        take_profit_one_touch_min_hours=float(raw.get("take_profit_one_touch_min_hours", 24.0)),
        mtm_drawdown_stop_pct=float(raw.get("mtm_drawdown_stop_pct", 0.18)),
        skip_edge_log_threshold=float(raw.get("skip_edge_log_threshold", 0.02)),
        skip_log_cooldown_seconds=int(raw.get("skip_log_cooldown_seconds", 7200)),
        max_skip_logs_per_cycle=int(raw.get("max_skip_logs_per_cycle", 50)),
        kill_switch=KillSwitchConfig(
            max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.05)),
            max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.15)),
            max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 5)),
        ),
        telegram=TelegramConfig(
            enabled=tg_enabled,
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            notify_buys=bool(tg_raw.get("notify_buys", True)),
            notify_resolves=bool(tg_raw.get("notify_resolves", True)),
            notify_kill_switch=bool(tg_raw.get("notify_kill_switch", True)),
            daily_summary_hour=int(tg_raw.get("daily_summary_hour", 22)),
            daily_summary_minute=int(tg_raw.get("daily_summary_minute", 0)),
        ),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 25.0)),
        clob_concurrency=int(raw.get("clob_concurrency", 8)),
        timezone_name=os.getenv("TZ", "Asia/Tomsk").strip() or "Asia/Tomsk",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
