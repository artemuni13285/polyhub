from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = BASE_DIR / "bots_registry.json"

BOT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
ALLOWED_ENVS = frozenset({"paper", "live"})


def normalize_env(raw: str | None) -> str:
    val = str(raw or "paper").strip().lower()
    return val if val in ALLOWED_ENVS else "paper"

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

    def __init__(self, path: Path | str = DEFAULT_REGISTRY_PATH) -> None:
        self.path = Path(path)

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

    def get_bots(self, env: str | None = None) -> list[dict[str, Any]]:
        bots = [b for b in self.load().get("bots", []) if isinstance(b, dict)]
        if env is None:
            return bots
        target = normalize_env(env)
        return [b for b in bots if normalize_env(b.get("env")) == target]

    def get_registry_for_env(self, env: str = "paper") -> dict[str, Any]:
        reg = dict(self.load())
        target = normalize_env(env)
        reg["env"] = target
        reg["bots"] = [
            b
            for b in reg.get("bots", [])
            if isinstance(b, dict) and normalize_env(b.get("env")) == target
        ]
        return reg

    def get_bot_env(self, bot_id: str) -> str:
        bot = self.get_bot(bot_id)
        return normalize_env(bot.get("env") if bot else "paper")

    def get_bot(self, bot_id: str, env: str | None = None) -> dict[str, Any] | None:
        if not BOT_ID_RE.match(bot_id):
            return None
        for b in self.get_bots(env=env):
            if b.get("id") == bot_id:
                return b
        return None

    def get_onboarding_info(self) -> dict[str, Any]:
        reg = self.load()
        return {
            "registry_path": str(self.path),
            "ssh_host": reg.get("ssh_host", "equicore-server"),
            "collector_remote_path": reg.get("collector_remote_path", "~/sim_bots/hub_collector.py"),
            "refresh_interval_seconds": reg.get("refresh_interval_seconds", 30),
            "bots": reg.get("bots", []),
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
