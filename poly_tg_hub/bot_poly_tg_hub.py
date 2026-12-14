"""poly_tg_hub — Unified Telegram Control Hub (@news_poly1_bot / PolyHub Control).

- Strict ALLOWED_CHAT_IDS access control (silent ignore for all unauthorized chats).
- Persistent 2-column × 3-row ReplyKeyboardMarkup menu + full inline drill-downs.
- Strictly read-only (:ro) strategy DB access; state toggles delegated via Unix-socket control bridge.
- 10-second live event watcher (BUY, RESOLVE/SELL, KILL-SWITCH) + 22:00 Tomsk daily summary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
from pathlib import Path
from typing import Any

import httpx

# Ensure shared read-only `ai_analyst` package is importable both in Docker (/app/ai_analyst) and local dev
_HERE = Path(__file__).resolve().parent
for _cand in (_HERE, _HERE.parent):
    if (_cand / "ai_analyst").is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from ai_analyst import PortfolioAnalyst, build_facts_from_sqlite  # noqa: E402

from src.config import HubConfig, load_config
from src.control_client import ControlBridgeClient
from src.formatter import (
    BTN_AI,
    BTN_CLOSED,
    BTN_CONTROL,
    BTN_NOTIFS,
    BTN_OPEN,
    BTN_OVERVIEW,
    BTN_STRATEGIES,
    build_main_reply_keyboard,
    format_ai_menu,
    format_ai_reply_html,
    format_closed_positions_page,
    format_control_panel,
    format_daily_summary,
    format_notifications_panel,
    format_open_positions_page,
    format_overview,
    format_strategies_menu,
    format_strategy_card,
    format_welcome_message,
    with_env_badge,
)
from src.reader import PortfolioSnapshot, TelemetryReader
from src.state_db import HubStateDB
from src.watcher import EventWatcher

logger = logging.getLogger("poly_tg_hub")

AI_QUICK_PROMPTS: dict[str, str] = {
    "24h": "Сделай разбор итогов портфеля за последние 24 часа: капитал, закрытый и плавающий PnL, лучшие и худшие сделки.",
    "7d": "Сделай аудит портфеля за последние 7 дней по всем 4 стратегиям, городам Погоды v2 и китам Копитрейдера (учитывая правило <15 сделок).",
    "losses": "Где сейчас основные убытки (закрытые и в открытых позициях) и почему? Что стоит только наблюдать из-за малой выборки?",
}


class PolyTgHub:
    def __init__(
        self,
        cfg: HubConfig,
        control_client: ControlBridgeClient | None = None,
        analyst: PortfolioAnalyst | None = None,
        enable_network: bool = True,
    ) -> None:
        self.cfg = cfg
        self.state_db = HubStateDB(cfg.state_db_path)
        self.reader = TelemetryReader(
            cfg.bots,
            clob_cache_ttl_seconds=cfg.clob_cache_ttl_seconds,
            enable_network=enable_network,
        )
        self.control = control_client or ControlBridgeClient(
            socket_path=cfg.control_socket_path,
            secret=cfg.control_bridge_secret,
        )
        self.analyst = analyst or PortfolioAnalyst()
        self._base_url = f"https://api.telegram.org/bot{cfg.bot_token}"
        self._tg = httpx.AsyncClient(
            timeout=httpx.Timeout(35.0, connect=10.0),
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
        )
        self._send_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._offset = int(self.state_db.get_meta("telegram_offset", "0") or "0")
        self.watcher = EventWatcher(
            cfg=cfg,
            state_db=self.state_db,
            reader=self.reader,
            send_alert=self.broadcast_alert,
            ai_brief_generator=self._generate_daily_ai_brief,
        )

    def _bot_db_map(self) -> dict[str, str]:
        return {b.id: b.db_path for b in self.cfg.bots}

    async def _generate_daily_ai_brief(self, portfolio: PortfolioSnapshot) -> str | None:
        if not self.analyst.is_configured:
            return None
        facts = build_facts_from_sqlite(portfolio, self._bot_db_map())
        reply = await self.analyst.generate_daily_brief(facts, channel="telegram")
        if not reply.ok or not reply.answer:
            return None
        hdr = "🧠 <b>Ежедневный AI-разбор (22:00 Томск)</b>"
        if self.cfg.env_badge:
            hdr = f"🧠 <b>Ежедневный AI-разбор {self.cfg.env_badge} (22:00 Томск)</b>"
        return format_ai_reply_html(reply.answer, header=hdr)

    async def _answer_ai_question(self, chat_id: int, question: str) -> None:
        await self.api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        portfolio = await self.reader.collect_portfolio()
        facts = build_facts_from_sqlite(portfolio, self._bot_db_map())
        history = self.state_db.get_ai_history(chat_id, limit=10)
        reply = await self.analyst.ask(question, facts, history=history, channel="telegram")
        if reply.ok:
            self.state_db.append_ai_message(chat_id, "user", question)
            self.state_db.append_ai_message(chat_id, "assistant", reply.answer)
        html_msg = format_ai_reply_html(reply.answer)
        kb = {
            "inline_keyboard": [
                [
                    {"text": "📊 24ч", "callback_data": "ai:quick:24h"},
                    {"text": "📅 7д", "callback_data": "ai:quick:7d"},
                    {"text": "⚠️ Убытки", "callback_data": "ai:quick:losses"},
                ],
                [{"text": "✖️ Выйти из AI-режима", "callback_data": "ai:exit"}],
            ]
        }
        await self.send_message(chat_id, html_msg, reply_markup=kb)

    def _set_ai_mode(self, chat_id: int, enabled: bool) -> None:
        self.state_db.set_meta(f"ai_mode_{chat_id}", "1" if enabled else "0")

    def _is_ai_mode(self, chat_id: int) -> bool:
        return self.state_db.get_meta(f"ai_mode_{chat_id}", "0") == "1"

    def request_stop(self) -> None:
        self._stop_event.set()

    async def close(self) -> None:
        await self.analyst.aclose()
        await self._tg.aclose()
        await self.reader.aclose()
        self.state_db.close()

    async def _sleep_cancelable(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------------
    # Telegram Bot API helpers
    # ------------------------------------------------------------------

    async def api_call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._send_lock:
            resp = await self._tg.post(f"{self._base_url}/{method}", json=payload)
            if resp.status_code != 200:
                logger.warning("Telegram %s HTTP %s: %s", method, resp.status_code, resp.text[:300])
                return {"ok": False, "status_code": resp.status_code, "description": resp.text[:300]}
            return resp.json()

    async def get_me(self) -> dict[str, Any]:
        resp = await self._tg.get(f"{self._base_url}/getMe")
        resp.raise_for_status()
        return resp.json()

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if not self.cfg.is_chat_allowed(chat_id):
            return
        final_text = with_env_badge(text, self.cfg.env_badge) if self.cfg.env_badge else text
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": final_text[:4090],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self.api_call("sendMessage", payload)

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if not self.cfg.is_chat_allowed(chat_id):
            return
        final_text = with_env_badge(text, self.cfg.env_badge) if self.cfg.env_badge else text
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": final_text[:4090],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = await self.api_call("editMessageText", payload)
        # Ignore benign Telegram "message is not modified" responses
        if not res.get("ok") and "message is not modified" not in str(res.get("description", "")).lower():
            logger.debug("editMessageText note: %s", res)

    async def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:180]
        await self.api_call("answerCallbackQuery", payload)

    async def broadcast_alert(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        for chat_id in sorted(self.cfg.allowed_chat_ids):
            await self.send_message(chat_id, text, reply_markup=reply_markup)

    # ------------------------------------------------------------------
    # Update dispatcher (strict ALLOWED_CHAT_IDS enforcement)
    # ------------------------------------------------------------------

    async def handle_update(self, update: dict[str, Any]) -> bool:
        """Process a single Telegram update. Returns False if silently ignored (unauthorized)."""
        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            chat_id = (msg.get("chat") or {}).get("id")
            if not self.cfg.is_chat_allowed(chat_id):
                return False
            await self._handle_message(int(chat_id), str(msg.get("text") or "").strip())
            return True

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cq = update["callback_query"]
            msg = cq.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id")
            if not self.cfg.is_chat_allowed(chat_id):
                return False
            await self._handle_callback(
                chat_id=int(chat_id),
                message_id=int(msg.get("message_id") or 0),
                callback_id=str(cq.get("id") or ""),
                data=str(cq.get("data") or ""),
            )
            return True

        return False

    async def _handle_message(self, chat_id: int, text: str) -> None:
        if not text:
            return
        cmd = text.split()[0].lower().split("@")[0]

        if cmd in ("/start", "/menu"):
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            await self.send_message(
                chat_id,
                format_welcome_message(
                    portfolio,
                    hub_title=self.cfg.hub_title,
                    env_badge=self.cfg.env_badge,
                ),
                reply_markup=build_main_reply_keyboard(),
            )
            return

        if text == BTN_AI or cmd == "/ai":
            self._set_ai_mode(chat_id, True)
            body, kb = format_ai_menu(self.analyst.status_info, active_mode=True)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if cmd == "/ask":
            parts_q = text.split(None, 1)
            q_text = parts_q[1].strip() if len(parts_q) > 1 else ""
            if not q_text:
                self._set_ai_mode(chat_id, True)
                body, kb = format_ai_menu(self.analyst.status_info, active_mode=True)
                await self.send_message(chat_id, body, reply_markup=kb)
                return
            await self._answer_ai_question(chat_id, q_text)
            return

        if text == BTN_OVERVIEW or cmd in ("/overview", "/status"):
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_overview(portfolio)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if text == BTN_STRATEGIES or cmd == "/strategies":
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_strategies_menu(portfolio)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if text == BTN_OPEN or cmd == "/positions":
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_open_positions_page(portfolio, self.cfg.bots, bot_filter="all", page=1)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if text == BTN_CLOSED or cmd == "/closed":
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_closed_positions_page(portfolio, self.cfg.bots, bot_filter="all", page=1)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if text == BTN_CONTROL or cmd == "/control":
            self._set_ai_mode(chat_id, False)
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_control_panel(portfolio)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        if text == BTN_NOTIFS or cmd == "/notifications":
            self._set_ai_mode(chat_id, False)
            prefs = self.state_db.get_prefs()
            body, kb = format_notifications_panel(prefs, self.cfg.bots)
            await self.send_message(chat_id, body, reply_markup=kb)
            return

        # Free-form question while AI dialog mode is active
        if self._is_ai_mode(chat_id) and not text.startswith("/"):
            await self._answer_ai_question(chat_id, text)
            return

        # Fallback: show persistent keyboard hint
        await self.send_message(
            chat_id,
            "Выберите раздел в меню ниже 👇 (или напишите <code>/ask ваш вопрос</code> для AI-Ассистента).",
            reply_markup=build_main_reply_keyboard(),
        )

    async def _handle_callback(
        self,
        chat_id: int,
        message_id: int,
        callback_id: str,
        data: str,
    ) -> None:
        parts = data.split(":")
        prefix = parts[0] if parts else ""

        if prefix == "ov" and len(parts) >= 2 and parts[1] == "refresh":
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_overview(portfolio)
            await self.edit_message(chat_id, message_id, body, reply_markup=kb)
            await self.answer_callback(callback_id, "Обновлено")
            return

        if prefix == "st":
            sub = parts[1] if len(parts) > 1 else "list"
            if sub == "list":
                portfolio = await self.reader.collect_portfolio()
                body, kb = format_strategies_menu(portfolio)
                await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id)
                return
            if sub == "view" and len(parts) >= 3:
                bid = parts[2]
                portfolio = await self.reader.collect_portfolio()
                bsnap = next((b for b in portfolio.bots if b.target.id == bid), None)
                if bsnap is not None:
                    body, kb = format_strategy_card(bsnap)
                    await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id)
                return
            if sub == "toggle" and len(parts) >= 4:
                bid, act = parts[2], parts[3]
                res = await self.control.toggle_bot(bid, act)
                portfolio = await self.reader.collect_portfolio()
                bsnap = next((b for b in portfolio.bots if b.target.id == bid), None)
                if bsnap is not None:
                    body, kb = format_strategy_card(bsnap)
                    await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                toast = "Выполнено" if res.get("ok") else f"Ошибка: {res.get('error', '?')}"
                await self.answer_callback(callback_id, toast)
                return

        if prefix == "op" and len(parts) >= 3:
            bfilter = parts[1]
            page = int(parts[2]) if parts[2].isdigit() else 1
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_open_positions_page(portfolio, self.cfg.bots, bot_filter=bfilter, page=page)
            await self.edit_message(chat_id, message_id, body, reply_markup=kb)
            await self.answer_callback(callback_id)
            return

        if prefix == "cl" and len(parts) >= 3:
            bfilter = parts[1]
            page = int(parts[2]) if parts[2].isdigit() else 1
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_closed_positions_page(portfolio, self.cfg.bots, bot_filter=bfilter, page=page)
            await self.edit_message(chat_id, message_id, body, reply_markup=kb)
            await self.answer_callback(callback_id)
            return

        if prefix == "ctl":
            sub = parts[1] if len(parts) > 1 else "refresh"
            if sub == "one" and len(parts) >= 4:
                bid, act = parts[2], parts[3]
                res = await self.control.toggle_bot(bid, act)
                portfolio = await self.reader.collect_portfolio()
                bname = next((b.name for b in self.cfg.bots if b.id == bid), bid)
                fb = (
                    f"{bname}: {'поставлен на паузу' if act == 'pause' else 'запущен'}."
                    if res.get("ok")
                    else f"Ошибка управления {bname}: {res.get('error')}"
                )
                body, kb = format_control_panel(portfolio, feedback=fb)
                await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id, fb)
                return
            if sub == "all_ask" and len(parts) >= 3:
                act = parts[2]
                portfolio = await self.reader.collect_portfolio()
                body, kb = format_control_panel(portfolio, confirm_all=act)
                await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id)
                return
            if sub == "all_exec" and len(parts) >= 3:
                act = parts[2]
                ok_cnt = 0
                for b in self.cfg.bots:
                    res = await self.control.toggle_bot(b.id, act)
                    if res.get("ok"):
                        ok_cnt += 1
                portfolio = await self.reader.collect_portfolio()
                fb = (
                    f"Все стратегии ({ok_cnt}/{len(self.cfg.bots)}) "
                    f"{'поставлены на паузу' if act == 'pause' else 'возобновлены'}."
                )
                body, kb = format_control_panel(portfolio, feedback=fb)
                await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id, fb)
                return
            portfolio = await self.reader.collect_portfolio()
            body, kb = format_control_panel(portfolio)
            await self.edit_message(chat_id, message_id, body, reply_markup=kb)
            await self.answer_callback(callback_id)
            return

        if prefix == "nf":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "tog" and len(parts) >= 3:
                key = parts[2]
                prefs = self.state_db.toggle_pref(key)
                body, kb = format_notifications_panel(prefs, self.cfg.bots)
                await self.edit_message(chat_id, message_id, body, reply_markup=kb)
                await self.answer_callback(callback_id, "Сохранено")
                return
            if sub == "send_daily":
                portfolio = await self.reader.collect_portfolio()
                await self.send_message(chat_id, format_daily_summary(portfolio))
                prefs = self.state_db.get_prefs()
                if prefs.get("ai_daily_brief", True):
                    ai_msg = await self._generate_daily_ai_brief(portfolio)
                    if ai_msg:
                        await self.send_message(chat_id, ai_msg)
                await self.answer_callback(callback_id, "Сводка отправлена")
                return
            if sub == "noop":
                await self.answer_callback(callback_id, "Kill-Switch алерты всегда включены для безопасности")
                return

        if prefix == "ai":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "quick" and len(parts) >= 3:
                q_key = parts[2]
                prompt = AI_QUICK_PROMPTS.get(q_key)
                if prompt:
                    await self.answer_callback(callback_id, "Анализирую…")
                    await self._answer_ai_question(chat_id, prompt)
                    return
            if sub == "clear":
                self.state_db.clear_ai_history(chat_id)
                await self.answer_callback(callback_id, "Контекст диалога очищен")
                return
            if sub == "exit":
                self._set_ai_mode(chat_id, False)
                await self.answer_callback(callback_id, "AI-режим выключен")
                await self.send_message(
                    chat_id,
                    "Режим диалога с AI-Ассистентом выключен. В любой момент можно вернуться кнопкой <b>🧠 AI-Ассистент</b> или командой <code>/ask</code>.",
                    reply_markup=build_main_reply_keyboard(),
                )
                return

        if prefix == "ks" and len(parts) >= 3 and parts[1] == "resume":
            bid = parts[2]
            res = await self.control.toggle_bot(bid, "resume")
            bname = next((b.name for b in self.cfg.bots if b.id == bid), bid)
            if res.get("ok"):
                await self.answer_callback(callback_id, f"{bname} возобновлён!")
                await self.send_message(
                    chat_id,
                    f"▶️ <b>{bname}</b> возобновлён после Kill-Switch (синхронно с PolyHub).",
                )
            else:
                await self.answer_callback(callback_id, f"Ошибка: {res.get('error', '?')}")
            return

        await self.answer_callback(callback_id)

    # ------------------------------------------------------------------
    # Background loops
    # ------------------------------------------------------------------

    async def _polling_loop(self) -> None:
        logger.info(
            "Starting Telegram getUpdates polling (allowed_chat_ids=%s)",
            sorted(self.cfg.allowed_chat_ids),
        )
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                resp = await self._tg.get(
                    f"{self._base_url}/getUpdates",
                    params={
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": json.dumps(["message", "callback_query"]),
                    },
                )
                if resp.status_code == 409:
                    logger.error("Telegram 409 Conflict — another poller is active! Retrying in %.0fs", backoff)
                    await self._sleep_cancelable(backoff)
                    backoff = min(backoff * 2.0, 30.0)
                    continue
                if resp.status_code != 200:
                    logger.warning("getUpdates HTTP %s: %s", resp.status_code, resp.text[:200])
                    await self._sleep_cancelable(backoff)
                    backoff = min(backoff * 2.0, 30.0)
                    continue

                backoff = 2.0
                payload = resp.json()
                for upd in payload.get("result") or []:
                    uid = int(upd.get("update_id", 0))
                    if uid >= self._offset:
                        self._offset = uid + 1
                        self.state_db.set_meta("telegram_offset", str(self._offset))
                    try:
                        await self.handle_update(upd)
                    except Exception as exc:
                        logger.exception("Error handling update %s: %s", uid, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Polling error: %s", exc)
                await self._sleep_cancelable(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def _watcher_loop(self) -> None:
        # Immediately seed cursors before entering wait interval
        try:
            await self.watcher.poll_once()
        except Exception as exc:
            logger.exception("Initial watcher seed error: %s", exc)

        while not self._stop_event.is_set():
            await self._sleep_cancelable(self.cfg.watcher_interval_seconds)
            if self._stop_event.is_set():
                break
            try:
                await self.watcher.poll_once()
                await self.watcher.check_daily_summary()
            except Exception as exc:
                logger.exception("Watcher cycle error: %s", exc)

    async def run(self) -> None:
        if not self.cfg.bot_token:
            raise RuntimeError("POLY_TG_HUB_TOKEN is not configured")
        if not self.cfg.allowed_chat_ids:
            raise RuntimeError("ALLOWED_CHAT_IDS is empty — refusing to start without owner allowlist")

        me = await self.get_me()
        res = me.get("result") or {}
        logger.info(
            "Connected to Telegram as @%s (%s, id=%s) | monitoring %d :ro databases",
            res.get("username"),
            res.get("first_name"),
            res.get("id"),
            len(self.cfg.bots),
        )

        # Register clean slash commands
        await self.api_call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "Открыть меню PolyHub Control"},
                    {"command": "menu", "description": "Показать постоянную клавиатуру"},
                    {"command": "overview", "description": "Обзор портфеля"},
                    {"command": "strategies", "description": "Карточки стратегий"},
                    {"command": "positions", "description": "Открытые сделки"},
                    {"command": "closed", "description": "Последние закрытия"},
                    {"command": "control", "description": "Пауза и запуск стратегий"},
                    {"command": "notifications", "description": "Настройки уведомлений"},
                    {"command": "ai", "description": "Открыть AI-Ассистента PolyHub"},
                    {"command": "ask", "description": "Задать вопрос AI-Ассистенту"},
                ]
            },
        )

        # Send a single neat welcome message with the 2-column persistent keyboard on first launch
        if not self.state_db.get_meta("welcome_sent_v1"):
            portfolio = await self.reader.collect_portfolio()
            welcome_txt = format_welcome_message(
                portfolio,
                hub_title=self.cfg.hub_title,
                env_badge=self.cfg.env_badge,
            )
            for cid in sorted(self.cfg.allowed_chat_ids):
                await self.send_message(cid, welcome_txt, reply_markup=build_main_reply_keyboard())
            self.state_db.set_meta("welcome_sent_v1", "1")
            logger.info("Sent initial welcome message with 2-column menu to allowed chat(s).")

        tasks = [
            asyncio.create_task(self._watcher_loop(), name="watcher_loop"),
            asyncio.create_task(self._polling_loop(), name="polling_loop"),
        ]
        try:
            await self._stop_event.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.close()


async def _amain() -> None:
    cfg = load_config("config.json")
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # Prevent httpx from logging Telegram Bot API URLs containing bot_token
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    hub = PolyTgHub(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, hub.request_stop)
        except NotImplementedError:
            pass
    await hub.run()


if __name__ == "__main__":
    asyncio.run(_amain())
