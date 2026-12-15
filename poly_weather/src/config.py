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
class BotConfig:
    bot_id: str = "poly_weather"
    initial_balance_usd: float = 2000.0
    db_path: str = "data/sim_weather.db"
    stations_path: str = "stations.json"
    station_bias_path: str = "data/station_bias.json"

    scan_interval_seconds: int = 900
    resolve_interval_seconds: int = 900
    kill_switch_interval_seconds: int = 60
    forecast_cache_ttl_seconds: int = 10800
    forecast_cache_dir: str = ""
    calibration_ttl_seconds: int = 86400
    calibration_lookback_days: int = 21
    calibration_min_samples: int = 7
    fallback_bias_c: float = 0.5
    fallback_bias_f: float = 0.9

    metar_hours: int = 30
    metar_fresh_max_age_seconds: int = 7200
    horizons_days: tuple[int, ...] = (0, 1, 2)

    ensemble_models: tuple[str, ...] = ("ecmwf_ifs025", "gfs_seamless", "icon_seamless")
    model_weighting: str = "equal_model"
    highres_blend_weight: float = 0.35

    nowcast_delta_min_c: float = -4.0
    nowcast_delta_max_c: float = 5.0
    nowcast_delta_min_f: float = -7.0
    nowcast_delta_max_f: float = 9.0
    nowcast_near_weight: float = 0.85
    nowcast_far_weight: float = 0.15
    nowcast_near_hours: int = 3
    nowcast_min_local_hour: int = 11

    sigma_floor_0d_c: float = 0.8
    sigma_floor_0d_f: float = 1.4
    sigma_floor_1d_c: float = 1.2
    sigma_floor_1d_f: float = 2.2
    sigma_floor_2d_c: float = 1.6
    sigma_floor_2d_f: float = 2.9
    sigma_tight_floor_0d_c: float = 0.8
    sigma_tight_floor_0d_f: float = 1.4
    sigma_tight_floor_1d_c: float = 1.0
    sigma_tight_floor_1d_f: float = 1.8
    sigma_tight_floor_2d_c: float = 1.2
    sigma_tight_floor_2d_f: float = 2.2
    prob_sum_tolerance: float = 1e-4

    taker_fee_rate: float = 0.0125
    min_net_edge: float = 0.08
    max_net_edge_future: float = 0.25
    max_net_edge_0d_metar: float = 0.25
    min_vwap_price: float = 0.15
    max_vwap_price: float = 0.82
    min_no_vwap_price: float = 0.50
    max_no_vwap_price: float = 0.70
    max_spread: float = 0.05
    max_ask_slippage_abs: float = 0.02
    min_hours_to_day_end: float = 1.0
    metar_decided_price_threshold: float = 0.85

    kelly_fraction: float = 0.25
    sizing_mode: str = "fixed"  # "percent" (Auto-Compounding, no upper USD cap) | "fixed" (legacy)
    min_position_pct: float = 0.025
    max_position_pct: float = 0.03
    max_event_exposure_pct: float = 0.03
    max_city_total_exposure_pct: float = 0.06
    max_total_exposure_pct: float = 0.60
    min_cash_reserve_pct: float = 0.40
    min_order_usd: float = 5.0
    min_order_max_equity_pct: float = 0.05
    hard_max_order_usd: float | None = None
    min_position_usd: float = 15.0
    max_position_usd: float = 60.0
    max_positions_per_event: int = 1
    max_positions_per_region_day: int = 1
    max_event_exposure_usd: float = 60.0
    max_city_total_exposure_usd: float = 0.0  # 0 = disabled (legacy fixed); in percent mode uses max_city_total_exposure_pct
    max_new_trades_per_cycle: int = 5
    max_total_exposure_usd: float = 1200.0
    min_cash_reserve_usd: float = 800.0
    mtm_drawdown_stop_pct: float = 0.18
    skip_edge_log_threshold: float = 0.03

    # Execution mode & Live proxy
    execution_mode: str = "PAPER"  # PAPER | LIVE_DRY_RUN | MICRO_LIVE
    proxy_url: str = ""
    live_order_type: str = "FOK"
    min_order_shares: float = 5.0
    max_order_usd: float | None = None

    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)

    daily_summary_hour: int = 22
    daily_summary_minute: int = 0
    http_timeout_seconds: float = 25.0
    open_meteo_concurrency: int = 2
    clob_concurrency: int = 8

    # Loaded from environment (.env)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timezone_name: str = "Asia/Tomsk"
    log_level: str = "INFO"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def fallback_bias_for_unit(self, unit: str) -> float:
        return self.fallback_bias_f if unit.strip().upper() == "F" else self.fallback_bias_c

    def nowcast_bounds_for_unit(self, unit: str) -> tuple[float, float]:
        if unit.strip().upper() == "F":
            return self.nowcast_delta_min_f, self.nowcast_delta_max_f
        return self.nowcast_delta_min_c, self.nowcast_delta_max_c

    def sigma_model_for_horizon(self, horizon_days: int, unit: str, station_rmse: float | None = None) -> float:
        """Compute structural model error floor by forecast horizon (0d / 1d / 2d)."""
        is_f = unit.strip().upper() == "F"
        rmse = max(0.0, float(station_rmse)) if station_rmse is not None else 0.0
        if horizon_days <= 0:
            floor = self.sigma_floor_0d_f if is_f else self.sigma_floor_0d_c
            return max(rmse * 0.7, floor)
        if horizon_days == 1:
            floor = self.sigma_floor_1d_f if is_f else self.sigma_floor_1d_c
            return max(rmse, floor)
        floor = self.sigma_floor_2d_f if is_f else self.sigma_floor_2d_c
        return max(rmse * 1.25, floor)

    def sigma_tight_floor_for_horizon(self, horizon_days: int, unit: str) -> float:
        """Tighter calibrated floor used for conservative NO-side sigma estimation."""
        is_f = unit.strip().upper() == "F"
        if horizon_days <= 0:
            return self.sigma_tight_floor_0d_f if is_f else self.sigma_tight_floor_0d_c
        if horizon_days == 1:
            return self.sigma_tight_floor_1d_f if is_f else self.sigma_tight_floor_1d_c
        return self.sigma_tight_floor_2d_f if is_f else self.sigma_tight_floor_2d_c

    def max_edge_for_horizon(self, horizon_days: int, has_fresh_metar: bool) -> float:
        if horizon_days == 0 and has_fresh_metar:
            return self.max_net_edge_0d_metar
        return self.max_net_edge_future


def load_config(config_path: str | Path | None = None, env_path: str | Path | None = None) -> BotConfig:
    """Load BotConfig from config.json and override secrets/runtime settings from .env."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    cfg_path = Path(config_path or os.getenv("CONFIG_PATH", "config.json"))
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)

    ks_raw = raw.get("kill_switch") or {}
    ks = KillSwitchConfig(
        max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.05)),
        max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.15)),
        max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 5)),
    )

    tz_name = os.getenv("TIMEZONE", "Asia/Tomsk").strip() or "Asia/Tomsk"
    ZoneInfo(tz_name)

    db_path = os.getenv("DB_PATH", str(raw.get("db_path", "data/sim_weather.db"))).strip()
    stations_path = os.getenv("STATIONS_PATH", str(raw.get("stations_path", "stations.json"))).strip()
    station_bias_path = os.getenv(
        "STATION_BIAS_PATH", str(raw.get("station_bias_path", "data/station_bias.json"))
    ).strip()

    raw_exec_mode = os.getenv(
        "EXECUTION_MODE",
        str(raw.get("execution_mode", "PAPER")),
    ).strip().upper()
    if raw_exec_mode in ("LIVE", "MICRO-LIVE", "MICROLIVE"):
        raw_exec_mode = "MICRO_LIVE"
    elif raw_exec_mode in ("DRY_RUN", "DRY-RUN", "LIVE-DRY-RUN"):
        raw_exec_mode = "LIVE_DRY_RUN"
    if raw_exec_mode != "PAPER":
        dry_raw = os.getenv("LIVE_DRY_RUN", "true").strip().lower()
        if dry_raw not in ("0", "false", "no", "off"):
            raw_exec_mode = "LIVE_DRY_RUN"
    resolved_proxy_url = (
        os.getenv("POLY_PROXY_URL")
        or str(raw.get("proxy_url", ""))
    ).strip()

    raw_hard_max = raw.get("hard_max_order_usd")
    resolved_hard_max = float(raw_hard_max) if raw_hard_max is not None and float(raw_hard_max) > 0 else None
    raw_max_order = raw.get("max_order_usd")
    resolved_max_order = float(raw_max_order) if raw_max_order is not None and float(raw_max_order) > 0 else None
    resolved_sizing_mode = os.getenv(
        "SIZING_MODE", str(raw.get("sizing_mode", "fixed"))
    ).strip().lower()
    if resolved_sizing_mode not in ("percent", "fixed"):
        resolved_sizing_mode = "fixed"

    forecast_cache_dir = os.getenv(
        "WEATHER_CACHE_DIR", str(raw.get("forecast_cache_dir", ""))
    ).strip()

    return BotConfig(
        bot_id=os.getenv("BOT_ID", str(raw.get("bot_id", "poly_weather"))).strip(),
        initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
        db_path=db_path,
        stations_path=stations_path,
        station_bias_path=station_bias_path,
        scan_interval_seconds=int(raw.get("scan_interval_seconds", 900)),
        resolve_interval_seconds=int(raw.get("resolve_interval_seconds", 900)),
        kill_switch_interval_seconds=int(raw.get("kill_switch_interval_seconds", 60)),
        forecast_cache_ttl_seconds=int(raw.get("forecast_cache_ttl_seconds", 10800)),
        forecast_cache_dir=forecast_cache_dir,
        calibration_ttl_seconds=int(raw.get("calibration_ttl_seconds", 86400)),
        calibration_lookback_days=int(raw.get("calibration_lookback_days", 21)),
        calibration_min_samples=int(raw.get("calibration_min_samples", 7)),
        fallback_bias_c=float(raw.get("fallback_bias_c", 0.5)),
        fallback_bias_f=float(raw.get("fallback_bias_f", 0.9)),
        metar_hours=int(raw.get("metar_hours", 30)),
        metar_fresh_max_age_seconds=int(raw.get("metar_fresh_max_age_seconds", 7200)),
        horizons_days=tuple(int(x) for x in raw.get("horizons_days", [0, 1, 2])),
        ensemble_models=tuple(
            str(m) for m in raw.get("ensemble_models", ["ecmwf_ifs025", "gfs_seamless", "icon_seamless"])
        ),
        model_weighting=str(raw.get("model_weighting", "equal_model")),
        highres_blend_weight=float(raw.get("highres_blend_weight", 0.35)),
        nowcast_delta_min_c=float(raw.get("nowcast_delta_min_c", -4.0)),
        nowcast_delta_max_c=float(raw.get("nowcast_delta_max_c", 5.0)),
        nowcast_delta_min_f=float(raw.get("nowcast_delta_min_f", -7.0)),
        nowcast_delta_max_f=float(raw.get("nowcast_delta_max_f", 9.0)),
        nowcast_near_weight=float(raw.get("nowcast_near_weight", 0.85)),
        nowcast_far_weight=float(raw.get("nowcast_far_weight", 0.15)),
        nowcast_near_hours=int(raw.get("nowcast_near_hours", 3)),
        nowcast_min_local_hour=int(raw.get("nowcast_min_local_hour", 11)),
        sigma_floor_0d_c=float(raw.get("sigma_floor_0d_c", 0.8)),
        sigma_floor_0d_f=float(raw.get("sigma_floor_0d_f", 1.4)),
        sigma_floor_1d_c=float(raw.get("sigma_floor_1d_c", 1.2)),
        sigma_floor_1d_f=float(raw.get("sigma_floor_1d_f", 2.2)),
        sigma_floor_2d_c=float(raw.get("sigma_floor_2d_c", 1.6)),
        sigma_floor_2d_f=float(raw.get("sigma_floor_2d_f", 2.9)),
        sigma_tight_floor_0d_c=float(raw.get("sigma_tight_floor_0d_c", 0.8)),
        sigma_tight_floor_0d_f=float(raw.get("sigma_tight_floor_0d_f", 1.4)),
        sigma_tight_floor_1d_c=float(raw.get("sigma_tight_floor_1d_c", 1.0)),
        sigma_tight_floor_1d_f=float(raw.get("sigma_tight_floor_1d_f", 1.8)),
        sigma_tight_floor_2d_c=float(raw.get("sigma_tight_floor_2d_c", 1.2)),
        sigma_tight_floor_2d_f=float(raw.get("sigma_tight_floor_2d_f", 2.2)),
        prob_sum_tolerance=float(raw.get("prob_sum_tolerance", 1e-4)),
        taker_fee_rate=float(raw.get("taker_fee_rate", 0.0125)),
        min_net_edge=float(raw.get("min_net_edge", 0.08)),
        max_net_edge_future=float(raw.get("max_net_edge_future", 0.25)),
        max_net_edge_0d_metar=float(raw.get("max_net_edge_0d_metar", 0.25)),
        min_vwap_price=float(raw.get("min_vwap_price", 0.15)),
        max_vwap_price=float(raw.get("max_vwap_price", 0.82)),
        min_no_vwap_price=float(raw.get("min_no_vwap_price", 0.50)),
        max_no_vwap_price=float(raw.get("max_no_vwap_price", 0.70)),
        max_spread=float(raw.get("max_spread", 0.05)),
        max_ask_slippage_abs=float(raw.get("max_ask_slippage_abs", 0.02)),
        min_hours_to_day_end=float(raw.get("min_hours_to_day_end", 1.0)),
        metar_decided_price_threshold=float(raw.get("metar_decided_price_threshold", 0.85)),
        kelly_fraction=float(raw.get("kelly_fraction", 0.25)),
        sizing_mode=resolved_sizing_mode,
        min_position_pct=float(raw.get("min_position_pct", 0.025)),
        max_position_pct=float(raw.get("max_position_pct", 0.03)),
        max_event_exposure_pct=float(raw.get("max_event_exposure_pct", 0.03)),
        max_city_total_exposure_pct=float(raw.get("max_city_total_exposure_pct", 0.06)),
        max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.60)),
        min_cash_reserve_pct=float(raw.get("min_cash_reserve_pct", 0.40)),
        min_order_usd=float(raw.get("min_order_usd", 5.0)),
        min_order_max_equity_pct=float(raw.get("min_order_max_equity_pct", 0.05)),
        hard_max_order_usd=resolved_hard_max,
        min_position_usd=float(raw.get("min_position_usd", 15.0)),
        max_position_usd=float(raw.get("max_position_usd", 60.0)),
        max_positions_per_event=int(raw.get("max_positions_per_event", 1)),
        max_positions_per_region_day=int(raw.get("max_positions_per_region_day", 1)),
        max_event_exposure_usd=float(raw.get("max_event_exposure_usd", 60.0)),
        max_city_total_exposure_usd=float(raw.get("max_city_total_exposure_usd", 0.0)),
        max_new_trades_per_cycle=int(raw.get("max_new_trades_per_cycle", 5)),
        max_total_exposure_usd=float(raw.get("max_total_exposure_usd", 1200.0)),
        min_cash_reserve_usd=float(raw.get("min_cash_reserve_usd", 800.0)),
        mtm_drawdown_stop_pct=float(raw.get("mtm_drawdown_stop_pct", 0.18)),
        skip_edge_log_threshold=float(raw.get("skip_edge_log_threshold", 0.03)),
        execution_mode=raw_exec_mode,
        proxy_url=resolved_proxy_url,
        live_order_type=os.getenv("LIVE_ORDER_TYPE", str(raw.get("live_order_type", "FOK"))).strip().upper(),
        min_order_shares=float(raw.get("min_order_shares", 5.0)),
        max_order_usd=resolved_max_order,
        kill_switch=ks,
        daily_summary_hour=int(raw.get("daily_summary_hour", 22)),
        daily_summary_minute=int(raw.get("daily_summary_minute", 0)),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 25.0)),
        open_meteo_concurrency=int(raw.get("open_meteo_concurrency", 2)),
        clob_concurrency=int(raw.get("clob_concurrency", 8)),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        timezone_name=tz_name,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
