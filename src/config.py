from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

DEFAULT_MAX_DAYS_TO_RESOLUTION = 30.0
DEFAULT_MAX_OPEN_POSITIONS_PER_WHALE = 5
DEFAULT_MAX_BUYS_PER_MARKET = 2
DEFAULT_MARKET_DEDUP_COOLDOWN_SEC = 90.0
DEFAULT_WHALE_CAP_LOG_THROTTLE_SEC = 1200.0  # 20 minutes per (whale, condition_id)
DEFAULT_MAX_NEGATIVE_SLIPPAGE_PCT = 0.25  # -25% max negative deviation from whale_price
DEFAULT_MAX_RELATIVE_SPREAD_PCT = 0.08  # 8% max (ask - bid) / mid
DEFAULT_MM_WINDOW_SEC = 60.0  # bilateral market-maker detection window
DEFAULT_MM_COOLDOWN_SEC = 900.0  # 15 min per-(wallet, condition) cooldown after MM detection
DEFAULT_MM_WALLET_COOLDOWN_SEC = 300.0  # 5 min wallet-level cooldown after MM detection
DEFAULT_MAX_EVENT_EXPOSURE_PCT = 0.06  # 6% max open exposure per correlated event_slug / negRiskMarketID
DEFAULT_MAX_POSITIONS_PER_WHALE_PER_EVENT = 0  # 0 = disabled (Live uses 1 to prevent same-whale double bets on one match)
DEFAULT_WHALE_EVENT_COOLDOWN_HOURS = 0.0  # 0 = OPEN-only (Live uses 24.0h window per whale+event_slug)
DEFAULT_WHALE_DAILY_LOSS_LIMIT_PCT = 0.0  # 0 = disabled (Live uses 4.5% of equity over rolling 24h)
DEFAULT_WHALE_CONSECUTIVE_LOSS_LIMIT = 0  # 0 = disabled (Live uses 3 consecutive losses in 24h)
DEFAULT_WHALE_COOLDOWN_HOURS = 20.0  # Auto-pause duration for a single whale when whale_daily_stop trips
DEFAULT_WHALE_CONVICTION_MIN_MULT = 0.50
DEFAULT_WHALE_CONVICTION_MAX_MULT = 1.00
DEFAULT_WHALE_CONVICTION_DUST_RATIO = 0.25
DEFAULT_WHALE_CONVICTION_MIN_SAMPLES = 5
DEFAULT_WHALE_CONVICTION_WINDOW = 40


@dataclass(slots=True)
class WalletConfig:
    address: str
    label: str = ""
    is_active: bool = True
    category: str = ""
    is_market_maker: bool = False
    # Hold-to-resolve: when True, whale SELL signals never close our copy position
    # (logged as SKIP_HOLD_TO_RESOLVE). None -> inherit BotConfig.ignore_whale_sells.
    ignore_whale_sells: bool | None = None
    # Optional per-whale execution & signal price corridor (None -> inherit global BotConfig bounds).
    min_whale_price: float | None = None
    max_whale_price: float | None = None


@dataclass(slots=True)
class BotConfig:
    bot_id: str = "poly_copy"
    config_path: str = "config.json"
    db_path: str = "data/sim_bots.db"
    sibling_sport_db_path: str = "/sibling_sport_data/sim_sport.db"
    log_level: str = "INFO"

    # Bankroll & sizing
    initial_balance_usd: float = 2000.0
    sizing_mode: str = "fixed"  # "percent" (Auto-Compounding, no upper USD cap) | "fixed" (legacy)
    trade_size_pct: float = 0.03
    max_usd_per_market_pct: float = 0.03
    max_total_open_pct: float = 0.60
    min_cash_reserve_pct: float = 0.40
    min_order_usd: float = 5.0
    min_order_max_equity_pct: float = 0.05
    hard_max_order_usd: float | None = None
    trade_size_usd: float = 40.0
    max_market_exposure_usd: float = 80.0
    max_buys_per_market: int = DEFAULT_MAX_BUYS_PER_MARKET
    max_usd_per_market: float | None = None
    market_dedup_cooldown_sec: float = DEFAULT_MARKET_DEDUP_COOLDOWN_SEC
    max_total_open_usd: float = 1400.0
    min_cash_reserve_usd: float = 600.0
    max_open_positions_per_whale: int = DEFAULT_MAX_OPEN_POSITIONS_PER_WHALE
    whale_cap_log_throttle_sec: float = DEFAULT_WHALE_CAP_LOG_THROTTLE_SEC

    # Whale signal filters & entry guards (P0-1 / P1-6)
    min_whale_trade_usd: float = 200.0
    min_whale_price: float = 0.10
    max_whale_price: float = 0.88
    max_days_to_resolution: float = DEFAULT_MAX_DAYS_TO_RESOLUTION
    max_negative_slippage_pct: float = DEFAULT_MAX_NEGATIVE_SLIPPAGE_PCT
    max_relative_spread_pct: float = DEFAULT_MAX_RELATIVE_SPREAD_PCT
    mm_window_sec: float = DEFAULT_MM_WINDOW_SEC
    mm_cooldown_sec: float = DEFAULT_MM_COOLDOWN_SEC
    mm_wallet_cooldown_sec: float = DEFAULT_MM_WALLET_COOLDOWN_SEC
    max_event_exposure_pct: float = DEFAULT_MAX_EVENT_EXPOSURE_PCT
    max_positions_per_whale_per_event: int = DEFAULT_MAX_POSITIONS_PER_WHALE_PER_EVENT
    whale_event_cooldown_hours: float = DEFAULT_WHALE_EVENT_COOLDOWN_HOURS
    whale_daily_loss_limit_pct: float = DEFAULT_WHALE_DAILY_LOSS_LIMIT_PCT
    whale_consecutive_loss_limit: int = DEFAULT_WHALE_CONSECUTIVE_LOSS_LIMIT
    whale_cooldown_hours: float = DEFAULT_WHALE_COOLDOWN_HOURS
    enable_whale_conviction_sizing: bool = True
    whale_conviction_min_mult: float = DEFAULT_WHALE_CONVICTION_MIN_MULT
    whale_conviction_max_mult: float = DEFAULT_WHALE_CONVICTION_MAX_MULT
    whale_conviction_dust_ratio: float = DEFAULT_WHALE_CONVICTION_DUST_RATIO
    whale_conviction_min_samples: int = DEFAULT_WHALE_CONVICTION_MIN_SAMPLES
    whale_conviction_window: int = DEFAULT_WHALE_CONVICTION_WINDOW

    # Execution simulation & Live contour
    execution_mode: str = "PAPER"  # PAPER | LIVE_DRY_RUN | MICRO_LIVE
    proxy_url: str = ""
    live_order_type: str = "FOK"
    min_sell_shares: float = 5.0
    max_sell_slippage_pct: float = 5.0
    block_sell_on_high_slippage: bool = False
    max_order_usd: float | None = None
    max_order_pct: float | None = None
    reaction_delay_sec: float = 8.0
    max_slippage_pct: float = 4.0
    max_slippage_abs: float = 0.03
    fee_rate: float = 0.0125

    # Loop intervals
    poll_interval_sec: float = 18.0
    wallet_poll_delay_sec: float = 0.4
    resolution_check_interval_sec: float = 180.0
    kill_switch_check_interval_sec: float = 60.0
    reconcile_interval_sec: float = 300.0
    reconcile_cash_drift_min_usd: float = 1.0
    reconcile_cash_drift_pct: float = 0.01
    reconcile_dust_shares: float = 0.01
    sell_retry_backoffs_sec: tuple[float, ...] = (10.0, 30.0, 60.0)
    sell_retry_max_attempts: int = 4
    max_catchup_sec: int = 120

    # Risk kill-switch
    daily_loss_limit_pct: float = 5.0
    max_drawdown_pct: float = 15.0
    max_consecutive_api_errors: int = 5
    ks_debounce_fact_drawdown: bool = False

    # Telegram & scheduling
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timezone: str = "Asia/Tomsk"
    daily_report_hour: int = 22
    daily_report_minute: int = 0

    # Global default for per-wallet `ignore_whale_sells` (hold copy positions to resolution)
    ignore_whale_sells: bool = False

    # Wallets configured in config.json / TRACKED_WALLETS env
    tracked_wallets: list[WalletConfig] = field(default_factory=list)

    def wallet_ignores_sells(self, address: str) -> bool:
        """Return True when whale SELL signals for `address` must be ignored (hold to resolution)."""
        addr = (address or "").strip().lower()
        for w in self.tracked_wallets:
            if w.address == addr:
                if w.ignore_whale_sells is not None:
                    return bool(w.ignore_whale_sells)
                break
        return bool(self.ignore_whale_sells)

    def wallet_price_bounds(self, address: str) -> tuple[float, float]:
        """Return effective `(min_price, max_price)` for `address` with fallback to global bounds."""
        addr = (address or "").strip().lower()
        lo = float(self.min_whale_price)
        hi = float(self.max_whale_price)
        for w in self.tracked_wallets:
            if w.address == addr:
                if w.min_whale_price is not None:
                    lo = float(w.min_whale_price)
                if w.max_whale_price is not None:
                    hi = float(w.max_whale_price)
                break
        return lo, hi

    @property
    def effective_max_usd_per_market(self) -> float:
        """Hard USD cap per single market (defaults to 2 * trade_size_usd if not explicitly set)."""
        if self.max_usd_per_market is not None and self.max_usd_per_market > 0.0:
            return float(self.max_usd_per_market)
        return round(2.0 * float(self.trade_size_usd), 2)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw.strip())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _coerce_bool(raw: Any) -> bool:
    """Strictly coerce JSON/env truthy values (\"false\" string must be False, unlike bool(\"false\"))."""
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


def _parse_wallets_json(raw_wallets: Any) -> list[WalletConfig]:
    result: list[WalletConfig] = []
    if not isinstance(raw_wallets, list):
        return result
    for item in raw_wallets:
        if isinstance(item, str):
            addr = item.strip().lower()
            if addr.startswith("0x") and len(addr) == 42:
                result.append(WalletConfig(address=addr, label=addr[:10]))
        elif isinstance(item, dict):
            addr = str(item.get("address", "")).strip().lower()
            if addr.startswith("0x") and len(addr) == 42:
                label = str(item.get("label", "")).strip() or addr[:10]
                is_active = bool(item.get("is_active", True))
                category = str(item.get("category", "")).strip()
                is_mm = bool(item.get("is_market_maker", False))
                raw_ignore = item.get("ignore_whale_sells")
                ignore_sells = None if raw_ignore is None else _coerce_bool(raw_ignore)
                raw_min_px = item.get("min_whale_price")
                raw_max_px = item.get("max_whale_price")
                min_px = (
                    float(raw_min_px)
                    if raw_min_px is not None and str(raw_min_px).strip() != ""
                    else None
                )
                max_px = (
                    float(raw_max_px)
                    if raw_max_px is not None and str(raw_max_px).strip() != ""
                    else None
                )
                result.append(
                    WalletConfig(
                        address=addr,
                        label=label,
                        is_active=is_active,
                        category=category,
                        is_market_maker=is_mm,
                        ignore_whale_sells=ignore_sells,
                        min_whale_price=min_px,
                        max_whale_price=max_px,
                    )
                )
    return result


def _parse_wallets_env(raw: str) -> list[WalletConfig]:
    result: list[WalletConfig] = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            addr_part, label_part = chunk.split(":", 1)
            addr = addr_part.strip().lower()
            label = label_part.strip() or addr[:10]
        else:
            addr = chunk.lower()
            label = addr[:10]
        if addr.startswith("0x") and len(addr) == 42:
            result.append(WalletConfig(address=addr, label=label, is_active=True))
    return result


def load_config(config_path: str | None = None) -> BotConfig:
    load_dotenv(override=False)

    resolved_path = Path(config_path or os.getenv("CONFIG_PATH", "config.json"))
    raw_cfg: dict[str, Any] = {}
    if resolved_path.exists():
        with resolved_path.open("r", encoding="utf-8") as fh:
            raw_cfg = json.load(fh)

    wallets = _parse_wallets_json(raw_cfg.get("tracked_wallets", []))
    env_wallets = os.getenv("TRACKED_WALLETS", "").strip()
    if env_wallets:
        wallets = _parse_wallets_env(env_wallets)

    raw_max_usd_per_market = raw_cfg.get("max_usd_per_market")
    env_max_usd_per_market = os.getenv("MAX_USD_PER_MARKET", "").strip()
    if env_max_usd_per_market:
        resolved_max_usd_per_market: float | None = float(env_max_usd_per_market)
    elif raw_max_usd_per_market is not None:
        resolved_max_usd_per_market = float(raw_max_usd_per_market)
    else:
        resolved_max_usd_per_market = None

    resolved_trade_size = _env_float(
        "TRADE_SIZE_USD", float(raw_cfg.get("trade_size_usd", 40.0))
    )
    default_legacy_market_cap = (
        resolved_max_usd_per_market
        if resolved_max_usd_per_market is not None
        else round(2.0 * resolved_trade_size, 2)
    )

    raw_exec_mode = os.getenv(
        "EXECUTION_MODE",
        str(raw_cfg.get("execution_mode", "PAPER")),
    ).strip().upper()
    if raw_exec_mode in ("LIVE", "MICRO-LIVE", "MICROLIVE"):
        raw_exec_mode = "MICRO_LIVE"
    elif raw_exec_mode in ("DRY_RUN", "DRY-RUN", "LIVE-DRY-RUN"):
        raw_exec_mode = "LIVE_DRY_RUN"
    if raw_exec_mode != "PAPER":
        dry_raw = os.getenv("LIVE_DRY_RUN", "true").strip().lower()
        if dry_raw in ("0", "false", "no", "off"):
            raw_exec_mode = "MICRO_LIVE"
        else:
            raw_exec_mode = "LIVE_DRY_RUN"
    resolved_proxy_url = (
        os.getenv("POLY_PROXY_URL")
        or str(raw_cfg.get("proxy_url", ""))
    ).strip()

    raw_hard_max = raw_cfg.get("hard_max_order_usd")
    env_hard_max = os.getenv("HARD_MAX_ORDER_USD", "").strip()
    if env_hard_max:
        resolved_hard_max: float | None = float(env_hard_max) if float(env_hard_max) > 0 else None
    elif raw_hard_max is not None and float(raw_hard_max) > 0:
        resolved_hard_max = float(raw_hard_max)
    else:
        resolved_hard_max = None

    raw_max_order = raw_cfg.get("max_order_usd")
    env_max_order = os.getenv("MAX_ORDER_USD", "").strip()
    if env_max_order:
        resolved_max_order: float | None = float(env_max_order) if float(env_max_order) > 0 else None
    elif raw_max_order is not None and float(raw_max_order) > 0:
        resolved_max_order = float(raw_max_order)
    else:
        resolved_max_order = None

    raw_max_order_pct = raw_cfg.get("max_order_pct")
    env_max_order_pct = os.getenv("MAX_ORDER_PCT", "").strip()
    if env_max_order_pct:
        resolved_max_order_pct: float | None = (
            float(env_max_order_pct) if float(env_max_order_pct) > 0 else None
        )
    elif raw_max_order_pct is not None and str(raw_max_order_pct).strip() != "" and float(raw_max_order_pct) > 0:
        resolved_max_order_pct = float(raw_max_order_pct)
    else:
        resolved_max_order_pct = None

    resolved_sizing_mode = os.getenv(
        "SIZING_MODE", str(raw_cfg.get("sizing_mode", "fixed"))
    ).strip().lower()
    if resolved_sizing_mode not in ("percent", "fixed"):
        resolved_sizing_mode = "fixed"

    resolved_trade_size_pct = _env_float(
        "TRADE_SIZE_PCT", float(raw_cfg.get("trade_size_pct", 0.03))
    )
    resolved_max_usd_per_market_pct = _env_float(
        "MAX_USD_PER_MARKET_PCT",
        float(raw_cfg.get("max_usd_per_market_pct", resolved_trade_size_pct)),
    )

    return BotConfig(
        bot_id=os.getenv("BOT_ID", str(raw_cfg.get("bot_id", "poly_copy"))).strip(),
        config_path=str(resolved_path),
        db_path=os.getenv("DB_PATH", str(raw_cfg.get("db_path", "data/sim_bots.db"))).strip(),
        sibling_sport_db_path=os.getenv(
            "SIBLING_SPORT_DB_PATH",
            str(raw_cfg.get("sibling_sport_db_path", "/sibling_sport_data/sim_sport.db")),
        ).strip(),
        log_level=os.getenv("LOG_LEVEL", str(raw_cfg.get("log_level", "INFO"))).strip().upper(),
        execution_mode=raw_exec_mode,
        proxy_url=resolved_proxy_url,
        live_order_type=os.getenv(
            "LIVE_ORDER_TYPE", str(raw_cfg.get("live_order_type", "FOK"))
        ).strip().upper(),
        min_sell_shares=_env_float(
            "MIN_SELL_SHARES", float(raw_cfg.get("min_sell_shares", 5.0))
        ),
        max_sell_slippage_pct=_env_float(
            "MAX_SELL_SLIPPAGE_PCT", float(raw_cfg.get("max_sell_slippage_pct", 5.0))
        ),
        block_sell_on_high_slippage=bool(
            raw_cfg.get("block_sell_on_high_slippage", False)
        ),
        max_order_usd=resolved_max_order,
        max_order_pct=resolved_max_order_pct,
        initial_balance_usd=_env_float(
            "INITIAL_BALANCE_USD", float(raw_cfg.get("initial_balance_usd", 2000.0))
        ),
        sizing_mode=resolved_sizing_mode,
        trade_size_pct=resolved_trade_size_pct,
        max_usd_per_market_pct=resolved_max_usd_per_market_pct,
        max_total_open_pct=_env_float(
            "MAX_TOTAL_OPEN_PCT", float(raw_cfg.get("max_total_open_pct", 0.60))
        ),
        min_cash_reserve_pct=_env_float(
            "MIN_CASH_RESERVE_PCT", float(raw_cfg.get("min_cash_reserve_pct", 0.40))
        ),
        min_order_usd=_env_float(
            "MIN_ORDER_USD", float(raw_cfg.get("min_order_usd", 5.0))
        ),
        min_order_max_equity_pct=_env_float(
            "MIN_ORDER_MAX_EQUITY_PCT", float(raw_cfg.get("min_order_max_equity_pct", 0.05))
        ),
        hard_max_order_usd=resolved_hard_max,
        trade_size_usd=resolved_trade_size,
        max_market_exposure_usd=_env_float(
            "MAX_MARKET_EXPOSURE_USD",
            float(raw_cfg.get("max_market_exposure_usd", default_legacy_market_cap)),
        ),
        max_buys_per_market=_env_int(
            "MAX_BUYS_PER_MARKET",
            int(raw_cfg.get("max_buys_per_market", DEFAULT_MAX_BUYS_PER_MARKET)),
        ),
        max_usd_per_market=resolved_max_usd_per_market,
        market_dedup_cooldown_sec=_env_float(
            "MARKET_DEDUP_COOLDOWN_SEC",
            float(raw_cfg.get("market_dedup_cooldown_sec", DEFAULT_MARKET_DEDUP_COOLDOWN_SEC)),
        ),
        max_total_open_usd=_env_float(
            "MAX_TOTAL_OPEN_USD", float(raw_cfg.get("max_total_open_usd", 1400.0))
        ),
        min_cash_reserve_usd=_env_float(
            "MIN_CASH_RESERVE_USD", float(raw_cfg.get("min_cash_reserve_usd", 600.0))
        ),
        max_open_positions_per_whale=_env_int(
            "MAX_OPEN_POSITIONS_PER_WHALE",
            int(raw_cfg.get("max_open_positions_per_whale", DEFAULT_MAX_OPEN_POSITIONS_PER_WHALE)),
        ),
        whale_cap_log_throttle_sec=_env_float(
            "WHALE_CAP_LOG_THROTTLE_SEC",
            float(raw_cfg.get("whale_cap_log_throttle_sec", DEFAULT_WHALE_CAP_LOG_THROTTLE_SEC)),
        ),
        min_whale_trade_usd=_env_float(
            "MIN_WHALE_TRADE_USD", float(raw_cfg.get("min_whale_trade_usd", 200.0))
        ),
        min_whale_price=_env_float(
            "MIN_WHALE_PRICE", float(raw_cfg.get("min_whale_price", 0.10))
        ),
        max_whale_price=_env_float(
            "MAX_WHALE_PRICE", float(raw_cfg.get("max_whale_price", 0.88))
        ),
        max_days_to_resolution=_env_float(
            "MAX_DAYS_TO_RESOLUTION",
            float(raw_cfg.get("max_days_to_resolution", DEFAULT_MAX_DAYS_TO_RESOLUTION)),
        ),
        max_negative_slippage_pct=_env_float(
            "MAX_NEGATIVE_SLIPPAGE_PCT",
            float(raw_cfg.get("max_negative_slippage_pct", DEFAULT_MAX_NEGATIVE_SLIPPAGE_PCT)),
        ),
        max_relative_spread_pct=_env_float(
            "MAX_RELATIVE_SPREAD_PCT",
            float(raw_cfg.get("max_relative_spread_pct", DEFAULT_MAX_RELATIVE_SPREAD_PCT)),
        ),
        mm_window_sec=_env_float(
            "MM_WINDOW_SEC",
            float(raw_cfg.get("mm_window_sec", DEFAULT_MM_WINDOW_SEC)),
        ),
        mm_cooldown_sec=_env_float(
            "MM_COOLDOWN_SEC",
            float(raw_cfg.get("mm_cooldown_sec", DEFAULT_MM_COOLDOWN_SEC)),
        ),
        mm_wallet_cooldown_sec=_env_float(
            "MM_WALLET_COOLDOWN_SEC",
            float(raw_cfg.get("mm_wallet_cooldown_sec", DEFAULT_MM_WALLET_COOLDOWN_SEC)),
        ),
        max_event_exposure_pct=_env_float(
            "MAX_EVENT_EXPOSURE_PCT",
            float(raw_cfg.get("max_event_exposure_pct", DEFAULT_MAX_EVENT_EXPOSURE_PCT)),
        ),
        max_positions_per_whale_per_event=max(
            0,
            _env_int(
                "MAX_POSITIONS_PER_WHALE_PER_EVENT",
                int(
                    raw_cfg.get(
                        "max_positions_per_whale_per_event",
                        DEFAULT_MAX_POSITIONS_PER_WHALE_PER_EVENT,
                    )
                ),
            ),
        ),
        whale_event_cooldown_hours=max(
            0.0,
            _env_float(
                "WHALE_EVENT_COOLDOWN_HOURS",
                float(
                    raw_cfg.get(
                        "whale_event_cooldown_hours",
                        DEFAULT_WHALE_EVENT_COOLDOWN_HOURS,
                    )
                ),
            ),
        ),
        whale_daily_loss_limit_pct=max(
            0.0,
            _env_float(
                "WHALE_DAILY_LOSS_LIMIT_PCT",
                float(
                    raw_cfg.get(
                        "whale_daily_loss_limit_pct",
                        DEFAULT_WHALE_DAILY_LOSS_LIMIT_PCT,
                    )
                ),
            ),
        ),
        whale_consecutive_loss_limit=max(
            0,
            _env_int(
                "WHALE_CONSECUTIVE_LOSS_LIMIT",
                int(
                    raw_cfg.get(
                        "whale_consecutive_loss_limit",
                        DEFAULT_WHALE_CONSECUTIVE_LOSS_LIMIT,
                    )
                ),
            ),
        ),
        whale_cooldown_hours=max(
            0.0,
            _env_float(
                "WHALE_COOLDOWN_HOURS",
                float(
                    raw_cfg.get(
                        "whale_cooldown_hours",
                        DEFAULT_WHALE_COOLDOWN_HOURS,
                    )
                ),
            ),
        ),
        enable_whale_conviction_sizing=_env_bool(
            "ENABLE_WHALE_CONVICTION_SIZING",
            bool(raw_cfg.get("enable_whale_conviction_sizing", True)),
        ),
        whale_conviction_min_mult=_env_float(
            "WHALE_CONVICTION_MIN_MULT",
            float(raw_cfg.get("whale_conviction_min_mult", DEFAULT_WHALE_CONVICTION_MIN_MULT)),
        ),
        whale_conviction_max_mult=min(
            1.0,
            _env_float(
                "WHALE_CONVICTION_MAX_MULT",
                float(raw_cfg.get("whale_conviction_max_mult", DEFAULT_WHALE_CONVICTION_MAX_MULT)),
            ),
        ),
        whale_conviction_dust_ratio=_env_float(
            "WHALE_CONVICTION_DUST_RATIO",
            float(raw_cfg.get("whale_conviction_dust_ratio", DEFAULT_WHALE_CONVICTION_DUST_RATIO)),
        ),
        whale_conviction_min_samples=_env_int(
            "WHALE_CONVICTION_MIN_SAMPLES",
            int(raw_cfg.get("whale_conviction_min_samples", DEFAULT_WHALE_CONVICTION_MIN_SAMPLES)),
        ),
        whale_conviction_window=_env_int(
            "WHALE_CONVICTION_WINDOW",
            int(raw_cfg.get("whale_conviction_window", DEFAULT_WHALE_CONVICTION_WINDOW)),
        ),
        reaction_delay_sec=_env_float(
            "REACTION_DELAY_SEC", float(raw_cfg.get("reaction_delay_sec", 8.0))
        ),
        max_slippage_pct=_env_float(
            "MAX_SLIPPAGE_PCT", float(raw_cfg.get("max_slippage_pct", 4.0))
        ),
        max_slippage_abs=_env_float(
            "MAX_SLIPPAGE_ABS", float(raw_cfg.get("max_slippage_abs", 0.03))
        ),
        fee_rate=_env_float(
            "FEE_RATE", float(raw_cfg.get("fee_rate", 0.0125))
        ),
        poll_interval_sec=_env_float(
            "POLL_INTERVAL_SEC", float(raw_cfg.get("poll_interval_sec", 18.0))
        ),
        wallet_poll_delay_sec=_env_float(
            "WALLET_POLL_DELAY_SEC", float(raw_cfg.get("wallet_poll_delay_sec", 0.4))
        ),
        resolution_check_interval_sec=_env_float(
            "RESOLUTION_CHECK_INTERVAL_SEC",
            float(raw_cfg.get("resolution_check_interval_sec", 180.0)),
        ),
        kill_switch_check_interval_sec=_env_float(
            "KILL_SWITCH_CHECK_INTERVAL_SEC",
            float(raw_cfg.get("kill_switch_check_interval_sec", 60.0)),
        ),
        reconcile_interval_sec=_env_float(
            "RECONCILE_INTERVAL_SEC",
            float(raw_cfg.get("reconcile_interval_sec", 300.0)),
        ),
        reconcile_cash_drift_min_usd=_env_float(
            "RECONCILE_CASH_DRIFT_MIN_USD",
            float(raw_cfg.get("reconcile_cash_drift_min_usd", 1.0)),
        ),
        reconcile_cash_drift_pct=_env_float(
            "RECONCILE_CASH_DRIFT_PCT",
            float(raw_cfg.get("reconcile_cash_drift_pct", 0.01)),
        ),
        reconcile_dust_shares=_env_float(
            "RECONCILE_DUST_SHARES",
            float(raw_cfg.get("reconcile_dust_shares", 0.01)),
        ),
        sell_retry_max_attempts=_env_int(
            "SELL_RETRY_MAX_ATTEMPTS",
            int(raw_cfg.get("sell_retry_max_attempts", 4)),
        ),
        max_catchup_sec=_env_int(
            "MAX_CATCHUP_SEC", int(raw_cfg.get("max_catchup_sec", 120))
        ),
        daily_loss_limit_pct=_env_float(
            "DAILY_LOSS_LIMIT_PCT", float(raw_cfg.get("daily_loss_limit_pct", 5.0))
        ),
        max_drawdown_pct=_env_float(
            "MAX_DRAWDOWN_PCT", float(raw_cfg.get("max_drawdown_pct", 15.0))
        ),
        max_consecutive_api_errors=_env_int(
            "MAX_CONSECUTIVE_API_ERRORS", int(raw_cfg.get("max_consecutive_api_errors", 5))
        ),
        ks_debounce_fact_drawdown=_env_bool(
            "KS_DEBOUNCE_FACT_DRAWDOWN",
            _coerce_bool(raw_cfg.get("ks_debounce_fact_drawdown", False)),
        ),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        timezone=os.getenv("TIMEZONE", str(raw_cfg.get("timezone", "Asia/Tomsk"))).strip(),
        daily_report_hour=_env_int(
            "DAILY_REPORT_HOUR", int(raw_cfg.get("daily_report_hour", 22))
        ),
        daily_report_minute=_env_int(
            "DAILY_REPORT_MINUTE", int(raw_cfg.get("daily_report_minute", 0))
        ),
        ignore_whale_sells=_env_bool(
            "IGNORE_WHALE_SELLS", _coerce_bool(raw_cfg.get("ignore_whale_sells", False))
        ),
        tracked_wallets=wallets,
    )
