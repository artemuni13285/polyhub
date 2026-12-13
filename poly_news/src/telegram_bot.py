from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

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


class TelegramNewsBot:
    """Async owner-only Telegram bot for poly_news alerts, daily summaries, and commands."""

    def __init__(self, bot_token: str, chat_id: str) -> None:
        self.bot_token = bot_token.strip().strip("<>")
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
            logger.warning("Telegram отключён: не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
            return
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(35.0, connect=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        logger.info("Telegram news bot активирован (owner chat_id=%s)", self.chat_id)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        if not self.enabled or self._client is None:
            return False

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
        if not self.enabled or self._client is None:
            return

        logger.info("Запущен Telegram polling (/status, /positions, /stats, /last, /feeds, /pause, /resume)")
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
                "Доступные команды: /status /positions /stats /last /feeds /pause /resume"
            )
            return

        try:
            reply = await handler(args_text)
            if reply:
                await self.send_message(reply)
        except Exception as exc:
            logger.exception("Ошибка команды /%s", cmd)
            await self.send_message(f"⚠️ Ошибка команды /{esc(cmd)}: <code>{esc(exc)}</code>")

    # ------------------------------------------------------------------
    # Formatted notifications
    # ------------------------------------------------------------------
    async def notify_startup(
        self,
        *,
        bot_id: str,
        geoblock: dict[str, Any],
        vertex_model: str,
        vertex_location: str,
        indexed_markets_count: int,
        feeds_alive: int,
        feeds_total: int,
        cash_usd: float,
        realized_equity_usd: float,
        is_active: bool,
        pause_reason: str | None,
    ) -> bool:
        blocked = geoblock.get("blocked", True)
        geo_badge = "🔴 BLOCKED (для live нужен другой IP)" if blocked else "🟢 ALLOWED"
        status_str = "🟢 ACTIVE" if is_active else f"⏸ PAUSED ({esc(pause_reason)})"
        msg = (
            f"🎯 <b>Запущен «Снайпер фактов» Polymarket</b> (<code>{esc(bot_id)}</code>, Paper Mode)\n\n"
            f"<b>Статус:</b> {status_str}\n"
            f"<b>Свободный кэш:</b> ${cash_usd:,.2f} | <b>Баланс (себест.):</b> ${realized_equity_usd:,.2f}\n"
            f"<b>Vertex AI модель:</b> <code>{esc(vertex_model)}</code> ({esc(vertex_location)}, Google Search Grounding)\n"
            f"<b>Проиндексировано рынков:</b> {indexed_markets_count}\n"
            f"<b>RSS-ленты:</b> {feeds_alive}/{feeds_total} живых\n\n"
            f"<b>Geoblock проверка IP:</b>\n"
            f"• Статус: {geo_badge}\n"
            f"• IP: <code>{esc(geoblock.get('ip'))}</code> "
            f"({esc(geoblock.get('country'))}/{esc(geoblock.get('region'))})\n\n"
            f"Команды: /status /positions /stats /last /feeds /pause /resume"
        )
        return await self.send_message(msg)

    @staticmethod
    def format_buy_message(
        *,
        question: str,
        side: str,
        event_type: str,
        news_source: str,
        news_title: str,
        news_url: str,
        summary_ru: str,
        rule_check: str,
        skeptic_note_ru: str,
        grounding_urls: Sequence[str],
        adjusted_prob: float,
        vwap: float,
        effective_price: float,
        spread: float | None,
        net_edge: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
        total_latency_ms: int,
        execution_delay_s: float,
    ) -> str:
        type_badge = "✅ CONFIRMED_RESOLUTION" if event_type == "CONFIRMED_RESOLUTION" else "⚡ STRONG_CATALYST"
        spr_txt = f"${spread:.3f}" if spread is not None else "n/a"
        link_html = f'<a href="{esc(news_url)}">{esc(news_title)}</a>' if news_url else esc(news_title)
        win_line = format_buy_win_potential_line(shares=shares, cost_usd=size_usd)
        return (
            f"🟢 <b>BUY (Paper News Sniper)</b>\n"
            f"<b>Тип:</b> {type_badge}\n"
            f"<b>Рынок:</b> {esc(question)}\n"
            f"<b>Сторона:</b> <b>{esc(side)}</b>\n"
            f"<b>Новость ({esc(news_source)}):</b> {link_html}\n\n"
            f"<b>Вердикт Stage 1:</b> {esc(summary_ru)}\n"
            f"<b>Проверка правил:</b> {esc(rule_check)}\n"
            f"<b>Скептик (Search Grounding, {len(grounding_urls)} ист.):</b> {esc(skeptic_note_ru)}\n\n"
            f"<b>Оценка:</b> P={adjusted_prob * 100:.1f}% vs VWAP=${vwap:.3f} (эфф. ${effective_price:.3f}, спред {spr_txt})\n"
            f"<b>Чистый edge:</b> <b>+{net_edge * 100:.1f}%</b>\n"
            f"<b>Вход:</b> ${size_usd:.2f} ({shares:.2f} долей, ком. ${fee_usd:.2f})\n"
            f"{win_line}\n"
            f"<b>Задержка реакции:</b> {total_latency_ms / 1000:.1f}с LLM + {execution_delay_s:.0f}с буфер\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )

    async def notify_buy(
        self,
        *,
        question: str,
        side: str,
        event_type: str,
        news_source: str,
        news_title: str,
        news_url: str,
        summary_ru: str,
        rule_check: str,
        skeptic_note_ru: str,
        grounding_urls: Sequence[str],
        adjusted_prob: float,
        vwap: float,
        effective_price: float,
        spread: float | None,
        net_edge: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
        total_latency_ms: int,
        execution_delay_s: float,
    ) -> bool:
        msg = self.format_buy_message(
            question=question,
            side=side,
            event_type=event_type,
            news_source=news_source,
            news_title=news_title,
            news_url=news_url,
            summary_ru=summary_ru,
            rule_check=rule_check,
            skeptic_note_ru=skeptic_note_ru,
            grounding_urls=grounding_urls,
            adjusted_prob=adjusted_prob,
            vwap=vwap,
            effective_price=effective_price,
            spread=spread,
            net_edge=net_edge,
            size_usd=size_usd,
            shares=shares,
            fee_usd=fee_usd,
            cash_after=cash_after,
            total_latency_ms=total_latency_ms,
            execution_delay_s=execution_delay_s,
        )
        return await self.send_message(msg)

    async def notify_take_profit(
        self,
        *,
        question: str,
        side: str,
        entry_vwap: float,
        sell_vwap: float,
        shares: float,
        cost_usd: float,
        net_proceeds_usd: float,
        fee_usd: float,
        pnl_usd: float,
        profit_pct: float,
        cash_after: float,
    ) -> bool:
        msg = (
            f"💰 <b>TAKE_PROFIT (STRONG_CATALYST)</b>\n"
            f"<b>Рынок:</b> {esc(question)}\n"
            f"<b>Сторона:</b> {esc(side)} | <b>Доли:</b> {shares:.2f}\n"
            f"<b>Вход VWAP:</b> ${entry_vwap:.3f} → <b>Выход bids VWAP:</b> ${sell_vwap:.3f}\n"
            f"<b>Выручка (после ком. ${fee_usd:.2f}):</b> ${net_proceeds_usd:.2f} (себест. ${cost_usd:.2f})\n"
            f"<b>Чистая прибыль:</b> <b>+${pnl_usd:.2f} (+{profit_pct * 100:.1f}%)</b>\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )
        return await self.send_message(msg)

    async def notify_resolve(
        self,
        *,
        question: str,
        side: str,
        event_type: str,
        settlement_price: float,
        shares: float,
        cost_usd: float,
        payout_usd: float,
        pnl_usd: float,
        cash_after: float,
    ) -> bool:
        won = settlement_price >= 0.99
        badge = "✅ RESOLVE WIN" if won else "❌ RESOLVE LOSS"
        pnl_pct = (pnl_usd / cost_usd * 100.0) if cost_usd > 0 else 0.0
        msg = (
            f"<b>{badge}</b> ({esc(event_type)})\n"
            f"<b>Рынок:</b> {esc(question)}\n"
            f"<b>Сторона:</b> {esc(side)} → <b>Расчёт:</b> ${settlement_price:.2f}\n"
            f"<b>Выплата (0% ком.):</b> ${payout_usd:.2f} ({shares:.2f} долей, себест. ${cost_usd:.2f})\n"
            f"<b>Реализ. PnL:</b> <b>{pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)</b>\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )
        return await self.send_message(msg)

    async def notify_kill_switch(
        self,
        *,
        reason: str,
        cash_usd: float,
        realized_equity_usd: float,
        daily_realized_pnl_usd: float,
        drawdown_pct: float,
        llm_calls_today: int,
        max_llm_calls: int,
    ) -> bool:
        msg = (
            f"🚨 <b>KILL-SWITCH АКТИВИРОВАН (poly_news)</b>\n\n"
            f"<b>Причина:</b> <code>{esc(reason)}</code>\n"
            f"<b>Свободный кэш:</b> ${cash_usd:,.2f}\n"
            f"<b>Баланс (себест.):</b> ${realized_equity_usd:,.2f}\n"
            f"<b>Дневной реал. PnL:</b> {daily_realized_pnl_usd:+.2f}$\n"
            f"<b>Просадка от пика:</b> -{drawdown_pct:.2f}%\n"
            f"<b>Вызовы LLM сегодня:</b> {llm_calls_today}/{max_llm_calls}\n\n"
            f"Новые входы остановлены. Для ручного возобновления: /resume"
        )
        return await self.send_message(msg)

    async def notify_daily_summary(
        self,
        *,
        date_str: str,
        snapshot: dict[str, Any],
        stats: dict[str, Any],
        indexed_markets: int,
        feeds_alive: int,
        feeds_total: int,
    ) -> bool:
        st = snapshot["state"]
        msg = (
            f"📊 <b>Ежедневная сводка «Снайпер фактов» ({esc(date_str)})</b>\n\n"
            f"<b>Свободный кэш:</b> ${snapshot['cash_usd']:,.2f}\n"
            f"<b>Баланс (себест. + реал. PnL):</b> ${snapshot['realized_equity_usd']:,.2f} "
            f"(день {snapshot['daily_realized_pnl_usd']:+.2f}$, всего {snapshot['total_realized_pnl_usd']:+.2f}$)\n"
            f"<b>Справочный MTM (mid):</b> ${snapshot['mtm_mid_equity_usd']:,.2f} "
            f"(нереал. {snapshot['unrealized_mid_pnl_usd']:+.2f}$)\n"
            f"<b>Открытые позиции:</b> {snapshot['positions_count']} шт. (${snapshot['positions_cost']:,.2f})\n\n"
            f"<b>Мониторинг и Vertex AI за сутки:</b>\n"
            f"• Просмотрено новостей: {int(st.get('articles_scanned_today', 0))}\n"
            f"• Вызовов LLM: {int(st.get('llm_calls_today', 0))}\n"
            f"• Токены (in/out): {int(st.get('llm_tokens_in_today', 0)):,} / {int(st.get('llm_tokens_out_today', 0)):,}\n"
            f"• Примерный расход Vertex AI: ${float(st.get('llm_cost_today_usd', 0.0)):.4f}\n"
            f"• Индекс рынков: {indexed_markets} | Ленты: {feeds_alive}/{feeds_total}\n\n"
            f"<b>Статистика сделок (всего):</b>\n"
            f"• Закрыто: {stats['total_closed']} (W:{stats['total_wins']} / L:{stats['total_losses']}, "
            f"WR {stats['winrate_pct']:.1f}%, TP:{stats['tp_closes']}, EXP:{stats['resolve_closes']})\n"
            f"• Итого реал. PnL: {stats['total_realized_pnl_usd']:+.2f}$"
        )
        return await self.send_message(msg)
