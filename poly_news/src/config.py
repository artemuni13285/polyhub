from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

DEFAULT_MAX_DAYS_TO_RESOLUTION = 30.0


@dataclass(slots=True)
class VertexConfig:
    project_id: str = ""
    location: str = "global"
    credentials_path: str = ""
    stage1_model: str = "gemini-3-flash-preview"
    stage1_fallback_models: list[str] = field(default_factory=lambda: ["gemini-3.7-flash", "gemini-3.8-flash"])
    stage2_model: str = "gemini-3-flash-preview"
    stage2_fallback_models: list[str] = field(default_factory=lambda: ["gemini-3.1-pro-preview"])
    stage1_thinking_budget: int = 0
    stage2_thinking_budget: int = 0
    temperature: float = 0.1
    timeout_seconds: float = 25.0
    max_llm_calls_per_day: int = 200
    stage1_min_confidence: float = 0.80
    stage1_min_prelim_edge: float = 0.10
    input_cost_per_1m_usd: float = 0.15
    output_cost_per_1m_usd: float = 0.60
    grounding_cost_per_call_usd: float = 0.035


@dataclass(slots=True)
class ExecutionConfig:
    execution_delay_seconds: float = 5.0
    max_spread: float = 0.06
    max_ask_slippage_abs: float = 0.03
    taker_fee_rate: float = 0.0125
    kelly_fraction: float = 0.25
    min_position_usd: float = 15.0
    max_position_usd: float = 60.0
    max_positions_per_condition: int = 1
    max_total_exposure_usd: float = 1200.0
    min_cash_reserve_usd: float = 800.0
    confirmed_min_prob: float = 0.92
    confirmed_max_vwap: float = 0.90
    confirmed_min_net_edge: float = 0.05
    catalyst_min_vwap: float = 0.12
    catalyst_max_vwap: float = 0.85
    catalyst_min_net_edge: float = 0.12
    tp_bid_margin: float = 0.03
    tp_min_net_profit_pct: float = 0.20


@dataclass(slots=True)
class KillSwitchConfig:
    max_daily_realized_loss_usd: float = 100.0
    max_realized_drawdown_pct: float = 0.15
    max_consecutive_api_errors: int = 5


@dataclass(slots=True)
class FeedSource:
    id: str
    name: str
    category: str
    url: str
    tier: int = 2
    enabled: bool = True


@dataclass(slots=True)
class BotConfig:
    bot_id: str = "poly_news"
    initial_balance_usd: float = 2000.0
    db_path: str = "data/sim_news.db"
    feeds_path: str = "feeds.json"

    index_refresh_interval_seconds: int = 900
    feed_poll_interval_seconds: int = 60
    exit_check_interval_seconds: int = 900
    kill_switch_interval_seconds: int = 60

    gamma_max_markets_fetch: int = 2000
    gamma_page_size: int = 100
    min_market_liquidity_usd: float = 2000.0
    min_market_volume_usd: float = 10000.0
    min_yes_price: float = 0.06
    max_yes_price: float = 0.94
    max_days_to_resolution: float = DEFAULT_MAX_DAYS_TO_RESOLUTION

    max_article_age_minutes: int = 90
    max_entries_per_feed: int = 40
    feed_timeout_seconds: float = 12.0
    feed_concurrency: int = 10

    min_rare_entity_matches: int = 2
    min_bm25_score: float = 4.5
    max_candidate_markets_per_article: int = 2
    market_cooldown_minutes: int = 45

    vertex: VertexConfig = field(default_factory=VertexConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    kill_switch: KillSwitchConfig = field(default_factory=KillSwitchConfig)

    daily_summary_hour: int = 22
    daily_summary_minute: int = 0
    http_timeout_seconds: float = 20.0
    clob_concurrency: int = 8

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timezone_name: str = "Asia/Tomsk"

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone_name)
        except Exception:
            return ZoneInfo("UTC")


def _resolve_path(base_dir: Path, raw: str) -> str:
    if not raw:
        return ""
    p = Path(raw)
    if p.is_absolute():
        return str(p)
    return str((base_dir / p).resolve())


def load_config(config_path: str | Path = "config.json", env_path: str | Path | None = None) -> BotConfig:
    cfg_file = Path(config_path).resolve()
    base_dir = cfg_file.parent

    if env_path is not None:
        load_dotenv(env_path, override=False)
    else:
        local_env = base_dir / ".env"
        if local_env.exists():
            load_dotenv(local_env, override=False)
        else:
            load_dotenv(override=False)

    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    v_raw = raw.get("vertex") or {}
    e_raw = raw.get("execution") or {}
    k_raw = raw.get("kill_switch") or {}

    creds_env = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    creds_path = _resolve_path(base_dir, creds_env) if creds_env else ""

    vertex = VertexConfig(
        project_id=os.getenv("GOOGLE_CLOUD_PROJECT", str(v_raw.get("project_id", ""))).strip(),
        location=os.getenv("VERTEX_LOCATION", str(v_raw.get("location", "global"))).strip() or "global",
        credentials_path=creds_path,
        stage1_model=str(v_raw.get("stage1_model", "gemini-3-flash-preview")),
        stage1_fallback_models=list(v_raw.get("stage1_fallback_models", ["gemini-3.7-flash", "gemini-3.8-flash"])),
        stage2_model=str(v_raw.get("stage2_model", "gemini-3-flash-preview")),
        stage2_fallback_models=list(v_raw.get("stage2_fallback_models", ["gemini-3.1-pro-preview"])),
        stage1_thinking_budget=int(v_raw.get("stage1_thinking_budget", 0)),
        stage2_thinking_budget=int(v_raw.get("stage2_thinking_budget", 0)),
        temperature=float(v_raw.get("temperature", 0.1)),
        timeout_seconds=float(v_raw.get("timeout_seconds", 25.0)),
        max_llm_calls_per_day=int(v_raw.get("max_llm_calls_per_day", 200)),
        stage1_min_confidence=float(v_raw.get("stage1_min_confidence", 0.80)),
        stage1_min_prelim_edge=float(v_raw.get("stage1_min_prelim_edge", 0.10)),
        input_cost_per_1m_usd=float(v_raw.get("input_cost_per_1m_usd", 0.15)),
        output_cost_per_1m_usd=float(v_raw.get("output_cost_per_1m_usd", 0.60)),
        grounding_cost_per_call_usd=float(v_raw.get("grounding_cost_per_call_usd", 0.035)),
    )

    execution = ExecutionConfig(
        execution_delay_seconds=float(e_raw.get("execution_delay_seconds", 5.0)),
        max_spread=float(e_raw.get("max_spread", 0.06)),
        max_ask_slippage_abs=float(e_raw.get("max_ask_slippage_abs", 0.03)),
        taker_fee_rate=float(e_raw.get("taker_fee_rate", 0.0125)),
        kelly_fraction=float(e_raw.get("kelly_fraction", 0.25)),
        min_position_usd=float(e_raw.get("min_position_usd", 15.0)),
        max_position_usd=float(e_raw.get("max_position_usd", 60.0)),
        max_positions_per_condition=int(e_raw.get("max_positions_per_condition", 1)),
        max_total_exposure_usd=float(e_raw.get("max_total_exposure_usd", 1200.0)),
        min_cash_reserve_usd=float(e_raw.get("min_cash_reserve_usd", 800.0)),
        confirmed_min_prob=float(e_raw.get("confirmed_min_prob", 0.92)),
        confirmed_max_vwap=float(e_raw.get("confirmed_max_vwap", 0.90)),
        confirmed_min_net_edge=float(e_raw.get("confirmed_min_net_edge", 0.05)),
        catalyst_min_vwap=float(e_raw.get("catalyst_min_vwap", 0.12)),
        catalyst_max_vwap=float(e_raw.get("catalyst_max_vwap", 0.85)),
        catalyst_min_net_edge=float(e_raw.get("catalyst_min_net_edge", 0.12)),
        tp_bid_margin=float(e_raw.get("tp_bid_margin", 0.03)),
        tp_min_net_profit_pct=float(e_raw.get("tp_min_net_profit_pct", 0.20)),
    )

    kill_switch = KillSwitchConfig(
        max_daily_realized_loss_usd=float(k_raw.get("max_daily_realized_loss_usd", 100.0)),
        max_realized_drawdown_pct=float(k_raw.get("max_realized_drawdown_pct", 0.15)),
        max_consecutive_api_errors=int(k_raw.get("max_consecutive_api_errors", 5)),
    )

    return BotConfig(
        bot_id=str(raw.get("bot_id", "poly_news")),
        initial_balance_usd=float(raw.get("initial_balance_usd", 2000.0)),
        db_path=_resolve_path(base_dir, str(raw.get("db_path", "data/sim_news.db"))),
        feeds_path=_resolve_path(base_dir, str(raw.get("feeds_path", "feeds.json"))),
        index_refresh_interval_seconds=int(raw.get("index_refresh_interval_seconds", 900)),
        feed_poll_interval_seconds=int(raw.get("feed_poll_interval_seconds", 60)),
        exit_check_interval_seconds=int(raw.get("exit_check_interval_seconds", 900)),
        kill_switch_interval_seconds=int(raw.get("kill_switch_interval_seconds", 60)),
        gamma_max_markets_fetch=int(raw.get("gamma_max_markets_fetch", 2000)),
        gamma_page_size=int(raw.get("gamma_page_size", 100)),
        min_market_liquidity_usd=float(raw.get("min_market_liquidity_usd", 2000.0)),
        min_market_volume_usd=float(raw.get("min_market_volume_usd", 10000.0)),
        min_yes_price=float(raw.get("min_yes_price", 0.06)),
        max_yes_price=float(raw.get("max_yes_price", 0.94)),
        max_days_to_resolution=float(
            os.getenv("MAX_DAYS_TO_RESOLUTION", "").strip()
            or raw.get("max_days_to_resolution", DEFAULT_MAX_DAYS_TO_RESOLUTION)
        ),
        max_article_age_minutes=int(raw.get("max_article_age_minutes", 90)),
        max_entries_per_feed=int(raw.get("max_entries_per_feed", 40)),
        feed_timeout_seconds=float(raw.get("feed_timeout_seconds", 12.0)),
        feed_concurrency=int(raw.get("feed_concurrency", 10)),
        min_rare_entity_matches=int(raw.get("min_rare_entity_matches", 2)),
        min_bm25_score=float(raw.get("min_bm25_score", 4.5)),
        max_candidate_markets_per_article=int(raw.get("max_candidate_markets_per_article", 2)),
        market_cooldown_minutes=int(raw.get("market_cooldown_minutes", 45)),
        vertex=vertex,
        execution=execution,
        kill_switch=kill_switch,
        daily_summary_hour=int(raw.get("daily_summary_hour", 22)),
        daily_summary_minute=int(raw.get("daily_summary_minute", 0)),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 20.0)),
        clob_concurrency=int(raw.get("clob_concurrency", 8)),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip("<>"),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        timezone_name=os.getenv("TIMEZONE", "Asia/Tomsk").strip() or "Asia/Tomsk",
    )


def load_feeds(feeds_path: str | Path) -> list[FeedSource]:
    raw = json.loads(Path(feeds_path).read_text(encoding="utf-8"))
    out: list[FeedSource] = []
    for item in raw:
        if not item.get("enabled", True):
            continue
        out.append(
            FeedSource(
                id=str(item["id"]),
                name=str(item["name"]),
                category=str(item.get("category", "general")),
                url=str(item["url"]),
                tier=int(item.get("tier", 2)),
                enabled=bool(item.get("enabled", True)),
            )
        )
    return out
