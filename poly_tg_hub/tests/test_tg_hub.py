from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from bot_poly_tg_hub import PolyTgHub
from src.config import BotTarget, HubConfig, parse_allowed_chat_ids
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
    format_closed_positions_page,
    format_overview,
    format_strategy_card,
)
from src.reader import TelemetryReader
from src.state_db import HubStateDB
from src.watcher import EventWatcher


def _make_copy_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY, initial_balance_usd REAL, cash_usd REAL,
            peak_equity_usd REAL, daily_start_equity_usd REAL, is_active INTEGER,
            pause_reason TEXT, updated_at TEXT, daily_reset_date TEXT
        );
        CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, condition_id TEXT,
            market_question TEXT, token_id TEXT, outcome TEXT, shares REAL,
            avg_entry_price REAL, cost_usd REAL, source_wallet TEXT, status TEXT,
            opened_at TEXT, closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT,
            action TEXT, source_wallet TEXT, tx_hash TEXT, market_question TEXT,
            token_id TEXT, outcome TEXT, wallet_price REAL, sim_price REAL,
            slippage_pct REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_copy', 2000.0, 2115.79, 2200.0, 2000.0, 1, NULL, '2026-12-13T10:00:00Z', '2026-12-13');
        INSERT INTO tracked_wallets VALUES ('0xw1', 'COMEONDUDE · Спорт', 1, 1797057238);
        INSERT INTO positions (id, bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at, closed_at)
        VALUES
        (1, 'poly_copy', '0xc1', 'Spurs vs. Celtics', 'tok1', 'Celtics', 263.3333, 0.45, 120.0, '0xw1', 'CLOSED', '2026-12-11T22:26:51Z', '2026-12-13T04:57:43Z'),
        (8, 'poly_copy', '0xc2', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.0, 0.42, 0.0, '0xw1', 'CLOSED', '2026-12-13T07:37:54Z', '2026-12-13T08:28:56Z'),
        (10, 'poly_copy', '0xc3', 'Raptors vs. Thunder', 'tok_okc', 'Thunder', 100.0, 0.60, 60.0, '0xw1', 'OPEN', '2026-12-13T09:00:00Z', NULL);

        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note) VALUES
        ('poly_copy', '2026-12-11T22:26:51Z', 'BUY', '0xw1', 'tx1', 'Spurs vs. Celtics', 'tok1', 'Celtics', 0.45, 0.45, 0.0, 120.0, 263.3333, 1.5, 0.0, 'levels=1'),
        ('poly_copy', '2026-12-13T04:57:43Z', 'RESOLVE', '0xw1', 'tx2', 'Spurs vs. Celtics', 'tok1', 'Celtics', 1.0, 1.0, 0.0, 263.3333, 263.3333, 0.0, 143.3333, 'WIN'),
        ('poly_copy', '2026-12-13T07:37:54Z', 'BUY', '0xw1', 'tx3', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.42, 0.42, 0.0, 60.0, 140.0, 0.75, 0.0, 'levels=1'),
        ('poly_copy', '2026-12-13T08:28:56Z', 'SELL', '0xw1', 'tx4', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.66, 0.66, 0.0, 93.5526, 140.0, 1.1694, 32.3832, 'ratio=100%');
        """
    )
    conn.commit()
    conn.close()


def _make_simple_bot_db(path: Path, bot_id: str, cash: float = 2000.0, scan_meta: dict[str, Any] | None = None) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY, initial_balance_usd REAL, cash_usd REAL,
            peak_equity_usd REAL, daily_start_equity_usd REAL, is_active INTEGER,
            pause_reason TEXT, updated_at TEXT
        );
        CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT, PRIMARY KEY (bot_id, meta_key));
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, condition_id TEXT,
            question TEXT, city TEXT, station_icao TEXT, target_date TEXT, horizon_days INTEGER,
            bucket_label TEXT, side TEXT, outcome TEXT, token_id TEXT, shares REAL,
            entry_vwap REAL, cost_usd REAL, status TEXT, opened_at TEXT, closed_at TEXT,
            asset TEXT, strike_label TEXT, end_date TEXT, sport TEXT, match_title TEXT, start_time_utc TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT, action TEXT,
            question TEXT, city TEXT, target_date TEXT, horizon_days INTEGER, bucket_label TEXT,
            side TEXT, outcome TEXT, token_id TEXT, market_vwap REAL, net_edge REAL,
            size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT,
            asset TEXT, strike_label TEXT, sport TEXT, match_title TEXT
        );
        INSERT INTO bots_state VALUES ('{bot_id}', 2000.0, {cash}, 2000.0, 2000.0, 1, NULL, '2026-12-13T10:00:00Z');
        INSERT INTO bot_meta VALUES ('{bot_id}', 'accounting_ok', '1');
        """
    )
    if scan_meta is not None:
        conn.execute(
            "INSERT INTO bot_meta VALUES (?, 'last_scan_summary_json', ?)",
            (bot_id, json.dumps(scan_meta)),
        )
    conn.commit()
    conn.close()


def _make_four_bots(tmp_path: Path) -> tuple[BotTarget, ...]:
    copy_db = tmp_path / "copy.db"
    weather_db = tmp_path / "weather.db"
    crypto_db = tmp_path / "crypto.db"
    sport_db = tmp_path / "sport.db"

    _make_copy_db(copy_db)
    _make_simple_bot_db(weather_db, "poly_weather", cash=2000.0)
    _make_simple_bot_db(crypto_db, "poly_crypto", cash=2000.0)
    _make_simple_bot_db(
        sport_db,
        "poly_sport",
        cash=2000.0,
        scan_meta={"mode": "standby_awaiting_sharp_odds", "provider_status": "pinnacle_blocked_403_awaiting_key", "poly_matches_parsed": 70},
    )
    return (
        BotTarget("poly_copy", "Копитрейдер", "Копи", "🔵", "poly_copy", str(copy_db)),
        BotTarget("poly_weather", "Погода v2", "Погода", "🟢", "poly_weather", str(weather_db)),
        BotTarget("poly_crypto", "Крипто-опционы", "Крипто", "🟣", "poly_crypto", str(crypto_db)),
        BotTarget("poly_sport", "Спорт-Value", "Спорт", "🟠", "poly_sport", str(sport_db)),
    )


def test_allowed_chat_ids_strict_access_control() -> None:
    cfg = HubConfig(bot_token="tok", allowed_chat_ids=parse_allowed_chat_ids("735744300, 999001"))
    assert cfg.is_chat_allowed(735744300) is True
    assert cfg.is_chat_allowed("735744300") is True
    assert cfg.is_chat_allowed(999001) is True
    assert cfg.is_chat_allowed(123456789) is False
    assert cfg.is_chat_allowed(None) is False
    assert cfg.is_chat_allowed("invalid") is False

    # Empty allowlist must deny ALL chats
    empty_cfg = HubConfig(bot_token="tok", allowed_chat_ids=frozenset())
    assert empty_cfg.is_chat_allowed(735744300) is False


def test_reply_keyboard_layout_with_ai_assistant_row() -> None:
    kb = build_main_reply_keyboard()
    assert kb["resize_keyboard"] is True
    assert kb["is_persistent"] is True
    rows = kb["keyboard"]
    assert len(rows) == 4
    assert all(len(row) == 2 for row in rows[:3])
    assert rows[3] == [{"text": BTN_AI}]
    assert [btn["text"] for row in rows[:3] for btn in row] == [
        BTN_OVERVIEW,
        BTN_STRATEGIES,
        BTN_OPEN,
        BTN_CLOSED,
        BTN_CONTROL,
        BTN_NOTIFS,
    ]


@pytest.mark.asyncio
async def test_overview_strategy_card_and_closed_sell_recovery(tmp_path: Path) -> None:
    bots = _make_four_bots(tmp_path)
    reader = TelemetryReader(bots, enable_network=False)
    try:
        portfolio = await reader.collect_portfolio(now_utc=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc))
        assert portfolio.initial_deposit_usd == 8000.0
        assert len(portfolio.bots) == 4

        # Overview formatting
        ov_text, ov_kb = format_overview(portfolio)
        assert "$8,000" in ov_text
        assert "Копитрейдер" in ov_text
        assert "Спорт-Value" in ov_text
        assert "🟡 Ожидание" in ov_text  # poly_sport standby badge
        assert ov_kb["inline_keyboard"][0][0]["callback_data"] == "ov:refresh"
        assert "bias=" not in ov_text and "sig_eff=" not in ov_text

        # Strategy card for poly_copy recovers $60 SELL cost + shows top whale + Win Rate
        copy_snap = next(b for b in portfolio.bots if b.target.id == "poly_copy")
        card_text, _ = format_strategy_card(copy_snap)
        assert "100% (2W / 0L)" in card_text
        assert "COMEONDUDE" in card_text

        # Closed positions page recovers $60.00 -> $92.38 (+$32.38) for G2 SELL (positions.cost_usd was 0.0!)
        cl_text, _ = format_closed_positions_page(portfolio, bots, bot_filter="poly_copy", page=1)
        assert "$60.00 → $92.38" in cl_text
        assert "+$32.38" in cl_text
        assert "🟡 Продажа (+)" in cl_text
        assert "$0.00 →" not in cl_text
    finally:
        await reader.aclose()


@pytest.mark.asyncio
async def test_watcher_seeds_cursors_without_spam_and_emits_only_new_events_and_kill_switch(tmp_path: Path) -> None:
    bots = _make_four_bots(tmp_path)
    state_db = HubStateDB(tmp_path / "state.db")
    reader = TelemetryReader(bots, enable_network=False)
    sent: list[tuple[str, dict[str, Any] | None]] = []

    async def _capture(text: str, kb: dict[str, Any] | None) -> None:
        sent.append((text, kb))

    cfg = HubConfig(bot_token="tok", allowed_chat_ids=frozenset({735744300}), bots=bots)
    watcher = EventWatcher(cfg, state_db, reader, _capture)
    try:
        # 1. First poll seeds cursors at MAX(id) -> ZERO spam for the 4 historical rows in copy.db!
        ev0 = await watcher.poll_once()
        assert ev0 == []
        assert sent == []
        assert state_db.get_cursor("poly_copy").last_trade_id == 4

        # 2. Insert a brand-new BUY and RESOLVE into poly_copy -> watcher emits both
        c = sqlite3.connect(bots[0].db_path)
        c.execute(
            """
            INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
            VALUES ('poly_copy', '2026-12-13T12:05:00Z', 'BUY', '0xw1', 'tx_new_1', 'Lakers vs. Heat', 'tok_lal', 'Lakers', 0.50, 0.50, 0.0, 40.0, 79.0, 0.50, 0.0, 'levels=1')
            """
        )
        c.execute(
            """
            INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
            VALUES ('poly_copy', '2026-12-13T12:06:00Z', 'RESOLVE', '0xw1', 'tx_new_2', 'Lakers vs. Heat', 'tok_lal', 'Lakers', 1.0, 1.0, 0.0, 79.0, 79.0, 0.0, 39.0, 'WIN')
            """
        )
        c.commit()
        c.close()

        ev1 = await watcher.poll_once()
        assert [e.kind for e in ev1] == ["buy", "close"]
        assert "🟢 <b>Покупка" in sent[0][0]
        assert "✅ <b>Победа" in sent[1][0]
        assert "$40.00</b> → <b>$79.00" in sent[1][0]

        # 3. Disable BUY alerts in notification prefs -> new BUY is suppressed
        state_db.toggle_pref("event_buy")
        assert state_db.should_notify_trade("poly_copy", "BUY") is False
        assert state_db.should_notify_trade("poly_copy", "RESOLVE") is True
        # Kill-switch cannot be turned off
        state_db.toggle_pref("event_kill_switch")
        assert state_db.get_prefs()["event_kill_switch"] is True

        c = sqlite3.connect(bots[0].db_path)
        c.execute(
            """
            INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
            VALUES ('poly_copy', '2026-12-13T12:07:00Z', 'BUY', '0xw1', 'tx_new_3', 'Silent Buy', 'tok_s', 'Yes', 0.50, 0.50, 0.0, 40.0, 79.0, 0.50, 0.0, '')
            """
        )
        # Trigger Kill-Switch in bots_state -> MUST ALWAYS emit alert with inline Resume button!
        c.execute("UPDATE bots_state SET is_active = 0, pause_reason = 'kill_switch_daily_loss (-20.5%)' WHERE bot_id = 'poly_copy'")
        c.commit()
        c.close()

        ev2 = await watcher.poll_once()
        assert [e.kind for e in ev2] == ["kill_switch"]
        assert "🚨 <b>KILL-SWITCH" in ev2[0].text
        assert ev2[0].reply_markup["inline_keyboard"][0][0]["callback_data"] == "ks:resume:poly_copy"
    finally:
        await reader.aclose()
        state_db.close()


@pytest.mark.asyncio
async def test_hub_ignores_unauthorized_chat_and_routes_control_toggle(tmp_path: Path) -> None:
    bots = _make_four_bots(tmp_path)
    toggled: list[tuple[str, str]] = []

    def _fake_toggle(bot_id: str, action: str) -> dict[str, Any]:
        toggled.append((bot_id, action))
        return {"ok": True, "bot_id": bot_id, "action": action}

    cfg = HubConfig(
        bot_token="dummy",
        allowed_chat_ids=frozenset({735744300}),
        state_db_path=str(tmp_path / "hub_state.db"),
        bots=bots,
    )
    hub = PolyTgHub(
        cfg,
        control_client=ControlBridgeClient("", "", executor_override=_fake_toggle),
        enable_network=False,
    )
    sent_calls: list[tuple[str, dict[str, Any]]] = []

    async def _fake_api(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent_calls.append((method, payload))
        return {"ok": True, "result": {}}

    hub.api_call = _fake_api  # type: ignore[method-assign]
    try:
        # Unauthorized user -> completely ignored, zero Telegram API calls
        handled_unauth = await hub.handle_update(
            {"message": {"chat": {"id": 666666}, "text": "/start"}}
        )
        assert handled_unauth is False
        assert sent_calls == []

        # Authorized user -> /start sends welcome + 2-column persistent keyboard
        handled_auth = await hub.handle_update(
            {"message": {"chat": {"id": 735744300}, "text": "/start"}}
        )
        assert handled_auth is True
        assert len(sent_calls) == 1
        assert sent_calls[0][0] == "sendMessage"
        assert sent_calls[0][1]["reply_markup"]["is_persistent"] is True

        # Authorized Kill-Switch resume callback -> triggers control bridge!
        handled_cb = await hub.handle_update(
            {
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": 735744300},
                    "message": {"chat": {"id": 735744300}, "message_id": 10},
                    "data": "ks:resume:poly_weather",
                }
            }
        )
        assert handled_cb is True
        assert toggled == [("poly_weather", "resume")]
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_tg_hub_ai_assistant_menu_ask_and_daily_2200_brief(tmp_path: Path) -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parent.parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from ai_analyst import PortfolioAnalyst
    from ai_analyst.vertex_client import VertexReply
    from src.formatter import BTN_AI, format_notifications_panel

    bots = _make_four_bots(tmp_path)
    calls_llm: list[str] = []

    async def fake_llm(system_instruction: str, messages: list[dict[str, str]]) -> VertexReply:
        calls_llm.append(messages[-1]["content"])
        return VertexReply(
            text="1) **Главное за день**: депозит `$8,000`. Выборка мала (<15 сделок), только наблюдать.",
            model="gemini-3-flash-preview",
        )

    cfg = HubConfig(
        bot_token="dummy",
        allowed_chat_ids=frozenset({735744300}),
        state_db_path=str(tmp_path / "hub_state_ai.db"),
        bots=bots,
    )
    hub = PolyTgHub(
        cfg,
        control_client=ControlBridgeClient("", "", executor_override=lambda b, a: {"ok": True}),
        analyst=PortfolioAnalyst(llm_transport=fake_llm),
        enable_network=False,
    )
    sent: list[tuple[str, dict[str, Any]]] = []

    async def _fake_api(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent.append((method, payload))
        return {"ok": True, "result": {}}

    hub.api_call = _fake_api  # type: ignore[method-assign]
    try:
        # 1. Notifications panel includes 🧠 AI-сводка 22:00 toggle
        prefs = hub.state_db.get_prefs()
        assert prefs["ai_daily_brief"] is True
        _ntxt, nkb = format_notifications_panel(prefs, bots)
        cb_keys = [btn["callback_data"] for row in nkb["inline_keyboard"] for btn in row]
        assert "nf:tog:ai_daily_brief" in cb_keys

        # 2. Tap BTN_AI -> activates dialog mode & sends AI menu with quick buttons
        await hub.handle_update({"message": {"chat": {"id": 735744300}, "text": BTN_AI}})
        assert any("AI-Ассистент PolyHub" in p.get("text", "") for m, p in sent if m == "sendMessage")

        # 3. Free-form text while in AI mode -> calls Vertex AI analyst
        sent.clear()
        await hub.handle_update({"message": {"chat": {"id": 735744300}, "text": "Где сейчас убытки?"}})
        assert len(calls_llm) == 1
        assert any("<b>Главное за день</b>" in p.get("text", "") for m, p in sent if m == "sendMessage")

        # 4. /ask direct question works even after exiting AI mode
        await hub.handle_update(
            {
                "callback_query": {
                    "id": "cb_exit",
                    "from": {"id": 735744300},
                    "message": {"chat": {"id": 735744300}, "message_id": 22},
                    "data": "ai:exit",
                }
            }
        )
        sent.clear()
        await hub.handle_update({"message": {"chat": {"id": 735744300}, "text": "/ask Итоги за 24ч"}})
        assert len(calls_llm) == 2
        assert any("AI-Ассистент PolyHub" in p.get("text", "") for m, p in sent if m == "sendMessage")

        # 5. Daily 22:00 Tomsk summary sends BOTH numeric summary AND AI brief
        sent.clear()
        # 22:05 Asia/Tomsk (UTC+7) = 15:05 UTC
        ran = await hub.watcher.check_daily_summary(now_utc=datetime(2026, 12, 13, 15, 5, tzinfo=timezone.utc))
        assert ran is True
        msg_texts = [p.get("text", "") for m, p in sent if m == "sendMessage"]
        assert len(msg_texts) == 2
        assert any("Ежедневный AI-разбор" in t for t in msg_texts)
    finally:
        await hub.close()


def test_kill_switch_alert_includes_peak_to_current_drawdown_and_mtm_vs_fact() -> None:
    from src.formatter import format_kill_switch_alert
    from src.reader import BotSnapshot

    target = BotTarget(
        id="poly_copy",
        name="Копитрейдер",
        short_name="Копи",
        emoji="🔵",
        module_type="poly_copy",
        db_path="/ro_dbs/poly_copy/sim_bots.db",
    )
    bsnap = BotSnapshot(
        target=target,
        is_active=False,
        pause_reason="Max drawdown breached (MTM / плавающий): peak $2,491.73 -> $1,848.93 (-25.8% >= -25.0%, dd=-642.80$, realized=+75.05$, mtm=-226.12$)",
        initial_balance_usd=2000.0,
        cash_usd=715.05,
        peak_equity_usd=2491.73,
        daily_start_equity_usd=2212.16,
        open_cost_usd=1360.0,
        open_mtm_value_usd=1133.88,
        realized_equity_usd=2075.05,
        mtm_equity_usd=1848.93,
        realized_pnl_usd=75.05,
        unrealized_pnl_usd=-226.12,
        realized_pnl_24h=75.05,
    )

    text, _kb = format_kill_switch_alert(bsnap, str(bsnap.pause_reason))
    assert "$2,491.73 → $1,848.93" in text
    assert "-25.8%" in text
    assert "-25.0%" in text
    assert "плавающий MTM-минус" in text
    assert "Баланс MTM" in text
    assert "Баланс (Факт)" in text
    assert "+$75.05" in text

    # Legacy reason string from Dec 14 01:51 is ALSO parsed cleanly!
    legacy_reason = "Max drawdown breached: -642.80$ (-25.80% >= 25.0% from peak $2,491.73)"
    legacy_text, _ = format_kill_switch_alert(bsnap, legacy_reason)
    assert "$2,491.73 → $1,848.93" in legacy_text
    assert "-25.8%" in legacy_text
    assert "-25.0%" in legacy_text


def _make_live_copy_db(path: Path, *, exec_label: str = "live", initial_bal: float = 396.06) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY, initial_balance_usd REAL, cash_usd REAL,
            peak_equity_usd REAL, daily_start_equity_usd REAL, is_active INTEGER,
            pause_reason TEXT, updated_at TEXT, daily_reset_date TEXT
        );
        CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, condition_id TEXT,
            market_question TEXT, token_id TEXT, outcome TEXT, shares REAL,
            avg_entry_price REAL, cost_usd REAL, source_wallet TEXT, status TEXT,
            opened_at TEXT, closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT,
            action TEXT, source_wallet TEXT, tx_hash TEXT, market_question TEXT,
            token_id TEXT, outcome TEXT, wallet_price REAL, sim_price REAL,
            slippage_pct REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL,
            note TEXT, execution_status TEXT
        );
        CREATE TABLE pending_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, tx_hash TEXT, source_wallet TEXT,
            condition_id TEXT, token_id TEXT, outcome TEXT, market_question TEXT, side TEXT,
            requested_usd REAL, requested_shares REAL, limit_price REAL, order_type TEXT,
            order_id TEXT, status TEXT, filled_shares REAL, filled_usd REAL, fee_usd REAL,
            note TEXT, created_at TEXT, updated_at TEXT
        );
        INSERT INTO bots_state VALUES ('live_poly_copy', {initial_bal}, 350.0, {initial_bal}, {initial_bal}, 1, NULL, '2026-12-16T10:00:00Z', '2026-12-16');
        INSERT INTO tracked_wallets VALUES ('0xw1', 'Limousin · Спорт', 1, 1797057238);
        INSERT INTO positions (id, bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at, closed_at)
        VALUES (1, 'live_poly_copy', '0xc1', 'Suns vs. Pistons', 'tok1', 'Over', 20.0, 0.50, 10.0, '0xw1', 'OPEN', '2026-12-16T09:00:00Z', NULL);
        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note, execution_status)
        VALUES ('live_poly_copy', '2026-12-16T09:00:00Z', 'BUY', '0xw1', 'tx1', 'Suns vs. Pistons', 'tok1', 'Over', 0.50, 0.50, 0.0, 10.0, 20.0, 0.25, 0.0, 'exec={exec_label};oid=0xabc;signed=1', '{exec_label}');
        """
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_hub_enabled_bots_filters_weather_and_supports_future_crypto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parent.parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from ai_analyst import PortfolioAnalyst, build_facts_from_sqlite
    from ai_analyst.analyst import build_daily_brief_prompt, build_system_prompt
    from ai_analyst.vertex_client import VertexReply
    from bot_poly_tg_hub import build_ai_quick_prompt
    from src.config import load_config
    from src.formatter import (
        format_ai_menu,
        format_control_panel,
        format_daily_summary,
        format_notifications_panel,
        format_strategies_menu,
    )

    live_copy_db = tmp_path / "live_copy.db"
    live_weather_db = tmp_path / "live_weather.db"
    live_crypto_db = tmp_path / "live_crypto.db"
    _make_live_copy_db(live_copy_db, exec_label="live", initial_bal=396.06)
    _make_simple_bot_db(live_weather_db, "live_poly_weather", cash=200.0)
    _make_simple_bot_db(live_crypto_db, "live_poly_crypto", cash=300.0)

    cfg_file = tmp_path / "live_hub_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "hub_title": "PolyHub Control [Live]",
                "env_badge": "AUTO",
                "state_db_path": str(tmp_path / "live_state.db"),
                "bots": [
                    {
                        "id": "live_poly_copy",
                        "name": "Копитрейдер [Live]",
                        "short_name": "Копи Live",
                        "emoji": "⚡",
                        "module_type": "poly_copy",
                        "db_path": str(live_copy_db),
                    },
                    {
                        "id": "live_poly_weather",
                        "name": "Погода v2 [Live]",
                        "short_name": "Погода Live",
                        "emoji": "🌦️",
                        "module_type": "poly_weather",
                        "db_path": str(live_weather_db),
                    },
                    {
                        "id": "live_poly_crypto",
                        "name": "Крипто-опционы [Live]",
                        "short_name": "Крипто Live",
                        "emoji": "🟣",
                        "module_type": "poly_crypto",
                        "db_path": str(live_crypto_db),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("POLY_TG_HUB_TOKEN", "dummy-tok")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "735744300")
    monkeypatch.setenv("HUB_ENABLED_BOTS", "poly_copy")
    monkeypatch.delenv("COPY_EXECUTION_MODE", raising=False)
    monkeypatch.delenv("COPY_LIVE_DRY_RUN", raising=False)

    cfg = load_config(cfg_file)
    assert [b.id for b in cfg.bots] == ["live_poly_copy"]

    # Adding poly_crypto to HUB_ENABLED_BOTS enables it with zero code edits!
    monkeypatch.setenv("HUB_ENABLED_BOTS", "poly_copy,poly_crypto")
    cfg_two = load_config(cfg_file)
    assert [b.id for b in cfg_two.bots] == ["live_poly_copy", "live_poly_crypto"]

    # Paper config without HUB_ENABLED_BOTS stays 100% compatible with all 4 bots
    monkeypatch.delenv("HUB_ENABLED_BOTS", raising=False)
    monkeypatch.delenv("HUB_ENV_BADGE", raising=False)
    paper_cfg_file = tmp_path / "paper_hub_config.json"
    paper_cfg_file.write_text(
        json.dumps(
            {
                "bots": [
                    {"id": "poly_copy", "name": "Копитрейдер", "short_name": "Копи", "emoji": "🔵", "module_type": "poly_copy", "db_path": str(tmp_path / "c.db")},
                    {"id": "poly_weather", "name": "Погода v2", "short_name": "Погода", "emoji": "🟢", "module_type": "poly_weather", "db_path": str(tmp_path / "w.db")},
                    {"id": "poly_crypto", "name": "Крипто-опционы", "short_name": "Крипто", "emoji": "🟣", "module_type": "poly_crypto", "db_path": str(tmp_path / "cr.db")},
                    {"id": "poly_sport", "name": "Спорт-Value", "short_name": "Спорт", "emoji": "🟠", "module_type": "poly_sport", "db_path": str(tmp_path / "sp.db")},
                ]
            }
        ),
        encoding="utf-8",
    )
    paper_cfg = load_config(paper_cfg_file)
    assert [b.id for b in paper_cfg.bots] == ["poly_copy", "poly_weather", "poly_crypto", "poly_sport"]
    assert paper_cfg.is_live_hub is False

    # Now inspect live hub (poly_copy only): ZERO mentions of poly_weather / Погода anywhere!
    toggled_calls: list[tuple[str, str]] = []
    hub = PolyTgHub(
        cfg,
        control_client=ControlBridgeClient("", "", executor_override=lambda b, a: (toggled_calls.append((b, a)) or {"ok": True})),
        analyst=PortfolioAnalyst(
            llm_transport=lambda _sys, _msgs: _async_val(VertexReply(text="Разбор **Копитрейдер [Live]**.", model="gemini-test"))
        ),
        enable_network=False,
    )
    try:
        portfolio = await hub._collect_portfolio()
        assert len(portfolio.bots) == 1
        # Capital MUST strictly be $396.06 (NOT $596.06 with frozen Weather's $200!)
        assert portfolio.initial_deposit_usd == pytest.approx(396.06)

        ov_txt, _ = format_overview(portfolio)
        st_txt, st_kb = format_strategies_menu(portfolio)
        ctl_txt, ctl_kb = format_control_panel(portfolio)
        nf_txt, nf_kb = format_notifications_panel(hub.state_db.get_prefs(), cfg.bots)
        daily_txt = format_daily_summary(portfolio)
        ai_txt, _ = format_ai_menu(hub.analyst.status_info, active_mode=True, bots=cfg.bots)
        q7d = build_ai_quick_prompt("7d", cfg.bots) or ""

        # Verify toggling bot_live_poly_copy pref works cleanly
        prefs_after = hub.state_db.toggle_pref("bot_live_poly_copy")
        assert prefs_after["bot_live_poly_copy"] is False
        prefs_restored = hub.state_db.toggle_pref("bot_live_poly_copy")
        assert prefs_restored["bot_live_poly_copy"] is True

        facts = build_facts_from_sqlite(portfolio, hub._bot_db_map())
        facts_json = json.dumps(facts, ensure_ascii=False)
        sys_prompt = build_system_prompt(facts)
        brief_prompt = build_daily_brief_prompt(facts)

        assert facts["portfolio"]["initial_deposit_usd"] == pytest.approx(396.06)
        assert facts["portfolio"]["mode"] == "MICRO_LIVE"
        assert "weather_analytics" not in facts
        assert [s["id"] for s in facts["strategies"]] == ["live_poly_copy"]

        combined_ui = "\n".join(
            [
                ov_txt,
                st_txt,
                json.dumps(st_kb, ensure_ascii=False),
                ctl_txt,
                json.dumps(ctl_kb, ensure_ascii=False),
                nf_txt,
                json.dumps(nf_kb, ensure_ascii=False),
                daily_txt,
                ai_txt,
                q7d,
                facts_json,
                sys_prompt,
                brief_prompt,
            ]
        ).lower()
        assert "poly_weather" not in combined_ui
        assert "погода" not in combined_ui
        assert "weather_analytics" not in combined_ui

        # Old inline callback for live_poly_weather MUST be ignored safely
        sent_cb: list[tuple[str, dict[str, Any]]] = []

        async def _fake_api(method: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            sent_cb.append((method, payload))
            return {"ok": True, "result": {}}

        hub.api_call = _fake_api  # type: ignore[method-assign]
        await hub.handle_update(
            {
                "callback_query": {
                    "id": "cb_old_weather",
                    "from": {"id": 735744300},
                    "message": {"chat": {"id": 735744300}, "message_id": 99},
                    "data": "ctl:one:live_poly_weather:resume",
                }
            }
        )
        assert toggled_calls == []
    finally:
        await hub.close()


async def _async_val(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_dynamic_env_badge_micro_live_vs_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parent.parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from ai_analyst import PortfolioAnalyst
    from ai_analyst.vertex_client import VertexReply
    from src.reader import resolve_dynamic_env_badge

    monkeypatch.delenv("COPY_EXECUTION_MODE", raising=False)
    monkeypatch.delenv("COPY_LIVE_DRY_RUN", raising=False)

    # 1) MICRO_LIVE active bot -> [LIVE · MICRO-LIVE] in pushes, notifications, daily summary, AI brief
    live_db = tmp_path / "copy_micro.db"
    _make_live_copy_db(live_db, exec_label="live")
    cfg_micro = HubConfig(
        bot_token="dummy",
        allowed_chat_ids=frozenset({735744300}),
        hub_title="PolyHub Control [Live]",
        env_badge="AUTO",
        state_db_path=str(tmp_path / "st_micro.db"),
        bots=(
            BotTarget("live_poly_copy", "Копитрейдер [Live]", "Копи Live", "⚡", "poly_copy", str(live_db)),
        ),
    )
    assert resolve_dynamic_env_badge(cfg_micro) == "[LIVE · MICRO-LIVE]"

    hub = PolyTgHub(
        cfg_micro,
        analyst=PortfolioAnalyst(
            llm_transport=lambda _s, _m: _async_val(VertexReply(text="Итоги MICRO_LIVE.", model="gemini-test"))
        ),
        enable_network=False,
    )
    sent_msgs: list[str] = []

    async def _cap_api(method: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if method == "sendMessage":
            sent_msgs.append(str(payload.get("text") or ""))
        return {"ok": True, "result": {}}

    hub.api_call = _cap_api  # type: ignore[method-assign]
    try:
        # Notifications panel -> prefixed with [LIVE · MICRO-LIVE]
        await hub.handle_update({"message": {"chat": {"id": 735744300}, "text": BTN_NOTIFS}})
        assert "[LIVE · MICRO-LIVE]" in sent_msgs[-1]
        assert "[LIVE · DRY-RUN]" not in sent_msgs[-1]

        # Daily summary + AI brief -> BOTH carry [LIVE · MICRO-LIVE]
        sent_msgs.clear()
        ran = await hub.watcher.check_daily_summary(now_utc=datetime(2026, 12, 16, 15, 5, tzinfo=timezone.utc))
        assert ran is True
        assert len(sent_msgs) == 2
        assert all("[LIVE · MICRO-LIVE]" in m for m in sent_msgs)
        assert all("[LIVE · DRY-RUN]" not in m for m in sent_msgs)
    finally:
        await hub.close()

    # 2) All bots in DRY-RUN -> [LIVE · DRY-RUN]
    dry_db = tmp_path / "copy_dry.db"
    _make_live_copy_db(dry_db, exec_label="dry_run")
    cfg_dry = HubConfig(
        bot_token="dummy",
        allowed_chat_ids=frozenset({735744300}),
        hub_title="PolyHub Control [Live]",
        env_badge="AUTO",
        state_db_path=str(tmp_path / "st_dry.db"),
        bots=(
            BotTarget("live_poly_copy", "Копитрейдер [Live]", "Копи Live", "⚡", "poly_copy", str(dry_db)),
        ),
    )
    assert resolve_dynamic_env_badge(cfg_dry) == "[LIVE · DRY-RUN]"


@pytest.mark.asyncio
async def test_critical_alert_retry_backoff_and_permanent_failure_logging(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import httpx

    live_db = tmp_path / "copy_crit.db"
    _make_live_copy_db(live_db, exec_label="live")

    cfg = HubConfig(
        bot_token="SECRET_TG_TOKEN_123456",
        allowed_chat_ids=frozenset({735744300}),
        hub_title="PolyHub Control [Live]",
        env_badge="AUTO",
        state_db_path=str(tmp_path / "st_crit.db"),
        critical_alert_max_retries=4,
        critical_alert_base_delay_seconds=0.001,
        bots=(
            BotTarget("live_poly_copy", "Копитрейдер [Live]", "Копи Live", "⚡", "poly_copy", str(live_db)),
        ),
    )
    hub = PolyTgHub(cfg, enable_network=False)

    # Seed watcher first (0 spam)
    assert await hub.watcher.poll_once() == []

    # 1) Simulate transient failures (Timeout -> HTTP 503 -> HTTP 429 Retry-After -> 200 OK)
    attempts: list[int] = []
    delivered_texts: list[str] = []

    def handler_eventual_ok(request: httpx.Request) -> httpx.Response:
        attempts.append(len(attempts) + 1)
        n = len(attempts)
        if n == 1:
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if n == 2:
            return httpx.Response(503, text="Bad Gateway")
        if n == 3:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 0.001}})
        body = json.loads(request.content.decode("utf-8"))
        delivered_texts.append(body.get("text", ""))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    await hub._tg.aclose()
    hub._tg = httpx.AsyncClient(transport=httpx.MockTransport(handler_eventual_ok))
    try:
        # Trigger Kill-Switch (reconcile_drift), CLOB_INSUFFICIENT_BALANCE, and COMMIT_FAILED
        conn = sqlite3.connect(live_db)
        conn.execute(
            "UPDATE bots_state SET is_active = 0, pause_reason = 'kill_switch: reconcile_drift (diff=+5.00$)' WHERE bot_id = 'live_poly_copy'"
        )
        conn.execute(
            """
            INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note, execution_status)
            VALUES ('live_poly_copy', '2026-12-16T10:05:00Z', 'CLOB_INSUFFICIENT_BALANCE', '0xw1', 'tx_bal', 'Lakers vs. Heat', 'tok_x', 'Lakers', 0.50, 0.50, 0.0, 12.0, 0.0, 0.0, 0.0, 'clob_CLOB_INSUFFICIENT_BALANCE: not enough balance', 'live')
            """
        )
        conn.execute(
            """
            INSERT INTO pending_orders (bot_id, tx_hash, source_wallet, condition_id, token_id, outcome, market_question, side, requested_usd, requested_shares, limit_price, order_type, order_id, status, filled_shares, filled_usd, fee_usd, note, created_at, updated_at)
            VALUES ('live_poly_copy', 'tx_cf', '0xw1', '0xc_cf', 'tok_cf', 'Yes', 'Arsenal vs. Chelsea', 'BUY', 10.0, 20.0, 0.50, 'FOK', '0xoid_cf_123', 'COMMIT_FAILED', 20.0, 10.0, 0.25, 'sqlite_locked', '2026-12-16T10:06:00Z', '2026-12-16T10:06:01Z')
            """
        )
        conn.commit()
        conn.close()

        evs = await hub.watcher.poll_once()
        assert len(evs) == 3
        assert all(e.critical for e in evs)
        # First alert took 4 attempts (3 transient failures + 1 success), next two succeeded on attempt 1 -> 6 total HTTP tries
        assert len(attempts) == 6
        assert len(delivered_texts) == 3
        assert any("KILL-SWITCH" in t and "расхождение сверки" in t and "[LIVE · MICRO-LIVE]" in t for t in delivered_texts)
        assert any("COMMIT_FAILED" in t and "0xoid_cf_123" in t for t in delivered_texts)
        assert any("CLOB_INSUFFICIENT_BALANCE" in t for t in delivered_texts)

        # 2) Permanent failure across all retries MUST log ERROR and NEVER leak bot_token
        fail_attempts = 0

        def handler_always_fail(request: httpx.Request) -> httpx.Response:
            nonlocal fail_attempts
            fail_attempts += 1
            raise httpx.ConnectTimeout("network unreachable", request=request)

        await hub._tg.aclose()
        hub._tg = httpx.AsyncClient(transport=httpx.MockTransport(handler_always_fail))
        with caplog.at_level("ERROR", logger="poly_tg_hub"):
            ok = await hub.broadcast_alert("🚨 Critical test alert", critical=True)
        assert ok is False
        assert fail_attempts == 4
        err_logs = "\n".join(r.getMessage() for r in caplog.records if r.levelname == "ERROR")
        assert "CRITICAL ALERT DELIVERY FAILED" in err_logs
        assert "SECRET_TG_TOKEN_123456" not in err_logs
    finally:
        await hub.close()
