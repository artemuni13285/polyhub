"""Optional lightweight Telegram notifier for sim_poly_sport (disabled by default)."""

from __future__ import annotations

import logging

import httpx

from .config import TelegramConfig

logger = logging.getLogger("poly_sport.telegram")


class TelegramNotifier:
    def __init__(self, cfg: TelegramConfig) -> None:
        self.cfg = cfg
        self._client = httpx.AsyncClient(timeout=10.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send(self, text: str) -> None:
        if not self.cfg.enabled or not self.cfg.bot_token or not self.cfg.chat_id:
            return
        try:
            url = f"https://api.telegram.org/bot{self.cfg.bot_token}/sendMessage"
            await self._client.post(
                url,
                json={
                    "chat_id": self.cfg.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
        except Exception as exc:
            logger.warning("Telegram send failed: %s", exc)
