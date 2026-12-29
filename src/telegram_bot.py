from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

CommandHandler = Callable[[str], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class WinPotential:
    payout_usd: float
    net_profit_usd: float
    roi_pct: float


def calc_win_potential(shares: float, cost_usd: float) -> WinPotential:
    """Calculate win payout ($1.00/share, 0% resolution fee), net profit after entry fee, and ROI%."""
    payout_usd = float(shares) * 1.0
    cost = float(cost_usd)
    net_profit_usd = payout_usd - cost
    roi_pct = (net_profit_usd / cost) * 100.0 if cost > 0.0 else 0.0
    return WinPotential(
        payout_usd=payout_usd,
        net_profit_usd=net_profit_usd,
        roi_pct=roi_pct,
    )


def fmt_signed_usd(amount: float, *, thousands: bool = False) -> str:
    fmt = ",.2f" if thousands else ".2f"
    magnitude = f"{abs(amount):{fmt}}"
    sign = "-" if amount < 0.0 and magnitude != "0.00" else "+"
    return f"{sign}${magnitude}"


def fmt_signed_pct(pct: float) -> str:
    magnitude = f"{abs(pct):.1f}"
    sign = "-" if pct < 0.0 and magnitude != "0.0" else "+"
    return f"{sign}{magnitude}%"


def format_buy_win_potential_line(shares: float, cost_usd: float) -> str:
    pot = calc_win_potential(shares, cost_usd)
    return (
        f"💰 <b>При победе:</b> выручка ${pot.payout_usd:.2f} | "
        f"чистая прибыль <b>{fmt_signed_usd(pot.net_profit_usd)} ({fmt_signed_pct(pot.roi_pct)})</b>"
    )


def format_position_win_potential_line(shares: float, cost_usd: float) -> str:
    pot = calc_win_potential(shares, cost_usd)
    return (
        f"При победе: выручка ${pot.payout_usd:.2f} "
        f"(чистыми <b>{fmt_signed_usd(pot.net_profit_usd)} / {fmt_signed_pct(pot.roi_pct)}</b>)"
    )


def format_positions_portfolio_summary(total_cost_usd: float, total_shares: float) -> str:
    pot = calc_win_potential(total_shares, total_cost_usd)
    return (
        f"💰 <b>Итого по открытым позициям:</b> суммарно вложено ${total_cost_usd:,.2f} → "
        f"максимальная выручка ${pot.payout_usd:,.2f} "
        f"(чистыми <b>{fmt_signed_usd(pot.net_profit_usd, thousands=True)} / {fmt_signed_pct(pot.roi_pct)}</b>)"
    )


def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""))


def short_addr(addr: str) -> str:
    if not addr or len(addr) < 12:
        return addr or "-"
    return f"{addr[:6]}...{addr[-4:]}"


class TelegramNotifier:
    """Async Telegram Bot API client for instant alerts and owner-only command handling."""

    def __init__(self, bot_token: str, chat_id: str) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.enabled = bool(self.bot_token and self.chat_id)
        self._base_url = f"https://api.telegram.org/bot{self.bot_token}" if self.enabled else ""
        self._client: httpx.AsyncClient | None = None
        self._handlers: dict[str, CommandHandler] = {}
        self._offset: int = 0
        self._send_lock = asyncio.Lock()

    def register_command(self, command: str, handler: CommandHandler) -> None:
        cmd = command.strip().lower().lstrip("/")
        self._handlers[cmd] = handler

    async def start(self) -> None:
        if not self.enabled:
            import os

            managed = os.getenv("TELEGRAM_MANAGED_BY_HUB", "").strip().lower() in ("1", "true", "yes", "on")
            if managed:
                logger.info(
                    "Telegram-уведомления (BUY/SELL/RESOLVE/Kill-Switch/сводки) делегированы внешнему хабу (live_poly_tg_hub)."
                )
            else:
                logger.warning(
                    "Telegram отключён: не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID в .env"
                )
            return
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(35.0, connect=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        logger.info("Telegram notifier активирован (owner chat_id=%s)", self.chat_id)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        if not self.enabled or self._client is None:
            return False

        # Telegram limit is 4096 chars per message; chunk safely if needed
        chunks = self._split_message(text, max_len=3900)
        async with self._send_lock:
            client = self._client
            if not self.enabled or client is None:
                return False
            ok_all = True
            for chunk in chunks:
                try:
                    resp = await client.post(
                        f"{self._base_url}/sendMessage",
                        json={
                            "chat_id": self.chat_id,
                            "text": chunk,
                            "parse_mode": parse_mode,
                            "disable_web_page_preview": True,
                        },
                    )
                    if resp.status_code != 200:
                        logger.warning("Telegram sendMessage HTTP %s: %s", resp.status_code, resp.text[:300])
                        ok_all = False
                except Exception as exc:
                    logger.warning("Telegram sendMessage error: %s", exc)
                    ok_all = False
            return ok_all

    @staticmethod
    def _split_message(text: str, max_len: int = 3900) -> list[str]:
        if len(text) <= max_len:
            return [text]
        chunks: list[str] = []
        current: list[str] = []
        current_len = 0
        for line in text.splitlines(keepends=True):
            if current_len + len(line) > max_len and current:
                chunks.append("".join(current))
                current = []
                current_len = 0
            if len(line) > max_len:
                for i in range(0, len(line), max_len):
                    chunks.append(line[i : i + max_len])
            else:
                current.append(line)
                current_len += len(line)
        if current:
            chunks.append("".join(current))
        return chunks

    async def run_polling_loop(self, stop_event: asyncio.Event) -> None:
        """Long-poll Telegram getUpdates and dispatch commands strictly from owner chat_id."""
        if not self.enabled or self._client is None:
            return

        logger.info("Запущен polling команд Telegram (/status, /positions, /stats, /pause, /resume)")
        backoff = 2.0
        while not stop_event.is_set():
            try:
                resp = await self._client.get(
                    f"{self._base_url}/getUpdates",
                    params={
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": '["message"]',
                    },
                )
                if resp.status_code != 200:
                    logger.warning("Telegram getUpdates HTTP %s: %s", resp.status_code, resp.text[:200])
                    await self._sleep_cancelable(backoff, stop_event)
                    backoff = min(backoff * 2.0, 30.0)
                    continue

                payload = resp.json()
                if not payload.get("ok"):
                    await self._sleep_cancelable(backoff, stop_event)
                    continue

                backoff = 2.0
                for update in payload.get("result", []):
                    upd_id = int(update.get("update_id", 0))
                    self._offset = max(self._offset, upd_id + 1)
                    await self._handle_update(update)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Telegram polling error: %s", exc)
                await self._sleep_cancelable(backoff, stop_event)
                backoff = min(backoff * 2.0, 30.0)

    @staticmethod
    async def _sleep_cancelable(seconds: float, stop_event: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _handle_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return

        chat = msg.get("chat") or {}
        incoming_chat_id = str(chat.get("id", ""))
        # Strict owner-only authorization
        if incoming_chat_id != self.chat_id:
            logger.debug("Игнорируем сообщение от чужого chat_id=%s", incoming_chat_id)
            return

        text = str(msg.get("text") or "").strip()
        if not text.startswith("/"):
            return

        first_token = text.split()[0].lower()
        cmd = first_token.lstrip("/").split("@", 1)[0]
        args_text = text[len(first_token) :].strip()

        handler = self._handlers.get(cmd)
        if handler is None:
            await self.send_message(
                "Неизвестная команда.\n"
                "Доступные команды: /status, /positions, /stats, /pause, /resume"
            )
            return

        try:
            reply = await handler(args_text)
            if reply:
                await self.send_message(reply)
        except Exception as exc:
            logger.exception("Ошибка выполнения команды /%s", cmd)
            await self.send_message(f"⚠️ Ошибка команды /{esc(cmd)}: <code>{esc(exc)}</code>")

    # ------------------------------------------------------------------
    # Formatted alert builders
    # ------------------------------------------------------------------
    async def notify_startup(
        self,
        bot_id: str,
        geoblock: dict[str, Any],
        wallets_count: int,
        cash_usd: float,
        is_active: bool,
        pause_reason: str | None,
    ) -> bool:
        blocked = geoblock.get("blocked", True)
        geo_badge = "🔴 BLOCKED (для live нужен другой IP)" if blocked else "🟢 ALLOWED (пригоден для live)"
        status_str = "🟢 ACTIVE" if is_active else f"⏸ PAUSED ({esc(pause_reason)})"
        msg = (
            f"🤖 <b>Запущен симулятор копитрейдинга</b> (<code>{esc(bot_id)}</code>, Paper Mode)\n\n"
            f"<b>Статус бота:</b> {status_str}\n"
            f"<b>Свободный кэш:</b> ${cash_usd:,.2f}\n"
            f"<b>Отслеживаемых кошельков:</b> {wallets_count}\n\n"
            f"<b>Geoblock проверка IP сервера:</b>\n"
            f"• Статус: {geo_badge}\n"
            f"• IP: <code>{esc(geoblock.get('ip'))}</code> "
            f"({esc(geoblock.get('country'))}/{esc(geoblock.get('region'))})\n\n"
            f"Команды: /status /positions /stats /pause /resume"
        )
        return await self.send_message(msg)

    @staticmethod
    def format_buy_message(
        market_question: str,
        outcome: str,
        wallet_label: str,
        wallet_addr: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
    ) -> str:
        win_line = format_buy_win_potential_line(shares=shares, cost_usd=size_usd)
        return (
            f"🟢 <b>BUY (Paper)</b>\n"
            f"<b>Рынок:</b> {esc(market_question)}\n"
            f"<b>Исход:</b> <b>{esc(outcome)}</b>\n"
            f"<b>Кит:</b> {esc(wallet_label)} (<code>{short_addr(wallet_addr)}</code>)\n"
            f"<b>Цена кита:</b> ${wallet_price:.4f} → <b>Наша:</b> ${sim_price:.4f} "
            f"(проскальзывание: <b>{slippage_pct:+.2f}%</b>)\n"
            f"<b>Вход:</b> ${size_usd:.2f} (комиссия ${fee_usd:.2f}) | <b>Акций:</b> {shares:.2f}\n"
            f"{win_line}\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )

    async def notify_buy(
        self,
        market_question: str,
        outcome: str,
        wallet_label: str,
        wallet_addr: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
    ) -> bool:
        msg = self.format_buy_message(
            market_question=market_question,
            outcome=outcome,
            wallet_label=wallet_label,
            wallet_addr=wallet_addr,
            wallet_price=wallet_price,
            sim_price=sim_price,
            slippage_pct=slippage_pct,
            size_usd=size_usd,
            shares=shares,
            fee_usd=fee_usd,
            cash_after=cash_after,
        )
        return await self.send_message(msg)

    async def notify_sell(
        self,
        market_question: str,
        outcome: str,
        wallet_label: str,
        wallet_addr: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        shares_sold: float,
        sell_pct_of_pos: float,
        net_proceeds: float,
        fee_usd: float,
        pnl_usd: float,
        pnl_pct: float,
        cash_after: float,
    ) -> None:
        emoji = "💰" if pnl_usd >= 0 else "🔻"
        msg = (
            f"{emoji} <b>SELL (Paper, {sell_pct_of_pos:.0f}% позиции)</b>\n"
            f"<b>Рынок:</b> {esc(market_question)}\n"
            f"<b>Исход:</b> <b>{esc(outcome)}</b>\n"
            f"<b>Кит:</b> {esc(wallet_label)} (<code>{short_addr(wallet_addr)}</code>)\n"
            f"<b>Цена кита:</b> ${wallet_price:.4f}\n"
            f"<b>Наша цена (VWAP):</b> ${sim_price:.4f} (slippage: <b>{slippage_pct:+.2f}%</b>)\n"
            f"<b>Продано акций:</b> {shares_sold:.2f} | <b>Выручка (net):</b> ${net_proceeds:.2f} (fee: ${fee_usd:.2f})\n"
            f"<b>Реализ. PnL:</b> <b>{pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)</b>\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )
        await self.send_message(msg)

    async def notify_resolve(
        self,
        market_question: str,
        outcome: str,
        settlement_price: float,
        shares: float,
        payout_usd: float,
        pnl_usd: float,
        pnl_pct: float,
        cash_after: float,
    ) -> None:
        if settlement_price >= 0.999:
            header = "✅ <b>RESOLVE — WIN ($1.00)</b>"
        elif settlement_price <= 0.001:
            header = "❌ <b>RESOLVE — LOSS ($0.00)</b>"
        else:
            header = f"⚖️ <b>RESOLVE — VOID (${settlement_price:.2f})</b>"
        msg = (
            f"{header}\n"
            f"<b>Рынок:</b> {esc(market_question)}\n"
            f"<b>Исход:</b> <b>{esc(outcome)}</b>\n"
            f"<b>Акций:</b> {shares:.2f} | <b>Выплата (0% fee):</b> ${payout_usd:.2f}\n"
            f"<b>Реализ. PnL:</b> <b>{pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)</b>\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )
        await self.send_message(msg)

    async def notify_kill_switch(
        self,
        reason: str,
        equity_usd: float,
        cash_usd: float,
        daily_pnl_usd: float,
        daily_pnl_pct: float,
        peak_equity_usd: float,
        drawdown_pct: float,
    ) -> None:
        msg = (
            f"🚨 <b>KILL-SWITCH АКТИВИРОВАН — БОТ НА ПАУЗЕ</b>\n\n"
            f"<b>Причина:</b> <code>{esc(reason)}</code>\n"
            f"<b>Текущая Equity:</b> ${equity_usd:,.2f} (кэш: ${cash_usd:,.2f})\n"
            f"<b>Дневной PnL:</b> {daily_pnl_usd:+.2f}$ ({daily_pnl_pct:+.2f}%)\n"
            f"<b>Пик Equity:</b> ${peak_equity_usd:,.2f} | <b>Просадка:</b> -{drawdown_pct:.2f}%\n\n"
            f"Новые покупки заблокированы. После проверки возобновите работу командой /resume"
        )
        await self.send_message(msg)

    async def notify_whale_daily_stop(
        self,
        *,
        bot_id: str,
        wallet_label: str,
        wallet_addr: str,
        reason: str,
        cooldown_hours: float,
        realized_24h_usd: float,
        floating_usd: float,
        consecutive_losses: int,
    ) -> bool:
        msg = (
            f"🛑 <b>WHALE DAILY STOP — КИТ НА ПАУЗЕ ({cooldown_hours:g}ч)</b>\n\n"
            f"<b>Бот:</b> <code>{esc(bot_id)}</code>\n"
            f"<b>Кит:</b> <b>{esc(wallet_label)}</b> (<code>{short_addr(wallet_addr)}</code>)\n"
            f"<b>Причина:</b> <code>{esc(reason)}</code>\n"
            f"<b>PnL кита (24ч):</b> реализ. {realized_24h_usd:+.2f}$ | плав. {floating_usd:+.2f}$ | "
            f"серия LOSS: <b>{consecutive_losses}</b>\n\n"
            f"Новые входы только этого кита заблокированы (<code>SKIP_WHALE_DAILY_STOP</code>) на {cooldown_hours:g} ч. "
            f"Остальные киты продолжают работу."
        )
        return await self.send_message(msg)
