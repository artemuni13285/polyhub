from __future__ import annotations

import html
import logging
from typing import Any

import httpx

from .config import TelegramConfig

logger = logging.getLogger(__name__)


def esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


class TelegramCryptoNotifier:
    """Optional Telegram alert sender gated by config.telegram.enabled so it can join a unified bot later."""

    def __init__(self, cfg: TelegramConfig) -> None:
        self.cfg = cfg
        self._client: httpx.AsyncClient | None = None

    @property
    def active(self) -> bool:
        return bool(self.cfg.enabled and self.cfg.bot_token and self.cfg.chat_id)

    async def start(self) -> None:
        if self.active and self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=6.0))

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_message(self, text: str) -> bool:
        if not self.active:
            return False
        if self._client is None:
            await self.start()
        assert self._client is not None
        url = f"https://api.telegram.org/bot{self.cfg.bot_token}/sendMessage"
        try:
            resp = await self._client.post(
                url,
                json={
                    "chat_id": self.cfg.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if resp.status_code != 200:
                logger.warning("Telegram sendMessage HTTP %s: %s", resp.status_code, resp.text[:200])
                return False
            return True
        except Exception as exc:
            logger.warning("Telegram sendMessage error: %s", exc)
            return False

    async def notify_buy(
        self,
        *,
        asset: str,
        market_type: str,
        strike_label: str,
        side: str,
        spot: float,
        iv: float,
        model_prob: float,
        vwap: float,
        net_edge: float,
        size_usd: float,
        shares: float,
        cash_after: float,
    ) -> None:
        if not (self.active and self.cfg.notify_buys):
            return
        msg = (
            f"🟣 <b>Крипто-опционы · BUY</b> (Paper)\n"
            f"<b>{esc(asset)}</b> · {esc(market_type)} · <code>{esc(strike_label)}</code> [<b>{esc(side)}</b>]\n"
            f"Spot: ${spot:,.2f} · Deribit IV: {iv*100:.1f}%\n"
            f"Модель: {model_prob*100:.1f}% vs Рынок: {vwap*100:.1f}% · Edge: <b>+{net_edge*100:.1f}%</b>\n"
            f"Ставка: <b>${size_usd:.2f}</b> ({shares:.2f} sh) · Кэш: ${cash_after:,.2f}"
        )
        await self.send_message(msg)

    async def notify_resolve(
        self,
        *,
        asset: str,
        strike_label: str,
        side: str,
        settlement_price: float,
        payout_usd: float,
        pnl_usd: float,
        cash_after: float,
    ) -> None:
        if not (self.active and self.cfg.notify_resolves):
            return
        badge = "✅ WIN" if pnl_usd > 0 else "❌ LOSS"
        msg = (
            f"🟣 <b>Крипто-опционы · RESOLVE {badge}</b>\n"
            f"<b>{esc(asset)}</b> · <code>{esc(strike_label)}</code> [<b>{esc(side)}</b>]\n"
            f"Settle: ${settlement_price:.2f} · Выплата: ${payout_usd:.2f} · PnL: <b>{pnl_usd:+.2f}$</b>\n"
            f"Кэш: ${cash_after:,.2f}"
        )
        await self.send_message(msg)

    async def notify_kill_switch(self, *, reason: str, realized_equity_usd: float, cash_usd: float) -> None:
        if not (self.active and self.cfg.notify_kill_switch):
            return
        msg = (
            f"🚨 <b>Крипто-опционы · KILL-SWITCH</b>\n"
            f"Причина: <code>{esc(reason)}</code>\n"
            f"Реализ. капитал: ${realized_equity_usd:,.2f} · Кэш: ${cash_usd:,.2f}"
        )
        await self.send_message(msg)
