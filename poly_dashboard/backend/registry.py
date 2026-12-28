from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = BASE_DIR / "bots_registry.json"

BOT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
ALLOWED_ENVS = frozenset({"paper", "live"})


def normalize_env(raw: str | None) -> str:
    val = str(raw or "paper").strip().lower()
    return val if val in ALLOWED_ENVS else "paper"


def parse_hidden_bots(raw: str | Iterable[str] | None = None) -> frozenset[str]:
    """Parse DASHBOARD_HIDDEN_BOTS (comma-separated ids or module_types) into normalized tokens."""
    if raw is None:
        raw = os.getenv("DASHBOARD_HIDDEN_BOTS", "")
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = [str(item) for item in raw]
    return frozenset(tok.strip().lower() for tok in items if str(tok).strip())


def is_bot_hidden(
    bot_or_id: dict[str, Any] | str | None,
    hidden_bots: frozenset[str] | Iterable[str] | str | None = None,
) -> bool:
    """Return True if bot dict or bot_id matches DASHBOARD_HIDDEN_BOTS (by id, module_type, or live_ base id)."""
    hidden = (
        hidden_bots
        if isinstance(hidden_bots, frozenset)
        else parse_hidden_bots(hidden_bots)
    )
    if not hidden or not bot_or_id:
        return False
    if isinstance(bot_or_id, dict):
        bid = str(bot_or_id.get("id") or "").strip().lower()
        mtype = str(bot_or_id.get("module_type") or "").strip().lower()
    else:
        bid = str(bot_or_id).strip().lower()
        mtype = ""
    base_id = bid[5:] if bid.startswith("live_") else bid
    if bid and bid in hidden:
        return True
    if mtype and mtype in hidden:
        return True
    if base_id and base_id in hidden:
        return True
    return False

NEW_BOT_TEMPLATE: dict[str, Any] = {
    "id": "avito_radar",
    "name": "Avito Radar",
    "subtitle": "Мониторинг выгодных объявлений и арбитраж",
    "strategy_type": "Classifieds Sniper",
    "module_type": "generic",
    "icon": "radar",
    "accent_color": "#f59e0b",
    "db_path": "/root/sim_bots/avito_radar/data/avito_radar.db",
    "container_name": "sim_avito_radar",
    "enabled": True,
    "extra_files": {
        "config_path": "/root/sim_bots/avito_radar/config.json",
    },
}


class BotRegistry:
    """Declarative bot registry backed by bots_registry.json."""

    def __init__(
        self,
        path: Path | str = DEFAULT_REGISTRY_PATH,
        hidden_bots: Iterable[str] | str | None = None,
    ) -> None:
        self.path = Path(path)
        self._hidden_bots_override: frozenset[str] | None = (
            parse_hidden_bots(hidden_bots) if hidden_bots is not None else None
        )

    def get_hidden_bots(self) -> frozenset[str]:
        if self._hidden_bots_override is not None:
            return self._hidden_bots_override
        return parse_hidden_bots()

    def is_hidden(self, bot_or_id: dict[str, Any] | str | None) -> bool:
        return is_bot_hidden(bot_or_id, self.get_hidden_bots())

    def load(self) -> dict[str, Any]:
        with open(self.path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not isinstance(data.get("bots"), list):
            raise ValueError(f"Invalid bots_registry.json format at {self.path}")
        return data

    def get_ssh_host(self) -> str:
        return str(self.load().get("ssh_host") or "equicore-server")

    def get_collector_path(self) -> str:
        return str(self.load().get("collector_remote_path") or "~/sim_bots/hub_collector.py")

    def get_refresh_interval(self) -> int:
        val = self.load().get("refresh_interval_seconds", 30)
        try:
            return max(10, int(val))
        except (TypeError, ValueError):
            return 30

    def get_bots(self, env: str | None = None, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        hidden = frozenset() if include_hidden else self.get_hidden_bots()
        bots = [
            b
            for b in self.load().get("bots", [])
            if isinstance(b, dict) and not is_bot_hidden(b, hidden)
        ]
        if env is None:
            return bots
        target = normalize_env(env)
        return [b for b in bots if normalize_env(b.get("env")) == target]

    def get_registry_for_env(self, env: str = "paper", *, include_hidden: bool = False) -> dict[str, Any]:
        reg = dict(self.load())
        target = normalize_env(env)
        hidden = frozenset() if include_hidden else self.get_hidden_bots()
        reg["env"] = target
        reg["hidden_bots"] = sorted(hidden)
        reg["bots"] = [
            b
            for b in reg.get("bots", [])
            if isinstance(b, dict)
            and normalize_env(b.get("env")) == target
            and not is_bot_hidden(b, hidden)
        ]
        return reg

    def get_bot_env(self, bot_id: str) -> str:
        bot = self.get_bot(bot_id, include_hidden=True)
        return normalize_env(bot.get("env") if bot else "paper")

    def get_bot(
        self,
        bot_id: str,
        env: str | None = None,
        *,
        include_hidden: bool = False,
    ) -> dict[str, Any] | None:
        if not BOT_ID_RE.match(bot_id):
            return None
        for b in self.get_bots(env=env, include_hidden=include_hidden):
            if b.get("id") == bot_id:
                return b
        return None

    def get_onboarding_info(self) -> dict[str, Any]:
        reg = self.load()
        hidden = self.get_hidden_bots()
        visible_bots = [
            b
            for b in reg.get("bots", [])
            if isinstance(b, dict) and not is_bot_hidden(b, hidden)
        ]
        return {
            "registry_path": str(self.path),
            "ssh_host": reg.get("ssh_host", "equicore-server"),
            "collector_remote_path": reg.get("collector_remote_path", "~/sim_bots/hub_collector.py"),
            "refresh_interval_seconds": reg.get("refresh_interval_seconds", 30),
            "hidden_bots": sorted(hidden),
            "bots": visible_bots,
            "supported_module_types": [
                {
                    "type": "poly_copy",
                    "description": "Копитрейдер Polymarket (bots_state, positions, tracked_wallets, trades_log)",
                },
                {
                    "type": "poly_weather",
                    "description": "Погодный бот (bots_state, bot_meta, positions, trades_log, station_bias.json)",
                },
                {
                    "type": "poly_crypto",
                    "description": "Крипто-опционы (Deribit IV vs Polymarket: bots_state, bot_meta, positions, trades_log)",
                },
                {
                    "type": "poly_sport",
                    "description": "Спорт-Value (Sharp-линия Pinnacle/Odds API + Power Devig vs Polymarket: bots_state, bot_meta, positions, trades_log)",
                },
                {
                    "type": "poly_arb",
                    "description": "Арбитраж (Логические пары A ⇒ B / MUTEX через Vertex AI + мульти-исходные бакеты NegRisk: bots_state, positions, arb_groups, arb_pairs, trades_log, skipped_signals)",
                },
                {
                    "type": "poly_bonds",
                    "description": "Пост-фактум (Выкуп свершившихся исходов $0.94–$0.992 в лаге UMA с верификацией Vertex AI + Google Search Grounding: bots_state, positions, bond_verifications, trades_log, skipped_signals)",
                },
                {
                    "type": "poly_trackers",
                    "description": "Трекеры (Детерминированные счётчики XTracker + модель Negative Binomial с почасовым профилем ET и байесовским shrinkage: bots_state, positions, tracker_snapshots, trades_log, skipped_signals)",
                },
                {
                    "type": "poly_maker",
                    "description": "Мейкер (Пессимистичный Paper-симулятор Polymarket Liquidity Rewards s=0.50v Equal-Share, WS L2, CTF Merge и Circuit Breaker: bots_state, positions, maker_markets, maker_reward_ticks, maker_daily_rewards, trades_log, skipped_signals)",
                },
                {
                    "type": "poly_news",
                    "description": "Новостной AI-снайпер — архивный шаблон (bots_state, positions, signals_log, seen_articles, feeds.json)",
                },
                {
                    "type": "generic",
                    "description": "Универсальный модуль для новых ботов (автоматически читает bots_state, positions, trades_log / signals_log)",
                },
            ],
            "template": NEW_BOT_TEMPLATE,
            "steps": [
                "Убедитесь, что новый бот на VPS хранит состояние в SQLite (таблицы bots_state и, опционально, positions / trades_log или signals_log).",
                "Откройте локальный файл poly_dashboard/bots_registry.json и добавьте новый объект в массив bots (см. шаблон ниже).",
                "Нажмите «Обновить» в верхней панели — локальный бэкенд автоматически передаст обновлённый реестр в hub_collector.py на equicore-server.",
                "Новый бот сразу появится в левом сайдбаре, карточках обзора, общей таблице позиций и ленте событий без изменения кода VPS.",
            ],
        }
