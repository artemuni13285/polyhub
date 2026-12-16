"""Configuration and strict ALLOWED_CHAT_IDS access control for poly_tg_hub."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class BotTarget:
    id: str
    name: str
    short_name: str
    emoji: str
    module_type: str
    db_path: str
    stations_path: str = ""
    execution_mode: str = ""  # Optional explicit mode: ""/"AUTO" | "MICRO_LIVE" | "LIVE_DRY_RUN" | "PAPER"


@dataclass(slots=True)
class HubConfig:
    bot_token: str = ""
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    hub_title: str = "PolyHub Control"
    env_badge: str = ""  # "" for Paper; "AUTO" / "[LIVE · MICRO-LIVE]" / "[LIVE · DRY-RUN]" for Live
    enabled_bots: tuple[str, ...] = field(default_factory=tuple)
    control_socket_path: str = "/run/poly_control/control.sock"
    control_bridge_secret: str = ""
    state_db_path: str = "data/state.db"
    watcher_interval_seconds: int = 10
    clob_cache_ttl_seconds: int = 15
    daily_summary_hour: int = 22
    daily_summary_minute: int = 0
    timezone: str = "Asia/Tomsk"
    http_timeout_seconds: float = 25.0
    critical_alert_max_retries: int = 5
    critical_alert_base_delay_seconds: float = 1.0
    log_level: str = "INFO"
    bots: tuple[BotTarget, ...] = field(default_factory=tuple)

    @property
    def is_live_hub(self) -> bool:
        badge_u = (self.env_badge or "").strip().upper()
        return (
            any(b.id.lower().startswith("live_") for b in self.bots)
            or badge_u == "AUTO"
            or badge_u.startswith("[LIVE")
        )

    def is_chat_allowed(self, chat_id: int | str | None) -> bool:
        """Strictly allow ONLY configured ALLOWED_CHAT_IDS. Empty allowlist rejects everyone."""
        if chat_id is None or not self.allowed_chat_ids:
            return False
        try:
            cid = int(str(chat_id).strip())
        except (TypeError, ValueError):
            return False
        return cid in self.allowed_chat_ids

    def get_bot(self, bot_id: str) -> BotTarget | None:
        for b in self.bots:
            if b.id == bot_id:
                return b
        return None


def parse_allowed_chat_ids(raw: str | list[Any] | None) -> frozenset[int]:
    if raw is None:
        return frozenset()
    items: list[Any]
    if isinstance(raw, list):
        items = raw
    else:
        items = [part.strip() for part in str(raw).replace(";", ",").split(",") if part.strip()]
    out: set[int] = set()
    for item in items:
        try:
            out.add(int(str(item).strip()))
        except (TypeError, ValueError):
            continue
    return frozenset(out)


def parse_enabled_bots(raw: str | list[Any] | tuple[Any, ...] | None) -> tuple[str, ...]:
    """Parse HUB_ENABLED_BOTS / config enabled_bots list into normalized lowercase tokens."""
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(x).strip().lower() for x in raw if str(x).strip()]
    else:
        items = [part.strip().lower() for part in str(raw).replace(";", ",").split(",") if part.strip()]
    seen: list[str] = []
    for it in items:
        if it not in seen:
            seen.append(it)
    return tuple(seen)


def bot_matches_enabled_filter(target: BotTarget, enabled_bots: tuple[str, ...]) -> bool:
    """Match BotTarget against HUB_ENABLED_BOTS tokens (supports both `poly_copy` and `live_poly_copy`)."""
    if not enabled_bots:
        return True
    allowed = set(enabled_bots)
    bid = target.id.strip().lower()
    mtype = target.module_type.strip().lower()
    stripped = bid[5:] if bid.startswith("live_") else bid
    return bid in allowed or mtype in allowed or stripped in allowed


def load_config(config_path: str | Path = "config.json") -> HubConfig:
    load_dotenv(override=False)
    p = Path(config_path)
    raw: dict[str, Any] = {}
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))

    token = (
        os.getenv("POLY_TG_HUB_TOKEN")
        or os.getenv("TG_BOT_TOKEN")
        or str(raw.get("bot_token") or "")
    ).strip()
    allowed_raw = os.getenv("ALLOWED_CHAT_IDS")
    if allowed_raw is None:
        allowed_raw = os.getenv("TG_CHAT_ID")
    if allowed_raw is None:
        allowed_raw = raw.get("allowed_chat_ids")
    allowed_ids = parse_allowed_chat_ids(allowed_raw)
    hub_title = str(os.getenv("HUB_TITLE") or raw.get("hub_title") or "PolyHub Control").strip()
    env_badge = str(os.getenv("HUB_ENV_BADGE") or raw.get("env_badge") or "").strip()

    enabled_env = os.getenv("HUB_ENABLED_BOTS")
    if enabled_env is not None and enabled_env.strip():
        enabled_bots = parse_enabled_bots(enabled_env)
    else:
        enabled_bots = parse_enabled_bots(raw.get("enabled_bots"))

    bots: list[BotTarget] = []
    for item in raw.get("bots") or []:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False:
            continue
        target = BotTarget(
            id=str(item["id"]),
            name=str(item.get("name") or item["id"]),
            short_name=str(item.get("short_name") or item.get("name") or item["id"]),
            emoji=str(item.get("emoji") or "🤖"),
            module_type=str(item.get("module_type") or item["id"]),
            db_path=str(item["db_path"]),
            stations_path=str(item.get("stations_path") or ""),
            execution_mode=str(item.get("execution_mode") or "").strip().upper(),
        )
        if bot_matches_enabled_filter(target, enabled_bots):
            bots.append(target)

    return HubConfig(
        bot_token=token,
        allowed_chat_ids=allowed_ids,
        hub_title=hub_title,
        env_badge=env_badge,
        enabled_bots=enabled_bots,
        control_socket_path=str(
            os.getenv("CONTROL_SOCKET_PATH")
            or raw.get("control_socket_path")
            or "/run/poly_control/control.sock"
        ).strip(),
        control_bridge_secret=str(
            os.getenv("CONTROL_BRIDGE_SECRET") or raw.get("control_bridge_secret") or ""
        ).strip(),
        state_db_path=str(os.getenv("STATE_DB_PATH") or raw.get("state_db_path") or "data/state.db"),
        watcher_interval_seconds=max(3, int(raw.get("watcher_interval_seconds", 10))),
        clob_cache_ttl_seconds=max(5, int(raw.get("clob_cache_ttl_seconds", 15))),
        daily_summary_hour=int(raw.get("daily_summary_hour", 22)),
        daily_summary_minute=int(raw.get("daily_summary_minute", 0)),
        timezone=str(os.getenv("TZ") or raw.get("timezone") or "Asia/Tomsk"),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 25.0)),
        critical_alert_max_retries=max(1, int(raw.get("critical_alert_max_retries", 5))),
        critical_alert_base_delay_seconds=max(0.0, float(raw.get("critical_alert_base_delay_seconds", 1.0))),
        log_level=str(os.getenv("LOG_LEVEL") or raw.get("log_level") or "INFO").upper(),
        bots=tuple(bots),
    )
