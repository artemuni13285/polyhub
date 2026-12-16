from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv


def mask_proxy_url(raw: str | None) -> str:
    """Return scheme://***@host:port with credentials masked (safe for logs)."""
    if not raw or not raw.strip():
        return ""
    try:
        parsed = urlparse(raw.strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        if not scheme or not host:
            return "***"
        if parsed.username or parsed.password:
            return f"{scheme}://***@{host}{port}"
        return f"{scheme}://{host}{port}"
    except Exception:
        return "***"


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_loss_pct: float = 0.20
    max_drawdown_pct: float = 0.25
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
class BotConfig:
    bot_id: str = "poly_sport"
    initial_balance_usd: float = 2000.0
    db_path: str = "data/sim_sport.db"

    odds_provider: str = "pinnacle_guest"  # "pinnacle_guest" | "the_odds_api"
    odds_api_key: str = ""
    the_odds_api_bookmakers: list[str] = field(
        default_factory=lambda: ["pinnacle", "betfair_ex_eu", "lowvig"]
    )
    odds_cache_ttl_seconds: int = 180
    sports: list[str] = field(
        default_factory=lambda: ["nba", "nhl", "soccer", "tennis", "ufc", "cs2"]
    )

    max_overround: float = 1.07
    min_minutes_to_start: int = 15
    max_hours_to_start: float = 72.0
    match_time_tolerance_hours: float = 6.0

    taker_fee_rate: float = 0.0125
    fee_schedule_rate: float = 0.05
    fee_schedule_exponent: float = 1.0
    clv_capture_window_minutes: float = 15.0
    max_spread: float = 0.04
    max_ask_slippage_abs: float = 0.025
    min_book_liquidity_usd: float = 150.0
    min_entry_price: float = 0.15
    max_entry_price: float = 0.85

    min_edge: float = 0.045
    max_suspect_edge: float = 0.25

    kelly_fraction: float = 0.25
    min_trade_usd: float = 10.0
    max_trade_usd: float = 45.0
    max_total_exposure_pct: float = 0.50
    max_new_trades_per_cycle: int = 5

    skip_log_cooldown_seconds: int = 3600
    max_skip_logs_per_cycle: int = 60

    scan_interval_seconds: int = 300
    resolve_interval_seconds: int = 180
    kill_switch_interval_seconds: int = 60

    sibling_copy_db_path: str = "/sibling_copy_data/sim_bots.db"

    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)

    http_timeout_seconds: float = 20.0
    proxy_url: str = ""
    clob_concurrency: int = 8
    timezone: str = "Asia/Tomsk"
    log_level: str = "INFO"


def load_config(config_path: str | Path = "config.json") -> BotConfig:
    load_dotenv(override=False)
    p = Path(config_path)
    raw: dict[str, Any] = {}
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))

    ks_raw = raw.get("kill_switch") if isinstance(raw.get("kill_switch"), dict) else {}
    tg_raw = raw.get("telegram") if isinstance(raw.get("telegram"), dict) else {}

    ks = KillSwitchConfig(
        max_daily_loss_pct=float(ks_raw.get("max_daily_loss_pct", 0.20)),
        max_drawdown_pct=float(ks_raw.get("max_drawdown_pct", 0.25)),
        max_consecutive_api_errors=int(ks_raw.get("max_consecutive_api_errors", 5)),
    )

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN") or str(tg_raw.get("bot_token") or "")
    tg_chat = os.getenv("TELEGRAM_CHAT_ID") or str(tg_raw.get("chat_id") or "")
    tg_enabled = bool(tg_raw.get("enabled", False)) and bool(tg_token and tg_chat)
    tg = TelegramConfig(
        enabled=tg_enabled,
        bot_token=tg_token,
        chat_id=tg_chat,
        notify_buys=bool(tg_raw.get("notify_buys", True)),
        notify_resolves=bool(tg_raw.get("notify_resolves", True)),
        notify_kill_switch=bool(tg_raw.get("notify_kill_switch", True)),
        daily_summary_hour=int(tg_raw.get("daily_summary_hour", 22)),
        daily_summary_minute=int(tg_raw.get("daily_summary_minute", 0)),
    )

    odds_api_key = (os.getenv("ODDS_API_KEY") or str(raw.get("odds_api_key") or "")).strip()
    proxy_url = (
        os.getenv("POLY_PROXY_URL")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip()
    odds_provider = str(os.getenv("ODDS_PROVIDER") or raw.get("odds_provider") or "pinnacle_guest").strip().lower()
    if odds_provider not in ("pinnacle_guest", "the_odds_api"):
        odds_provider = "pinnacle_guest"

    bookmakers_raw = raw.get("the_odds_api_bookmakers")
    bookmakers = (
        [str(b).strip().lower() for b in bookmakers_raw if str(b).strip()]
        if isinstance(bookmakers_raw, list)
        else ["pinnacle", "betfair_ex_eu", "lowvig"]
    )

    sports_raw = raw.get("sports")
    sports = (
        [str(s).strip().lower() for s in sports_raw if str(s).strip()]
        if isinstance(sports_raw, list)
        else ["nba", "nhl", "soccer", "tennis", "ufc", "cs2"]
    )

    return BotConfig(
        bot_id=str(raw.get("bot_id", "poly_sport")),
        initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
        db_path=str(raw.get("db_path", "data/sim_sport.db")),
        odds_provider=odds_provider,
        odds_api_key=odds_api_key,
        the_odds_api_bookmakers=bookmakers,
        odds_cache_ttl_seconds=int(raw.get("odds_cache_ttl_seconds", 180)),
        sports=sports,
        max_overround=float(raw.get("max_overround", 1.07)),
        min_minutes_to_start=int(raw.get("min_minutes_to_start", 15)),
        max_hours_to_start=float(raw.get("max_hours_to_start", 72.0)),
        match_time_tolerance_hours=float(raw.get("match_time_tolerance_hours", 6.0)),
        taker_fee_rate=float(raw.get("taker_fee_rate", 0.0125)),
        fee_schedule_rate=float(raw.get("fee_schedule_rate", 0.05)),
        fee_schedule_exponent=float(raw.get("fee_schedule_exponent", 1.0)),
        clv_capture_window_minutes=float(raw.get("clv_capture_window_minutes", 15.0)),
        max_spread=float(raw.get("max_spread", 0.04)),
        max_ask_slippage_abs=float(raw.get("max_ask_slippage_abs", 0.025)),
        min_book_liquidity_usd=float(raw.get("min_book_liquidity_usd", 150.0)),
        min_entry_price=float(raw.get("min_entry_price", 0.15)),
        max_entry_price=float(raw.get("max_entry_price", 0.85)),
        min_edge=float(raw.get("min_edge", 0.045)),
        max_suspect_edge=float(raw.get("max_suspect_edge", 0.25)),
        kelly_fraction=float(raw.get("kelly_fraction", 0.25)),
        min_trade_usd=float(raw.get("min_trade_usd", 10.0)),
        max_trade_usd=float(raw.get("max_trade_usd", 45.0)),
        max_total_exposure_pct=float(raw.get("max_total_exposure_pct", 0.50)),
        max_new_trades_per_cycle=int(raw.get("max_new_trades_per_cycle", 5)),
        skip_log_cooldown_seconds=int(raw.get("skip_log_cooldown_seconds", 3600)),
        max_skip_logs_per_cycle=int(raw.get("max_skip_logs_per_cycle", 60)),
        scan_interval_seconds=int(raw.get("scan_interval_seconds", 300)),
        resolve_interval_seconds=int(raw.get("resolve_interval_seconds", 180)),
        kill_switch_interval_seconds=int(raw.get("kill_switch_interval_seconds", 60)),
        sibling_copy_db_path=str(
            os.getenv("SIBLING_COPY_DB_PATH")
            or raw.get("sibling_copy_db_path")
            or "/sibling_copy_data/sim_bots.db"
        ),
        kill_switch=ks,
        telegram=tg,
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 20.0)),
        proxy_url=proxy_url,
        clob_concurrency=int(raw.get("clob_concurrency", 8)),
        timezone=str(os.getenv("TZ") or raw.get("timezone") or "Asia/Tomsk"),
        log_level=str(os.getenv("LOG_LEVEL") or raw.get("log_level") or "INFO").upper(),
    )
