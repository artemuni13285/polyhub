"""Russian HTML message formatters and 2-column Reply/Inline keyboards for poly_tg_hub.

Strictly clean human-readable Russian text — zero raw debug notes like `bias=+1.46;sig_eff=...`.
"""

from __future__ import annotations

import html
import math
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .config import BotTarget
from .reader import BotSnapshot, PortfolioSnapshot, PositionSnapshot, parse_iso_utc

TOMSK_TZ = ZoneInfo("Asia/Tomsk")

# Persistent 2-column × 3-row Reply Keyboard button labels
BTN_OVERVIEW = "📊 Обзор портфеля"
BTN_STRATEGIES = "🤖 Стратегии"
BTN_OPEN = "📈 Открытые сделки"
BTN_CLOSED = "📜 Закрытия"
BTN_CONTROL = "⏸ Управление"
BTN_NOTIFS = "🔔 Уведомления"
BTN_AI = "🧠 AI-Ассистент"


def esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def fmt_usd(val: float, decimals: int = 2) -> str:
    return f"${val:,.{decimals}f}"


def fmt_signed_usd(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}${abs(val):,.2f}"


def fmt_signed_pct(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}{abs(val):.1f}%"


def fmt_tomsk_dt(dt_or_iso: datetime | str | None) -> str:
    dt = parse_iso_utc(dt_or_iso) if isinstance(dt_or_iso, str) else dt_or_iso
    if dt is None:
        return "уточняется"
    local = dt.astimezone(TOMSK_TZ)
    return local.strftime("%d.%m %H:%M")


def status_badge(display_status: str) -> str:
    if display_status == "active":
        return "🟢 Активен"
    if display_status == "standby":
        return "🟡 Ожидание"
    return "⏸ Пауза"


def build_main_reply_keyboard() -> dict[str, Any]:
    """2-column core menu + full-width AI Assistant row."""
    return {
        "keyboard": [
            [{"text": BTN_OVERVIEW}, {"text": BTN_STRATEGIES}],
            [{"text": BTN_OPEN}, {"text": BTN_CLOSED}],
            [{"text": BTN_CONTROL}, {"text": BTN_NOTIFS}],
            [{"text": BTN_AI}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def with_env_badge(text: str, env_badge: str = "") -> str:
    """Prefix Telegram HTML messages with `[LIVE · DRY-RUN]` / `[LIVE]` when running the Live hub."""
    badge = (env_badge or "").strip()
    if not badge:
        return text
    prefix = f"<code>{esc(badge)}</code> "
    if text.startswith(prefix) or badge in text[:80]:
        return text
    return f"{prefix}{text}"


def format_welcome_message(
    portfolio: PortfolioSnapshot,
    *,
    hub_title: str = "PolyHub Control",
    env_badge: str = "",
) -> str:
    active_cnt = sum(1 for b in portfolio.bots if b.is_active)
    bots_line = " · ".join(f"{b.target.emoji} {esc(b.target.name)}" for b in portfolio.bots)
    if env_badge:
        mode_note = (
            f"🛡 Режим исполнения: <b>{esc(env_badge)}</b> "
            f"(полная проверка прокси <code>poly-riga</code>, минималки ≥5 акций и валидация ордеров без отправки POST /order в биржу).\n"
            if "DRY" in env_badge.upper()
            else f"⚡ Режим исполнения: <b>{esc(env_badge)}</b> (реальная торговля через CLOB).\n"
        )
        return (
            f"🎛 <b>{esc(hub_title)}</b> · <code>{esc(env_badge)}</code>\n\n"
            f"Подключены изолированные Live-стратегии (<b>{len(portfolio.bots)}</b>, <code>:ro</code>):\n"
            f"{bots_line}\n\n"
            f"💼 Депозит (Live): <b>{fmt_usd(portfolio.initial_deposit_usd, 0)}</b> · "
            f"Активно ботов: <b>{active_cnt}/{len(portfolio.bots)}</b>\n"
            f"{mode_note}"
            f"🧠 Ежедневный AI-разбор в 22:00 Томск настроен отдельно по Live-счёту.\n\n"
            "Используйте постоянное меню ниже 👇"
        )
    return (
        f"🎛 <b>{esc(hub_title)} — Единый центр управления</b>\n\n"
        f"Подключены все <b>{len(portfolio.bots)} стратегии</b> в режиме чтения (<code>:ro</code>):\n"
        f"{bots_line or '🔵 Копитрейдер · 🟢 Погода v2 · 🟣 Крипто-опционы · 🟠 Спорт-Value'}\n\n"
        f"💼 Депозит (Paper): <b>{fmt_usd(portfolio.initial_deposit_usd, 0)}</b> · "
        f"Активно ботов: <b>{active_cnt}/{len(portfolio.bots)}</b>\n"
        f"🔔 Старые чаты отключены — все живые сделки, расчёты и Kill-Switch теперь приходят сюда.\n\n"
        "Используйте постоянное меню ниже 👇"
    )


# ---------------------------------------------------------------------------
# 1. Overview
# ---------------------------------------------------------------------------


def format_overview(portfolio: PortfolioSnapshot) -> tuple[str, dict[str, Any]]:
    ts_str = portfolio.collected_at_utc.astimezone(TOMSK_TZ).strftime("%d.%m.%Y %H:%M")
    lines = [
        f"📊 <b>Обзор портфеля</b> · <i>{ts_str} Томск</i>\n",
        f"💼 <b>Капитал (Факт):</b> <b>{fmt_usd(portfolio.realized_capital_usd)}</b> "
        f"(депозит {fmt_usd(portfolio.initial_deposit_usd, 0)})",
        f"💵 <b>Свободно / В сделках:</b> {fmt_usd(portfolio.cash_usd)} / {fmt_usd(portfolio.open_cost_usd)}",
        f"✅ <b>Реальная прибыль (Факт):</b> <b>{fmt_signed_usd(portfolio.realized_pnl_usd)}</b> "
        f"({fmt_signed_pct(portfolio.realized_pnl_pct)})",
        f"🌊 <b>Плавающий результат (В игре):</b> <b>{fmt_signed_usd(portfolio.unrealized_pnl_usd)}</b> "
        f"({fmt_signed_pct(portfolio.unrealized_pnl_pct)})",
        f"🏁 <b>Итого с фактом (MTM):</b> <b>{fmt_usd(portfolio.mtm_capital_usd)}</b> "
        f"({fmt_signed_usd(portfolio.total_pnl_usd)})",
        f"📌 Сделок: открыто <b>{portfolio.open_count}</b> · закрыто <b>{portfolio.closed_count}</b>\n",
        "<b>Стратегии:</b>",
    ]
    for b in portfolio.bots:
        st = status_badge(b.display_status)
        lines.append(
            f"{b.target.emoji} <b>{esc(b.target.name)}</b> · {st}\n"
            f"   Баланс: <b>{fmt_usd(b.mtm_equity_usd)}</b> · "
            f"Факт: <b>{fmt_signed_usd(b.realized_pnl_usd)}</b> · "
            f"Открыто: <b>{len(b.open_positions)}</b>"
        )

    kb = {
        "inline_keyboard": [
            [{"text": "🔄 Обновить", "callback_data": "ov:refresh"}],
        ]
    }
    return "\n".join(lines), kb


# ---------------------------------------------------------------------------
# 2. Strategies Menu & Detail Card
# ---------------------------------------------------------------------------


def format_strategies_menu(portfolio: PortfolioSnapshot) -> tuple[str, dict[str, Any]]:
    lines = ["🤖 <b>Стратегии портфеля</b>\nВыберите стратегию для подробной карточки и управления:\n"]
    for b in portfolio.bots:
        lines.append(
            f"{b.target.emoji} <b>{esc(b.target.name)}</b> — {status_badge(b.display_status)} · "
            f"Факт <b>{fmt_signed_usd(b.realized_pnl_usd)}</b>"
        )

    rows: list[list[dict[str, str]]] = []
    pair: list[dict[str, str]] = []
    for b in portfolio.bots:
        pair.append(
            {
                "text": f"{b.target.emoji} {b.target.name}",
                "callback_data": f"st:view:{b.target.id}",
            }
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    return "\n".join(lines), {"inline_keyboard": rows}


def format_strategy_card(b: BotSnapshot) -> tuple[str, dict[str, Any]]:
    f = b.financials
    wr_str = f"{f.win_rate_pct:.0f}% ({f.wins}W / {f.losses}L)" if f.win_rate_pct is not None else "—"
    roi_str = fmt_signed_pct(f.roi_on_turnover_pct) if f.roi_on_turnover_pct is not None else "—"
    avg_w = fmt_signed_usd(f.avg_win_usd) if f.avg_win_usd is not None else "—"
    avg_l = fmt_signed_usd(f.avg_loss_usd) if f.avg_loss_usd is not None else "—"
    dd_str = f"-{fmt_usd(f.max_drawdown_usd)} (-{f.max_drawdown_pct:.1f}%)" if f.max_drawdown_usd > 0 else "$0.00"

    lines = [
        f"{b.target.emoji} <b>{esc(b.target.name)}</b> · {status_badge(b.display_status)}",
    ]
    if not b.is_active and b.pause_reason:
        lines.append(f"<i>Причина паузы: {esc(humanize_pause_reason(b.pause_reason, bot=b))}</i>")
    lines.extend(
        [
            "",
            f"💼 Депозит: <b>{fmt_usd(b.initial_balance_usd, 0)}</b> · Баланс MTM: <b>{fmt_usd(b.mtm_equity_usd)}</b>",
            f"💵 Кэш: {fmt_usd(b.cash_usd)} · В сделках: {fmt_usd(b.open_cost_usd)} ({len(b.open_positions)})",
            f"✅ Факт PnL: <b>{fmt_signed_usd(b.realized_pnl_usd)}</b> ({fmt_signed_pct(b.realized_pnl_pct)})",
            f"🌊 Плавающий MTM: <b>{fmt_signed_usd(b.unrealized_pnl_usd)}</b> ({fmt_signed_pct(b.unrealized_pnl_pct)})",
            "",
            "<b>Финансовые показатели:</b>",
            f"• Оборот: <b>{fmt_usd(f.total_turnover_usd, 0)}</b> (закрытый {fmt_usd(f.closed_turnover_usd, 0)})",
            f"• ROI от оборота: <b>{roi_str}</b> · Винрейт: <b>{wr_str}</b>",
            f"• Ср. профит / убыток: <b>{avg_w}</b> / <b>{avg_l}</b>",
            f"• Макс. просадка: <b>{dd_str}</b>",
        ]
    )

    # Profile-specific block
    if b.target.module_type == "poly_copy" and b.top_whales:
        lines.append("\n<b>Топ-3 кита по PnL:</b>")
        for idx, w in enumerate(b.top_whales[:3], 1):
            wname = str(w["label"]).split(" · ")[0]
            lines.append(
                f"{idx}. <b>{esc(wname)}</b>: <b>{fmt_signed_usd(w['total_pnl'])}</b> "
                f"({w['wins']}W/{w['losses']}L)"
            )
    elif b.target.module_type == "poly_weather":
        h_parts = []
        for tag in ("+0d", "+1d", "+2d"):
            found = next((h for h in b.weather_horizons if h["horizon"] == tag), None)
            cnt = found["count"] if found else 0
            cost = found["cost_usd"] if found else 0.0
            h_parts.append(f"{tag}: <b>{cnt}</b> ({fmt_usd(cost, 0)})")
        lines.append("\n<b>Горизонты открытых позиций:</b>\n" + " · ".join(h_parts))
    elif b.target.module_type == "poly_crypto":
        assets = b.crypto_summary.get("assets") if isinstance(b.crypto_summary.get("assets"), dict) else {}
        if assets:
            parts = []
            for sym in ("BTC", "ETH", "SOL"):
                info = assets.get(sym) or {}
                spot = info.get("deribit_spot")
                iv = info.get("atm_iv_7d")
                if spot:
                    iv_s = f" IV {float(iv)*100:.0f}%" if iv else ""
                    parts.append(f"{sym} ${float(spot):,.0f}{iv_s}")
            if parts:
                lines.append("\n<b>Рынок Deribit:</b>\n" + " · ".join(parts))
    elif b.target.module_type == "poly_sport":
        ss = b.sport_summary
        prov = str(ss.get("provider_used") or "pinnacle_guest")
        p_parsed = int(ss.get("poly_matches_parsed") or 0)
        sharp_cnt = int(ss.get("sharp_events_count") or 0)
        if b.display_status == "standby":
            lines.append(
                f"\n<b>Статус фида линий:</b> 🟡 Ожидание ключа <code>ODDS_API_KEY</code> "
                f"(Pinnacle Guest HTTP 403)\nНайдено pre-match матчей Polymarket: <b>{p_parsed}</b>"
            )
        else:
            lines.append(
                f"\n<b>Статус фида линий:</b> 🟢 {esc(prov)} · "
                f"Pre-match: <b>{p_parsed}</b> · Sharp-линий: <b>{sharp_cnt}</b>"
            )

    toggle_label = "⏸ Пауза" if b.is_active else "▶️ Запустить"
    toggle_act = "pause" if b.is_active else "resume"
    kb = {
        "inline_keyboard": [
            [
                {"text": "📈 Позиции бота", "callback_data": f"op:{b.target.id}:1"},
                {"text": toggle_label, "callback_data": f"st:toggle:{b.target.id}:{toggle_act}"},
            ],
            [{"text": "◀️ Назад к стратегиям", "callback_data": "st:list"}],
        ]
    }
    return "\n".join(lines), kb


# ---------------------------------------------------------------------------
# 3. Open Positions (filtered + paginated, 8/page)
# ---------------------------------------------------------------------------


def _filter_bar(prefix: str, active_filter: str, bots: tuple[BotTarget, ...]) -> list[dict[str, str]]:
    row = [
        {
            "text": ("• Все •" if active_filter == "all" else "Все"),
            "callback_data": f"{prefix}:all:1",
        }
    ]
    for b in bots:
        lbl = f"• {b.short_name} •" if active_filter == b.id else b.short_name
        row.append({"text": lbl, "callback_data": f"{prefix}:{b.id}:1"})
    return row


def format_open_positions_page(
    portfolio: PortfolioSnapshot,
    bots: tuple[BotTarget, ...],
    bot_filter: str = "all",
    page: int = 1,
    per_page: int = 8,
) -> tuple[str, dict[str, Any]]:
    items = (
        portfolio.open_positions
        if bot_filter == "all"
        else [p for p in portfolio.open_positions if p.bot_id == bot_filter]
    )
    total = len(items)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(page, total_pages))
    slice_items = items[(page - 1) * per_page : page * per_page]

    f_title = "Все стратегии" if bot_filter == "all" else next((b.name for b in bots if b.id == bot_filter), bot_filter)
    lines = [f"📈 <b>Открытые сделки</b> ({esc(f_title)} · {total})\n"]

    if not slice_items:
        lines.append("<i>Открытых позиций по выбранному фильтру пока нет.</i>")
    else:
        for p in slice_items:
            mtm_icon = "🟢" if p.unrealized_pnl_usd >= 0 else "🔴"
            settle_str = fmt_tomsk_dt(p.settlement_utc)
            lines.append(
                f"{p.bot_emoji} <b>{esc(p.bot_short)}</b> · {esc(p.market_label[:55])}\n"
                f"   Исход: <b>{esc(p.outcome)}</b> · Ставка: {fmt_usd(p.cost_usd)} · "
                f"{mtm_icon} MTM: <b>{fmt_signed_usd(p.unrealized_pnl_usd)}</b>\n"
                f"   При победе: <b>{fmt_signed_usd(p.win_profit_usd)}</b> · Расчёт: {settle_str} Томск"
            )

    kb_rows: list[list[dict[str, str]]] = []
    if len(bots) > 1:
        kb_rows.append(_filter_bar("op", bot_filter, bots))
    if total_pages > 1:
        nav: list[dict[str, str]] = []
        if page > 1:
            nav.append({"text": "◀️", "callback_data": f"op:{bot_filter}:{page - 1}"})
        nav.append({"text": f"{page}/{total_pages}", "callback_data": f"op:{bot_filter}:{page}"})
        if page < total_pages:
            nav.append({"text": "▶️", "callback_data": f"op:{bot_filter}:{page + 1}"})
        kb_rows.append(nav)
    kb_rows.append([{"text": "🔄 Обновить", "callback_data": f"op:{bot_filter}:{page}"}])
    return "\n".join(lines), {"inline_keyboard": kb_rows}


# ---------------------------------------------------------------------------
# 4. Closed Positions (filtered + paginated, 10/page)
# ---------------------------------------------------------------------------


def close_badge(close_status: str) -> str:
    if close_status == "win":
        return "✅ Победа"
    if close_status == "loss":
        return "❌ Проигрыш"
    if close_status == "sold_profit":
        return "🟡 Продажа (+)"
    if close_status == "sold_loss":
        return "🟡 Продажа (−)"
    if close_status == "manual":
        return "⚙️ Вручную"
    return "⚪ Закрыто"


def format_closed_positions_page(
    portfolio: PortfolioSnapshot,
    bots: tuple[BotTarget, ...],
    bot_filter: str = "all",
    page: int = 1,
    per_page: int = 10,
) -> tuple[str, dict[str, Any]]:
    items = (
        portfolio.closed_positions
        if bot_filter == "all"
        else [p for p in portfolio.closed_positions if p.bot_id == bot_filter]
    )
    total = len(items)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(page, total_pages))
    slice_items = items[(page - 1) * per_page : page * per_page]

    f_title = "Все стратегии" if bot_filter == "all" else next((b.name for b in bots if b.id == bot_filter), bot_filter)
    tot_pnl = sum(p.realized_pnl_usd or 0.0 for p in items)
    lines = [
        f"📜 <b>Закрытия</b> ({esc(f_title)} · {total} | Итог: <b>{fmt_signed_usd(tot_pnl)}</b>)\n"
    ]

    if not slice_items:
        lines.append("<i>Закрытых сделок по выбранному фильтру пока нет.</i>")
    else:
        for p in slice_items:
            badge = close_badge(p.close_status)
            cost_s = fmt_usd(p.entry_cost_usd or p.cost_usd)
            pay_s = fmt_usd(p.payout_usd) if p.payout_usd is not None else "—"
            pnl_s = fmt_signed_usd(p.realized_pnl_usd) if p.realized_pnl_usd is not None else "—"
            roi_s = f" ({fmt_signed_pct(p.roi_pct)})" if p.roi_pct is not None else ""
            closed_t = fmt_tomsk_dt(p.closed_at)
            lines.append(
                f"{badge} · {p.bot_emoji} <b>{esc(p.bot_short)}</b> — {esc(p.market_label[:48])}\n"
                f"   {cost_s} → {pay_s} · PnL: <b>{pnl_s}</b>{roi_s} · {closed_t}"
            )

    kb_rows: list[list[dict[str, str]]] = []
    if len(bots) > 1:
        kb_rows.append(_filter_bar("cl", bot_filter, bots))
    if total_pages > 1:
        nav: list[dict[str, str]] = []
        if page > 1:
            nav.append({"text": "◀️", "callback_data": f"cl:{bot_filter}:{page - 1}"})
        nav.append({"text": f"{page}/{total_pages}", "callback_data": f"cl:{bot_filter}:{page}"})
        if page < total_pages:
            nav.append({"text": "▶️", "callback_data": f"cl:{bot_filter}:{page + 1}"})
        kb_rows.append(nav)
    return "\n".join(lines), {"inline_keyboard": kb_rows}


# ---------------------------------------------------------------------------
# 5. Control Panel (1-click per bot + Pause ALL / Resume ALL with confirm)
# ---------------------------------------------------------------------------


def format_control_panel(
    portfolio: PortfolioSnapshot,
    confirm_all: str | None = None,
    feedback: str = "",
) -> tuple[str, dict[str, Any]]:
    lines = ["⏸ <b>Управление стратегиями</b>\nВсе изменения мгновенно синхронизируются с веб-дашбордом PolyHub.\n"]
    if feedback:
        lines.append(f"<i>{esc(feedback)}</i>\n")

    kb_rows: list[list[dict[str, str]]] = []
    for b in portfolio.bots:
        st = status_badge(b.display_status)
        lines.append(f"{b.target.emoji} <b>{esc(b.target.name)}</b>: {st}")
        btn_txt = f"⏸ Пауза · {b.target.short_name}" if b.is_active else f"▶️ Запустить · {b.target.short_name}"
        act = "pause" if b.is_active else "resume"
        kb_rows.append([{"text": btn_txt, "callback_data": f"ctl:one:{b.target.id}:{act}"}])

    if len(portfolio.bots) > 1:
        if confirm_all in ("pause", "resume"):
            n_bots = len(portfolio.bots)
            action_ru = (
                f"поставить на ПАУЗУ все {n_bots} стратегии"
                if confirm_all == "pause"
                else f"ЗАПУСТИТЬ все {n_bots} стратегии"
            )
            lines.append(f"\n⚠️ <b>Подтвердите действие:</b> {action_ru}?")
            kb_rows.append(
                [
                    {"text": "✅ Подтвердить", "callback_data": f"ctl:all_exec:{confirm_all}"},
                    {"text": "✖️ Отмена", "callback_data": "ctl:refresh"},
                ]
            )
        else:
            kb_rows.append(
                [
                    {"text": "🛑 Пауза ВСЕМ", "callback_data": "ctl:all_ask:pause"},
                    {"text": "▶️ Запустить ВСЕ", "callback_data": "ctl:all_ask:resume"},
                ]
            )
    return "\n".join(lines), {"inline_keyboard": kb_rows}


# ---------------------------------------------------------------------------
# 6. Notification Settings Panel
# ---------------------------------------------------------------------------


def format_notifications_panel(
    prefs: dict[str, bool],
    bots: tuple[BotTarget, ...],
    feedback: str = "",
) -> tuple[str, dict[str, Any]]:
    def _tag(flag: bool) -> str:
        return "Вкл ✅" if flag else "Выкл ❌"

    lines = [
        "🔔 <b>Настройки уведомлений</b>\n",
        "Выберите типы событий и стратегии, по которым присылать живые алерты в этот чат:",
    ]
    if feedback:
        lines.append(f"\n<i>{esc(feedback)}</i>")

    kb_rows: list[list[dict[str, str]]] = [
        [{"text": f"🟢 Покупки (BUY): {_tag(prefs.get('event_buy', True))}", "callback_data": "nf:tog:event_buy"}],
        [
            {
                "text": f"🏁 Расчёты и продажи (RESOLVE/SELL): {_tag(prefs.get('event_close', True))}",
                "callback_data": "nf:tog:event_close",
            }
        ],
        [{"text": "🚨 Kill-Switch / Ошибки: Всегда Вкл 🔒", "callback_data": "nf:noop"}],
    ]

    pair: list[dict[str, str]] = []
    for b in bots:
        enabled = prefs.get(f"bot_{b.id}", True)
        mark = "✅" if enabled else "❌"
        pair.append({"text": f"{b.emoji} {b.short_name}: {mark}", "callback_data": f"nf:tog:bot_{b.id}"})
        if len(pair) == 2:
            kb_rows.append(pair)
            pair = []
    if pair:
        kb_rows.append(pair)

    kb_rows.append(
        [
            {
                "text": f"🌙 Ежедневный итог (22:00 Томск): {_tag(prefs.get('daily_summary', True))}",
                "callback_data": "nf:tog:daily_summary",
            }
        ]
    )
    kb_rows.append(
        [
            {
                "text": f"🧠 AI-сводка 22:00: {_tag(prefs.get('ai_daily_brief', True))}",
                "callback_data": "nf:tog:ai_daily_brief",
            }
        ]
    )
    kb_rows.append([{"text": "📤 Прислать сводку сейчас", "callback_data": "nf:send_daily"}])
    return "\n".join(lines), {"inline_keyboard": kb_rows}


# ---------------------------------------------------------------------------
# 6b. AI Portfolio Assistant Menu & Safe HTML Renderer
# ---------------------------------------------------------------------------


def format_ai_menu(
    ai_status: dict[str, Any],
    active_mode: bool = True,
    bots: tuple[BotTarget, ...] = (),
) -> tuple[str, dict[str, Any]]:
    configured = bool(ai_status.get("configured"))
    badge = "🟢 Онлайн · Google Vertex AI" if configured else "🟡 Ожидает /root/sim_bots/secrets/vertex_sa.json"
    mode_hint = (
        "💬 <b>Режим диалога включён</b> — просто напишите любой вопрос по портфелю в этот чат "
        "(или используйте <code>/ask ваш вопрос</code>)."
        if active_mode
        else "Напишите <code>/ask ваш вопрос</code> или выберите быстрый разбор ниже:"
    )
    if bots:
        mtypes = {b.module_type for b in bots}
        if len(bots) == 1:
            b0 = bots[0]
            detail_parts = ["баланс", "сделки", "фильтры входа"]
            if b0.module_type == "poly_copy":
                detail_parts = ["баланс", "сделки", "рейтинг и проскальзывание китов", "фильтры входа"]
            elif b0.module_type == "poly_crypto":
                detail_parts = ["баланс", "IV/RV Deribit", "направленность и воронку SKIP"]
            scope_line = (
                f"Анализирую живые данные стратегии <b>{esc(b0.name)}</b> "
                f"({', '.join(detail_parts)}) без изменения настроек и сделок."
            )
        else:
            names = ", ".join(esc(b.name) for b in bots)
            extras: list[str] = ["балансы"]
            if "poly_copy" in mtypes:
                extras.append("китов")
            if "poly_weather" in mtypes:
                extras.append("города Погоды v2")
            if "poly_crypto" in mtypes or "poly_sport" in mtypes:
                extras.append("фильтры Крипто/Спорта")
            scope_line = (
                f"Анализирую живые данные {len(bots)} стратегий ({names}: {', '.join(extras)}) "
                "без изменения настроек и сделок."
            )
    else:
        scope_line = (
            "Анализирую живые данные подключённых стратегий "
            "без изменения настроек и сделок."
        )

    text = (
        "🧠 <b>AI-Ассистент PolyHub</b> (<i>строго Read-Only</i>)\n"
        f"Статус: {badge}\n\n"
        f"{scope_line}\n\n"
        f"{mode_hint}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 Разбор за 24ч", "callback_data": "ai:quick:24h"},
                {"text": "📅 Аудит за 7д", "callback_data": "ai:quick:7d"},
            ],
            [{"text": "⚠️ Где убытки и почему?", "callback_data": "ai:quick:losses"}],
            [
                {"text": "🗑 Очистить диалог", "callback_data": "ai:clear"},
                {"text": "✖️ Выйти из AI-режима", "callback_data": "ai:exit"},
            ],
        ]
    }
    return text, kb


def format_ai_reply_html(raw_text: str, header: str = "🧠 <b>AI-Ассистент PolyHub</b>") -> str:
    """Safely convert Markdown-ish LLM output (**bold**, `code`) into Telegram HTML."""
    safe = html.escape((raw_text or "").strip())
    # Convert **bold** and `code` cleanly after escaping all raw HTML characters
    safe = re.sub(r"\*\*([^\n*]+?)\*\*", r"<b>\1</b>", safe)
    safe = re.sub(r"`([^`\n]+?)`", r"<code>\1</code>", safe)
    # Strip markdown heading hashes at start of line
    safe = re.sub(r"(?m)^#{1,3}\s+(.+)$", r"<b>\1</b>", safe)
    body = f"{header}\n\n{safe}"
    if len(body) > 4000:
        body = body[:3985] + "\n…"
    return body


# ---------------------------------------------------------------------------
# 7. Live Event Alerts & Daily Summary
# ---------------------------------------------------------------------------


def _parse_kill_switch_metrics(
    reason: str | None,
    bot: BotSnapshot | None = None,
) -> dict[str, Any]:
    """Extract structured numbers from pause_reason (both legacy and detailed formats) with BotSnapshot fallback."""
    r = (reason or "").strip()
    rl = r.lower()
    kind = "other"
    if "daily_loss" in rl or "daily loss" in rl:
        kind = "daily_loss"
    elif "drawdown" in rl:
        kind = "drawdown"
    elif "api_error" in rl or "consecutive" in rl:
        kind = "api_error"
    elif "manual" in rl:
        kind = "manual"

    mode_label = ""
    if "mtm" in rl or "плавающ" in rl:
        mode_label = "плавающий MTM-минус"
    elif "(факт)" in rl:
        mode_label = "фактический убыток"
    elif bot is not None and kind in ("drawdown", "daily_loss"):
        if bot.unrealized_pnl_usd < -0.01 and bot.realized_pnl_usd >= -0.01:
            mode_label = "плавающий MTM-минус"
        elif bot.unrealized_pnl_usd < -0.01:
            mode_label = "факт + плавающий MTM"
        else:
            mode_label = "фактический убыток"

    peak_val: float | None = None
    cur_val: float | None = None
    pct_val: float | None = None
    limit_val: float | None = None

    # Format 1 (new): "peak $2,491.73 -> $1,848.93 (-25.8% >= -25.0%..." or "$2,212.16 -> $1,750.00 (-20.9% <= -20.0%..."
    m_arrow = re.search(r"\$([\d,]+(?:\.\d+)?)\s*->\s*\$([\d,]+(?:\.\d+)?)", r)
    if m_arrow:
        peak_val = float(m_arrow.group(1).replace(",", ""))
        cur_val = float(m_arrow.group(2).replace(",", ""))
    else:
        # Format 2 (legacy): "from peak $2,491.73" and "-642.80$"
        m_peak = re.search(r"from\s+peak\s+\$([\d,]+(?:\.\d+)?)", rl)
        if m_peak:
            peak_val = float(m_peak.group(1).replace(",", ""))
            m_dd_usd = re.search(r"-([\d,]+(?:\.\d+)?)\$", r)
            if m_dd_usd:
                cur_val = max(0.0, peak_val - float(m_dd_usd.group(1).replace(",", "")))

    # Extract percentage and threshold: "(-25.80% >= 25.0%" or "(-25.8% >= -25.0%" or "(-20.9% <= -20.0%"
    m_pct = re.search(r"([+-]?\d+(?:\.\d+)?)%\s*(?:>=|<=)\s*([+-]?\d+(?:\.\d+)?)%", r)
    if m_pct:
        pct_val = abs(float(m_pct.group(1)))
        limit_val = abs(float(m_pct.group(2)))

    # Fallbacks from BotSnapshot when pause_reason omits numbers (e.g., sport/weather compact reasons)
    if bot is not None:
        if kind == "drawdown":
            if peak_val is None and bot.peak_equity_usd > 0:
                peak_val = bot.peak_equity_usd
            if cur_val is None:
                cur_val = bot.mtm_equity_usd
            if pct_val is None and peak_val and peak_val > 0 and cur_val is not None:
                pct_val = max(0.0, (peak_val - cur_val) / peak_val * 100.0)
        elif kind == "daily_loss":
            if peak_val is None and bot.daily_start_equity_usd > 0:
                peak_val = bot.daily_start_equity_usd
            if cur_val is None:
                cur_val = bot.mtm_equity_usd
            if pct_val is None and peak_val and peak_val > 0 and cur_val is not None:
                pct_val = max(0.0, (peak_val - cur_val) / peak_val * 100.0)

    return {
        "kind": kind,
        "mode_label": mode_label,
        "peak_or_start": peak_val,
        "current_equity": cur_val,
        "drop_pct": pct_val,
        "limit_pct": limit_val,
    }


def humanize_pause_reason(reason: str | None, bot: BotSnapshot | None = None) -> str:
    r = (reason or "").strip()
    if not r:
        return "ручная пауза"
    info = _parse_kill_switch_metrics(r, bot=bot)
    kind = info["kind"]
    mode_suffix = f" ({info['mode_label']})" if info["mode_label"] else ""

    if kind == "drawdown":
        base = f"превышена максимальная просадка от пика{mode_suffix}"
        if info["peak_or_start"] is not None and info["current_equity"] is not None:
            lim_s = f" при лимите -{info['limit_pct']:.1f}%" if info["limit_pct"] is not None else ""
            pct_s = f"-{info['drop_pct']:.1f}%" if info["drop_pct"] is not None else ""
            detail = f": {fmt_usd(info['peak_or_start'])} → {fmt_usd(info['current_equity'])}"
            if pct_s or lim_s:
                detail += f" (просадка {pct_s}{lim_s})"
            return base + detail
        if info["drop_pct"] is not None:
            lim_s = f" при лимите -{info['limit_pct']:.1f}%" if info["limit_pct"] is not None else ""
            return f"{base} (-{info['drop_pct']:.1f}%{lim_s})"
        return base

    if kind == "daily_loss":
        base = f"превышен дневной стоп-лосс{mode_suffix}"
        if info["peak_or_start"] is not None and info["current_equity"] is not None:
            lim_s = f" при лимите -{info['limit_pct']:.1f}%" if info["limit_pct"] is not None else ""
            pct_s = f"-{info['drop_pct']:.1f}%" if info["drop_pct"] is not None else ""
            detail = f": {fmt_usd(info['peak_or_start'])} → {fmt_usd(info['current_equity'])}"
            if pct_s or lim_s:
                detail += f" (просадка {pct_s}{lim_s})"
            return base + detail
        if info["drop_pct"] is not None:
            lim_s = f" при лимите -{info['limit_pct']:.1f}%" if info["limit_pct"] is not None else ""
            return f"{base} (-{info['drop_pct']:.1f}%{lim_s})"
        return base

    if "reconcile_drift" in r.lower():
        return f"расхождение сверки БД с on-chain / CLOB ({r})"
    if "commit_failed" in r.lower():
        return f"сбой записи исполненного live-ордера в БД ({r})"
    if "clob_insufficient_balance" in r.lower() or "insufficient_balance" in r.lower():
        return f"недостаточно баланса/allowance на CLOB ({r})"
    if "accounting_mismatch" in r.lower():
        return f"расхождение бухгалтерии БД ({r})"
    if kind == "api_error":
        return "серия ошибок API биржи"
    if kind == "manual":
        return "остановлено вручную"
    return r


def format_critical_event_alert(
    bot: BotTarget,
    event_kind: str,
    detail: str,
    *,
    market: str = "",
    outcome: str = "",
    size_usd: float | None = None,
    order_id: str = "",
) -> str:
    """Format high-priority operational alerts (CLOB_INSUFFICIENT_BALANCE, COMMIT_FAILED, reconcile_drift)."""
    kind_u = (event_kind or "CRITICAL_EVENT").strip().upper()
    if kind_u == "CLOB_INSUFFICIENT_BALANCE":
        title = f"🚨 <b>CLOB_INSUFFICIENT_BALANCE · {bot.emoji} {esc(bot.name)}</b>"
        summary = "⚠️ Биржа отклонила ордер из-за нехватки баланса или allowance."
    elif kind_u == "COMMIT_FAILED":
        title = f"🚨 <b>COMMIT_FAILED · {bot.emoji} {esc(bot.name)}</b>"
        summary = "⚠️ Ордер исполнен на CLOB, но не записан в SQLite — требуется сверка."
    else:
        title = f"🚨 <b>КРИТИЧЕСКИЙ АЛЕРТ ({esc(kind_u)}) · {bot.emoji} {esc(bot.name)}</b>"
        summary = "⚠️ Зафиксировано критическое событие исполнения."

    lines = [title, "", summary]
    if market:
        lines.append(f"📌 {esc(market[:100])}")
    if outcome:
        lines.append(f"🎯 Исход: <b>{esc(outcome)}</b>")
    if size_usd is not None and size_usd > 0:
        lines.append(f"💵 Размер: <b>{fmt_usd(size_usd)}</b>")
    if order_id:
        lines.append(f"🆔 Order ID: <code>{esc(order_id[:24])}</code>")
    if detail:
        lines.append(f"• Детали: <code>{esc(detail[:260])}</code>")
    return "\n".join(lines)


def format_buy_alert(
    bot: BotTarget,
    market: str,
    outcome: str,
    size_usd: float,
    price: float,
    shares: float,
    cash_usd: float,
    edge: float | None = None,
    whale_label: str = "",
) -> str:
    win_net = max(0.0, shares) - size_usd
    meta_parts: list[str] = []
    if whale_label:
        meta_parts.append(f"Кит: <b>{esc(whale_label.split(' · ')[0])}</b>")
    if edge is not None and edge != 0:
        meta_parts.append(f"Edge: <b>{edge * 100:+.1f}%</b>")
    meta_line = f"\nℹ️ {' · '.join(meta_parts)}" if meta_parts else ""
    return (
        f"🟢 <b>Покупка · {bot.emoji} {esc(bot.name)}</b>\n\n"
        f"📌 {esc(market[:100])}\n"
        f"🎯 Исход: <b>{esc(outcome)}</b> · Вход: <b>${price:.3f}</b>{meta_line}\n"
        f"💵 Ставка: <b>{fmt_usd(size_usd)}</b> · При победе: <b>{fmt_signed_usd(win_net)}</b>\n"
        f"💼 Свободный кэш стратегии: <b>{fmt_usd(cash_usd)}</b>"
    )


def format_close_alert(
    bot: BotTarget,
    action: str,
    market: str,
    outcome: str,
    entry_cost_usd: float,
    payout_usd: float,
    pnl_usd: float,
    updated_equity_usd: float,
) -> str:
    act = action.upper()
    if act in ("SELL", "TAKE_PROFIT"):
        header = f"🟡 <b>Продажа · {bot.emoji} {esc(bot.name)}</b>"
    elif pnl_usd > 0.004:
        header = f"✅ <b>Победа · {bot.emoji} {esc(bot.name)}</b>"
    else:
        header = f"❌ <b>Проигрыш · {bot.emoji} {esc(bot.name)}</b>"

    roi_s = f" ({fmt_signed_pct(pnl_usd / entry_cost_usd * 100.0)})" if entry_cost_usd > 0.004 else ""
    return (
        f"{header}\n\n"
        f"📌 {esc(market[:100])}\n"
        f"🎯 Исход: <b>{esc(outcome)}</b>\n"
        f"💵 Ставка → Выплата: <b>{fmt_usd(entry_cost_usd)}</b> → <b>{fmt_usd(payout_usd)}</b>\n"
        f"📊 Чистый PnL: <b>{fmt_signed_usd(pnl_usd)}</b>{roi_s}\n"
        f"💼 Обновлённый баланс: <b>{fmt_usd(updated_equity_usd)}</b>"
    )


def format_kill_switch_alert(
    bot: BotSnapshot,
    pause_reason: str,
) -> tuple[str, dict[str, Any]]:
    info = _parse_kill_switch_metrics(pause_reason, bot=bot)
    reason_text = humanize_pause_reason(pause_reason, bot=bot)
    extra_lines: list[str] = []
    if info["kind"] in ("drawdown", "daily_loss") and info["peak_or_start"] is not None and info["current_equity"] is not None:
        lbl = "Пик капитала → Текущий капитал" if info["kind"] == "drawdown" else "Старт дня → Текущий капитал"
        pct_s = f"-{info['drop_pct']:.1f}%" if info["drop_pct"] is not None else "—"
        lim_s = f" при лимите -{info['limit_pct']:.1f}%" if info["limit_pct"] is not None else ""
        extra_lines.append(
            f"• {lbl}: <b>{fmt_usd(info['peak_or_start'])} → {fmt_usd(info['current_equity'])}</b> "
            f"(просадка <b>{pct_s}</b>{lim_s})"
        )

    lines = [
        f"🚨 <b>KILL-SWITCH · {bot.target.emoji} {esc(bot.target.name)}</b>\n",
        "⚠️ Стратегия автоматически поставлена на паузу.",
        f"• Причина: <b>{esc(reason_text)}</b>",
        *extra_lines,
        f"• Баланс MTM (с открытыми): <b>{fmt_usd(bot.mtm_equity_usd)}</b> "
        f"(плавающий PnL <b>{fmt_signed_usd(bot.unrealized_pnl_usd)}</b>)",
        f"• Баланс (Факт): <b>{fmt_usd(bot.realized_equity_usd)}</b> "
        f"(общий факт PnL <b>{fmt_signed_usd(bot.realized_pnl_usd)}</b> · 24ч {fmt_signed_usd(bot.realized_pnl_24h)})\n",
        "Новые сделки приостановлены. Открытые позиции продолжают отслеживаться.",
    ]
    text = "\n".join(lines)
    kb = {
        "inline_keyboard": [
            [{"text": "▶️ Возобновить торговлю", "callback_data": f"ks:resume:{bot.target.id}"}],
        ]
    }
    return text, kb


def format_daily_summary(portfolio: PortfolioSnapshot) -> str:
    day_str = portfolio.collected_at_utc.astimezone(TOMSK_TZ).strftime("%d.%m.%Y")
    tot_buys_24h = sum(b.buys_24h for b in portfolio.bots)
    tot_closes_24h = sum(b.closes_24h for b in portfolio.bots)
    tot_pnl_24h = sum(b.realized_pnl_24h for b in portfolio.bots)

    lines = [
        f"🌙 <b>Ежедневный итог портфеля · {day_str} (22:00 Томск)</b>\n",
        f"📈 <b>За 24 часа:</b> покупок <b>{tot_buys_24h}</b> · закрытий <b>{tot_closes_24h}</b> · "
        f"факт PnL <b>{fmt_signed_usd(tot_pnl_24h)}</b>",
        f"💼 <b>Капитал (Факт):</b> <b>{fmt_usd(portfolio.realized_capital_usd)}</b> "
        f"(+{fmt_usd(portfolio.realized_pnl_usd)} / {fmt_signed_pct(portfolio.realized_pnl_pct)})"
        if portfolio.realized_pnl_usd >= 0
        else f"💼 <b>Капитал (Факт):</b> <b>{fmt_usd(portfolio.realized_capital_usd)}</b> "
        f"({fmt_signed_usd(portfolio.realized_pnl_usd)} / {fmt_signed_pct(portfolio.realized_pnl_pct)})",
        f"🌊 <b>Плавающий MTM:</b> <b>{fmt_signed_usd(portfolio.unrealized_pnl_usd)}</b> · "
        f"Открыто позиций: <b>{portfolio.open_count}</b>\n",
        "<b>Разбивка по стратегиям:</b>",
    ]
    for b in portfolio.bots:
        lines.append(
            f"{b.target.emoji} <b>{esc(b.target.name)}</b> ({status_badge(b.display_status)}): "
            f"24ч <b>{fmt_signed_usd(b.realized_pnl_24h)}</b> · "
            f"Баланс <b>{fmt_usd(b.mtm_equity_usd)}</b>"
        )
    return "\n".join(lines)
