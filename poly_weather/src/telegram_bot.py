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


class TelegramWeatherBot:
    """Async owner-only Telegram bot for alerts, daily summaries, and interactive commands."""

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
            logger.warning("Telegram отключён: не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID")
            return
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(35.0, connect=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        logger.info("Telegram weather bot активирован (owner chat_id=%s)", self.chat_id)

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
        """Long-poll Telegram getUpdates and dispatch owner-only commands."""
        if not self.enabled or self._client is None:
            return

        logger.info("Запущен Telegram polling (/status, /positions, /stats, /scan, /pause, /resume)")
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
                "Доступные команды: /status /positions /stats /scan /pause /resume"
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
    # Formatted notifications
    # ------------------------------------------------------------------
    async def notify_startup(
        self,
        *,
        bot_id: str,
        geoblock: dict[str, Any],
        cash_usd: float,
        realized_equity_usd: float,
        active_events_count: int,
        active_cities_count: int,
        active_buckets_count: int,
        calibrated_count: int,
        total_stations_count: int,
        is_active: bool,
        pause_reason: str | None,
    ) -> bool:
        blocked = geoblock.get("blocked", True)
        geo_badge = "🔴 BLOCKED (для live нужен другой IP)" if blocked else "🟢 ALLOWED"
        status_str = "🟢 ACTIVE" if is_active else f"⏸ PAUSED ({esc(pause_reason)})"
        msg = (
            f"🌦 <b>Запущен погодный бот Polymarket v2</b> (<code>{esc(bot_id)}</code>, Paper Mode)\n\n"
            f"<b>Статус:</b> {status_str}\n"
            f"<b>Свободный кэш:</b> ${cash_usd:,.2f} | <b>Баланс (себест.):</b> ${realized_equity_usd:,.2f}\n"
            f"<b>Найдено активных рынков (0d–2d):</b> {active_events_count} событий "
            f"({active_buckets_count} бакетов) в {active_cities_count} городах\n"
            f"<b>Калибровка станций (bias/RMSE):</b> {calibrated_count}/{total_stations_count} аэропортов\n\n"
            f"<b>Geoblock проверка IP:</b>\n"
            f"• Статус: {geo_badge}\n"
            f"• IP: <code>{esc(geoblock.get('ip'))}</code> "
            f"({esc(geoblock.get('country'))}/{esc(geoblock.get('region'))})\n\n"
            f"Команды: /status /positions /stats /scan /pause /resume"
        )
        return await self.send_message(msg)

    @staticmethod
    def format_buy_message(
        *,
        city: str,
        station_icao: str,
        target_date: str,
        horizon_days: int,
        bucket_label: str,
        side: str,
        unit: str,
        ensemble_mean: float,
        sigma_eff: float,
        station_bias: float,
        nowcast_delta: float | None,
        observed_max_today: float | None,
        model_prob: float,
        vwap: float,
        effective_price: float,
        spread: float | None,
        net_edge: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
    ) -> str:
        unit_sym = f"°{unit}"
        extra_bits: list[str] = [f"bias {station_bias:+.1f}{unit_sym}"]
        if nowcast_delta is not None:
            extra_bits.append(f"nowcast {nowcast_delta:+.1f}{unit_sym}")
        if observed_max_today is not None:
            extra_bits.append(f"METAR max {observed_max_today:.1f}{unit_sym}")
        spr_txt = f", спред ${spread:.3f}" if spread is not None else ""
        win_line = format_buy_win_potential_line(shares=shares, cost_usd=size_usd)
        return (
            f"🟢 <b>BUY (Paper Weather)</b>\n"
            f"<b>Город:</b> {esc(city)} (<code>{esc(station_icao)}</code>)\n"
            f"<b>Дата:</b> {esc(target_date)} (<code>+{horizon_days}d</code>)\n"
            f"<b>Бакет:</b> <b>{esc(bucket_label)}</b> | <b>Сторона:</b> <b>{esc(side)}</b>\n"
            f"<b>Прогноз (mean±σ_eff):</b> {ensemble_mean:.1f}±{sigma_eff:.1f}{unit_sym} ({', '.join(extra_bits)})\n"
            f"<b>Модель vs Стакан:</b> {model_prob*100:.1f}% vs VWAP ${vwap:.4f} (eff ${effective_price:.4f}{spr_txt})\n"
            f"<b>Чистый Edge:</b> <b>+{net_edge*100:.2f}%</b>\n"
            f"<b>Размер:</b> ${size_usd:.2f} ({shares:.2f} акций, fee ${fee_usd:.2f})\n"
            f"{win_line}\n"
            f"<b>Свободный кэш:</b> ${cash_after:,.2f}"
        )

    async def notify_buy(
        self,
        *,
        city: str,
        station_icao: str,
        target_date: str,
        horizon_days: int,
        bucket_label: str,
        side: str,
        unit: str,
        ensemble_mean: float,
        sigma_eff: float,
        station_bias: float,
        nowcast_delta: float | None,
        observed_max_today: float | None,
        model_prob: float,
        vwap: float,
        effective_price: float,
        spread: float | None,
        net_edge: float,
        size_usd: float,
        shares: float,
        fee_usd: float,
        cash_after: float,
    ) -> bool:
        msg = self.format_buy_message(
            city=city,
            station_icao=station_icao,
            target_date=target_date,
            horizon_days=horizon_days,
            bucket_label=bucket_label,
            side=side,
            unit=unit,
            ensemble_mean=ensemble_mean,
            sigma_eff=sigma_eff,
            station_bias=station_bias,
            nowcast_delta=nowcast_delta,
            observed_max_today=observed_max_today,
            model_prob=model_prob,
            vwap=vwap,
            effective_price=effective_price,
            spread=spread,
            net_edge=net_edge,
            size_usd=size_usd,
            shares=shares,
            fee_usd=fee_usd,
            cash_after=cash_after,
        )
        return await self.send_message(msg)

    async def notify_resolve(
        self,
        *,
        city: str,
        target_date: str,
        horizon_days: int,
        bucket_label: str,
        side: str,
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
            f"<b>Город:</b> {esc(city)} | <b>Дата:</b> {esc(target_date)} (+{horizon_days}d)\n"
            f"<b>Бакет:</b> {esc(bucket_label)} | <b>Сторона:</b> <b>{esc(side)}</b>\n"
            f"<b>Акций:</b> {shares:.2f} | <b>Выплата (0% fee):</b> ${payout_usd:.2f}\n"
            f"<b>Реализ. PnL:</b> <b>{pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)</b>\n"
            f"<b>Новый кэш:</b> ${cash_after:,.2f}"
        )
        await self.send_message(msg)

    async def notify_kill_switch(
        self,
        *,
        reason: str,
        realized_equity_usd: float,
        cash_usd: float,
        daily_realized_pnl_usd: float,
        daily_realized_pnl_pct: float,
        peak_equity_usd: float,
        realized_drawdown_pct: float,
    ) -> None:
        msg = (
            f"🚨 <b>KILL-SWITCH АКТИВИРОВАН — ПАУЗА</b>\n\n"
            f"<b>Причина:</b> <code>{esc(reason)}</code>\n"
            f"<b>Реализ. капитал (кэш + себест.):</b> ${realized_equity_usd:,.2f} (кэш: ${cash_usd:,.2f})\n"
            f"<b>Дневной реализ. PnL:</b> {daily_realized_pnl_usd:+.2f}$ ({daily_realized_pnl_pct:+.2f}%)\n"
            f"<b>Пик капитала:</b> ${peak_equity_usd:,.2f} | <b>Реализ. просадка:</b> -{realized_drawdown_pct:.2f}%\n\n"
            f"Новые сделки заблокированы. Для возобновления отправьте /resume"
        )
        await self.send_message(msg)

    async def notify_daily_summary(
        self,
        *,
        date_label: str,
        timezone_name: str,
        cash_usd: float,
        open_positions_count: int,
        open_positions_cost: float,
        open_positions_mid_value: float,
        realized_equity_usd: float,
        mtm_mid_equity_usd: float,
        daily_realized_pnl_usd: float,
        daily_realized_pnl_pct: float,
        total_realized_pnl_usd: float,
        total_realized_pnl_pct: float,
        realized_drawdown_pct: float,
        buys_24h: int,
        resolves_24h: int,
        resolve_wins_24h: int,
        is_active: bool,
    ) -> None:
        status_str = "🟢 ACTIVE" if is_active else "⏸ PAUSED"
        msg = (
            f"📊 <b>Ежедневная сводка ({esc(date_label)}, {esc(timezone_name)})</b>\n\n"
            f"<b>Статус:</b> {status_str}\n"
            f"<b>1) Свободный кэш:</b> ${cash_usd:,.2f}\n"
            f"<b>2) Баланс по себестоимости:</b> <b>${realized_equity_usd:,.2f}</b> "
            f"(открыто {open_positions_count} поз. на ${open_positions_cost:,.2f})\n"
            f"   • Дневной реализ. PnL: <b>{daily_realized_pnl_usd:+.2f}$ ({daily_realized_pnl_pct:+.2f}%)</b>\n"
            f"   • Общий реализ. PnL: <b>{total_realized_pnl_usd:+.2f}$ ({total_realized_pnl_pct:+.2f}%)</b>\n"
            f"   • Реализ. просадка от пика: -{realized_drawdown_pct:.2f}%\n"
            f"<b>3) MTM по mid (справочно):</b> позиции ${open_positions_mid_value:,.2f} → "
            f"Equity ${mtm_mid_equity_usd:,.2f}\n"
            f"<b>За сутки:</b> открыто {buys_24h} | рассчитано {resolves_24h} (WIN: {resolve_wins_24h})"
        )
        await self.send_message(msg)
