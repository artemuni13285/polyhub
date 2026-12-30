"""Unit tests for 2026-12-29 Whale Rotation (Paper) & Live Risk Armor.

Covers:
1. Per-whale price corridor `[0.35, 0.75]` for Group A non-sports whales vs global `[0.40, 0.65]` for sports.
2. 24-hour `whale_event_cap` (`SKIP_WHALE_EVENT_CAP` even after 1st position closes within 24h, while
   preserving cross-whale `event_cap` for distinct whales).
3. Per-whale daily stop (`whale_daily_stop`): triggers on `-4.5%` rolling 24h realized+floating loss OR
   `3` consecutive `LOSS` in 24h -> `SKIP_WHALE_DAILY_STOP` for `20h` + one-shot TG alert without
   blocking other whales, and does not falsely re-trigger on stale losses after cooldown expires.
4. Portfolio Kill-Switch `daily_loss_limit_pct = 7.0%` strictly evaluated against
   `max(daily_start_equity_usd, rolling_24h_peak_equity_usd)` (closing the `17:00 UTC` rollover gap).
5. `MANUAL_RESUME_REANCHOR_HWM`: manual `is_active: 0 -> 1` (both external DB flip and `/resume`)
   after `peak_drawdown` / `daily_loss` re-anchors `peak_equity_usd`, `daily_start_equity_usd`, and
   `rolling_24h_peak` to current honest equity so the bot never re-pauses on tick 1.
6. `max_order_pct = 2.5%` ceiling respected on `ClobExecutor` even when `users.db` guardrail is `4.0%`.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

from bot_poly_copy import PolyCopyBot
from shared.clob_executor import (
    ClobExecutor,
    ClobExecutorConfig,
    WalletSafetyGuardrails,
    resolve_effective_max_order_pct,
)
from src.config import BotConfig, WalletConfig, load_config
from src.db import TrackedWallet

W_WILLSOM = "0xaa99a6c279d34492683db6ff1818aa1f8485dbbf"
W_LIMOUSIN = "0x32bb3f0f842da76d3c3bba7d6d76376334733c1a"
W_OTHER = "0x54ce7dd357766fc3255645e55ef41edd51cc9f80"


async def _tx_actions(bot: PolyCopyBot) -> dict[str, str]:
    assert bot.db._conn is not None
    cur = await bot.db._conn.execute(
        "SELECT tx_hash, action FROM trades_log WHERE bot_id = ?",
        (bot.cfg.bot_id,),
    )
    return {str(r["tx_hash"]): str(r["action"]) for r in await cur.fetchall()}


class _FakeBookAPI:
    def __init__(self, books_by_tok: dict[str, dict], end_date_iso: str, event_slug: str = "") -> None:
        self.books_by_tok = books_by_tok
        self.end_date_iso = end_date_iso
        self.event_slug = event_slug

    async def get_orderbook(self, token_id: str):
        return self.books_by_tok.get(token_id)

    async def get_market_end_date(self, _condition_id: str):
        return self.end_date_iso

    async def get_market_event_meta(self, _condition_id: str):
        return self.event_slug, ""

    async def get_market_fee_schedule(self, _condition_id: str):
        return 0.0, 1.0

    async def get_clob_market(self, _condition_id: str):
        return {"closed": False, "tokens": []}

    async def get_market_by_condition(self, _condition_id: str, include_closed: bool = True):
        return {"closed": False}


class TestPerWhalePriceCorridor(unittest.IsolatedAsyncioTestCase):
    async def test_non_sport_corridor_035_075_vs_global_040_065(self) -> None:
        end_soon = (datetime.now(timezone.utc) + timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(td) / "sim.db"),
                sibling_sport_db_path="",
                initial_balance_usd=2000.0,
                sizing_mode="percent",
                trade_size_pct=0.035,
                max_usd_per_market_pct=0.035,
                max_total_open_pct=0.70,
                min_cash_reserve_pct=0.30,
                max_buys_per_market=1,
                max_open_positions_per_whale=5,
                min_whale_trade_usd=200.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                max_days_to_resolution=30.0,
                reaction_delay_sec=0.0,
                enable_whale_conviction_sizing=False,
                tracked_wallets=[
                    WalletConfig(
                        address=W_WILLSOM,
                        label="willsom · Политика/Макро",
                        is_active=True,
                        ignore_whale_sells=True,
                        min_whale_price=0.35,
                        max_whale_price=0.75,
                    ),
                    WalletConfig(
                        address=W_LIMOUSIN,
                        label="Limousin · Спорт",
                        is_active=True,
                        ignore_whale_sells=True,
                    ),
                ],
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-29")
                books = {
                    "tok_36": {"bids": [{"price": "0.35", "size": "500"}], "asks": [{"price": "0.36", "size": "500"}]},
                    "tok_72": {"bids": [{"price": "0.71", "size": "500"}], "asks": [{"price": "0.72", "size": "500"}]},
                    "tok_34": {"bids": [{"price": "0.33", "size": "500"}], "asks": [{"price": "0.34", "size": "500"}]},
                    "tok_76": {"bids": [{"price": "0.75", "size": "500"}], "asks": [{"price": "0.76", "size": "500"}]},
                    "tok_52": {"bids": [{"price": "0.51", "size": "500"}], "asks": [{"price": "0.52", "size": "500"}]},
                }
                bot.api = _FakeBookAPI(books, end_soon)  # type: ignore[assignment]
                tw_will = TrackedWallet(W_WILLSOM, "willsom · Политика/Макро", True, 0)
                tw_lim = TrackedWallet(W_LIMOUSIN, "Limousin · Спорт", True, 0)

                cases = [
                    # Non-sport whale [0.35, 0.75]: 0.36 & 0.72 PASS, 0.34 LOW, 0.76 HIGH
                    (tw_will, "0xtx_w_36", "0xc_w36", "tok_36", 0.36),
                    (tw_will, "0xtx_w_72", "0xc_w72", "tok_72", 0.72),
                    (tw_will, "0xtx_w_34", "0xc_w34", "tok_34", 0.34),
                    (tw_will, "0xtx_w_76", "0xc_w76", "tok_76", 0.76),
                    # Sports whale [0.40, 0.65]: 0.36 LOW, 0.72 HIGH, 0.52 PASS
                    (tw_lim, "0xtx_l_36", "0xc_l36", "tok_36", 0.36),
                    (tw_lim, "0xtx_l_72", "0xc_l72", "tok_72", 0.72),
                    (tw_lim, "0xtx_l_52", "0xc_l52", "tok_52", 0.52),
                ]
                for tw, txh, cid, tok, px in cases:
                    await bot._handle_whale_buy(
                        tw,
                        {
                            "transaction_hash": txh,
                            "condition_id": cid,
                            "token_id": tok,
                            "outcome": "Yes",
                            "title": f"Market {txh}",
                            "price": px,
                            "usdc_size": 500.0,
                        },
                    )
                    if bot._bg_tasks:
                        await asyncio.gather(*list(bot._bg_tasks))

                actions = await _tx_actions(bot)
                self.assertEqual(actions["0xtx_w_36"], "BUY")
                self.assertEqual(actions["0xtx_w_72"], "BUY")
                self.assertEqual(actions["0xtx_w_34"], "SKIP_PRICE_LOW")
                self.assertEqual(actions["0xtx_w_76"], "SKIP_PRICE_HIGH")
                self.assertEqual(actions["0xtx_l_36"], "SKIP_PRICE_LOW")
                self.assertEqual(actions["0xtx_l_72"], "SKIP_PRICE_HIGH")
                self.assertEqual(actions["0xtx_l_52"], "BUY")
            finally:
                await bot.db.close()


class TestWhaleEventCap24h(unittest.IsolatedAsyncioTestCase):
    async def test_whale_event_cap_24h_blocks_reentry_after_close_but_allows_other_whale(self) -> None:
        end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "live.db"),
                sibling_sport_db_path="",
                initial_balance_usd=500.0,
                sizing_mode="percent",
                trade_size_pct=0.02,
                max_usd_per_market_pct=0.02,
                max_total_open_pct=0.75,
                min_cash_reserve_pct=0.25,
                max_buys_per_market=1,
                max_open_positions_per_whale=3,
                max_event_exposure_pct=0.07,
                max_positions_per_whale_per_event=1,
                whale_event_cooldown_hours=24.0,
                min_whale_trade_usd=200.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                max_days_to_resolution=7.0,
                reaction_delay_sec=0.0,
                enable_whale_conviction_sizing=False,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 500.0, "2026-12-29")
                books = {
                    "tok_ml": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                    "tok_sp": {"bids": [{"price": "0.51", "size": "500"}], "asks": [{"price": "0.52", "size": "500"}]},
                    "tok_ou": {"bids": [{"price": "0.48", "size": "500"}], "asks": [{"price": "0.49", "size": "500"}]},
                }
                bot.api = _FakeBookAPI(books, end_soon, event_slug="nba-den-lal-2026-12-29")  # type: ignore[assignment]
                tw_lim = TrackedWallet(W_LIMOUSIN, "Limousin · Спорт", True, 0)
                tw_oth = TrackedWallet(W_OTHER, "mde4life1986 · Спорт", True, 0)

                # 1) Limousin enters ML -> BUY succeeds
                await bot._handle_whale_buy(
                    tw_lim,
                    {
                        "transaction_hash": "0xtx_lim_1",
                        "condition_id": "0xc_ml",
                        "token_id": "tok_ml",
                        "outcome": "Nuggets",
                        "title": "Nuggets vs Lakers ML",
                        "price": 0.50,
                        "usdc_size": 500.0,
                        "eventSlug": "nba-den-lal-2026-12-29",
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                open_pos = await bot.db.get_open_positions(cfg.bot_id)
                self.assertEqual(len(open_pos), 1)

                # 2) Close position #1 immediately (simulating early resolve/sell within the same 24h)
                ok_res, _, _, _ = await bot.db.commit_resolve(cfg.bot_id, open_pos[0], 1.0, "resolved_win")
                self.assertTrue(ok_res)
                self.assertEqual(await bot.db.get_open_positions(cfg.bot_id), [])

                # 3) Limousin tries Spread on '-more-markets' within 24h -> BLOCKED by SKIP_WHALE_EVENT_CAP!
                await bot._handle_whale_buy(
                    tw_lim,
                    {
                        "transaction_hash": "0xtx_lim_2_same_24h",
                        "condition_id": "0xc_sp",
                        "token_id": "tok_sp",
                        "outcome": "Nuggets -4.5",
                        "title": "Spread: Nuggets (-4.5)",
                        "price": 0.52,
                        "usdc_size": 500.0,
                        "eventSlug": "nba-den-lal-2026-12-29-more-markets",
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # 4) Different whale entering the same event within 24h -> ALLOWED (cross-whale cap preserved)
                await bot._handle_whale_buy(
                    tw_oth,
                    {
                        "transaction_hash": "0xtx_other_same_event",
                        "condition_id": "0xc_ou",
                        "token_id": "tok_ou",
                        "outcome": "Over",
                        "title": "Nuggets vs Lakers O/U 225.5",
                        "price": 0.49,
                        "usdc_size": 500.0,
                        "eventSlug": "nba-den-lal-2026-12-29-more-markets",
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                actions = await _tx_actions(bot)
                self.assertEqual(actions["0xtx_lim_1"], "BUY")
                self.assertEqual(actions["0xtx_lim_2_same_24h"], "SKIP_WHALE_EVENT_CAP")
                self.assertEqual(actions["0xtx_other_same_event"], "BUY")

                # 5) Backdate Limousin's closed position by 25h (> 24h cooldown) -> now ALLOWED!
                old_iso = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
                await bot.db.conn.execute(
                    "UPDATE positions SET opened_at = ? WHERE id = ?",
                    (old_iso, open_pos[0].id),
                )
                await bot.db.conn.commit()
                wev_ok, _ = await bot._check_whale_event_cap(
                    W_LIMOUSIN, "nba-den-lal-2026-12-29-more-markets", ""
                )
                self.assertTrue(wev_ok)
            finally:
                await bot.db.close()


class TestWhaleDailyStop(unittest.IsolatedAsyncioTestCase):
    async def test_3_consecutive_losses_pauses_only_that_whale_for_20h_with_oneshot_alert(self) -> None:
        end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "live.db"),
                sibling_sport_db_path="",
                initial_balance_usd=500.0,
                sizing_mode="percent",
                trade_size_pct=0.02,
                max_usd_per_market_pct=0.02,
                max_total_open_pct=0.75,
                min_cash_reserve_pct=0.25,
                max_buys_per_market=1,
                max_open_positions_per_whale=3,
                whale_daily_loss_limit_pct=4.5,
                whale_consecutive_loss_limit=3,
                whale_cooldown_hours=20.0,
                min_whale_trade_usd=200.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                max_days_to_resolution=7.0,
                reaction_delay_sec=0.0,
                enable_whale_conviction_sizing=False,
            )
            bot = PolyCopyBot(cfg)
            bot.tg.notify_whale_daily_stop = AsyncMock(return_value=True)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 500.0, "2026-12-29")
                books = {
                    "tok_a1": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                    "tok_a2": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                    "tok_b1": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                }
                bot.api = _FakeBookAPI(books, end_soon)  # type: ignore[assignment]
                tw_lim = TrackedWallet(W_LIMOUSIN, "Limousin · Спорт", True, 0)
                tw_oth = TrackedWallet(W_OTHER, "mde4life1986 · Спорт", True, 0)

                # Seed 3 consecutive small LOSS resolves (-$3 each = -$9 total, < 4.5% of $500) in last 4h
                now_dt = datetime.now(timezone.utc)
                for idx in range(3):
                    ts_iso = (now_dt - timedelta(hours=3 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    await bot.db.conn.execute(
                        """
                        INSERT INTO trades_log (
                            bot_id, timestamp, action, source_wallet, tx_hash,
                            market_question, token_id, outcome, size_usd, shares, fee_usd, pnl_usd, note
                        ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, 'Yes', 0.0, 6.0, 0.0, -3.0, 'loss')
                        """,
                        (cfg.bot_id, ts_iso, W_LIMOUSIN, f"0xres_l_{idx}", f"Game {idx}", f"tok_old_{idx}"),
                    )
                await bot.db.conn.commit()

                # Signal 1 for Limousin -> SKIP_WHALE_DAILY_STOP + 1 TG alert
                await bot._handle_whale_buy(
                    tw_lim,
                    {
                        "transaction_hash": "0xtx_lim_blocked_1",
                        "condition_id": "0xc_a1",
                        "token_id": "tok_a1",
                        "outcome": "Yes",
                        "title": "Blocked Game 1",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                # Signal 2 for Limousin -> SKIP_WHALE_DAILY_STOP, NO duplicate TG alert
                await bot._handle_whale_buy(
                    tw_lim,
                    {
                        "transaction_hash": "0xtx_lim_blocked_2",
                        "condition_id": "0xc_a2",
                        "token_id": "tok_a2",
                        "outcome": "Yes",
                        "title": "Blocked Game 2",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                # Signal for OTHER whale -> MUST NOT be blocked!
                await bot._handle_whale_buy(
                    tw_oth,
                    {
                        "transaction_hash": "0xtx_other_ok",
                        "condition_id": "0xc_b1",
                        "token_id": "tok_b1",
                        "outcome": "Yes",
                        "title": "Other Whale Game",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                actions = await _tx_actions(bot)
                self.assertEqual(actions["0xtx_lim_blocked_1"], "SKIP_WHALE_DAILY_STOP")
                self.assertEqual(actions["0xtx_lim_blocked_2"], "SKIP_WHALE_DAILY_STOP")
                self.assertEqual(actions["0xtx_other_ok"], "BUY")
                self.assertEqual(bot.tg.notify_whale_daily_stop.await_count, 1)

                # Verify cooldown duration is ~20h and after expiry stale pre-cooldown losses don't re-trigger!
                cd = await bot.db.get_whale_cooldown(cfg.bot_id, W_LIMOUSIN)
                self.assertIsNotNone(cd)
                self.assertGreater(cd["remaining_hours"], 19.5)
                after_20h = now_dt + timedelta(hours=20, minutes=5)
                ok_after, _ = await bot._check_whale_daily_stop(tw_lim, now_utc=after_20h)
                self.assertTrue(ok_after)
            finally:
                await bot.db.close()

    async def test_whale_daily_loss_45pct_realized_plus_floating_triggers_stop(self) -> None:
        end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "live.db"),
                sibling_sport_db_path="",
                initial_balance_usd=500.0,
                sizing_mode="percent",
                trade_size_pct=0.02,
                max_usd_per_market_pct=0.02,
                whale_daily_loss_limit_pct=4.5,
                whale_consecutive_loss_limit=3,
                whale_cooldown_hours=20.0,
                min_whale_trade_usd=200.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                reaction_delay_sec=0.0,
                enable_whale_conviction_sizing=False,
            )
            bot = PolyCopyBot(cfg)
            bot.tg.notify_whale_daily_stop = AsyncMock(return_value=True)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 500.0, "2026-12-29")
                # 1 realized LOSS of -$12.00 + 1 open position cost $20 marked at $0.15 (40 sh * 0.15 = $6 -> -$14 floating)
                # Total 24h whale PnL = -$26.00 on ~$474 eq = -5.49% <= -4.5% (only 1 loss, so consecutive limit=3 NOT hit!)
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                await bot.db.conn.execute(
                    """
                    INSERT INTO trades_log (
                        bot_id, timestamp, action, source_wallet, tx_hash,
                        market_question, token_id, outcome, size_usd, shares, fee_usd, pnl_usd, note
                    ) VALUES (?, ?, 'RESOLVE', ?, '0xres_12', 'Game 1', 'tok_r1', 'Yes', 0.0, 24.0, 0.0, -12.0, 'loss')
                    """,
                    (cfg.bot_id, now_iso, W_LIMOUSIN),
                )
                await bot.db.conn.commit()
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet=W_LIMOUSIN,
                    tx_hash="0xbuy_open_mtm",
                    condition_id="0xc_open_mtm",
                    market_question="Open Losing Game",
                    token_id="tok_open_mtm",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=20.0,
                    shares=40.0,
                    fee_usd=0.0,
                )
                books = {
                    "tok_open_mtm": {"bids": [{"price": "0.15", "size": "500"}], "asks": [{"price": "0.16", "size": "500"}]},
                    "tok_next": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                    "tok_other": {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]},
                }
                bot.api = _FakeBookAPI(books, end_soon)  # type: ignore[assignment]
                tw_lim = TrackedWallet(W_LIMOUSIN, "Limousin · Спорт", True, 0)
                tw_oth = TrackedWallet(W_OTHER, "mde4life1986 · Спорт", True, 0)

                await bot._handle_whale_buy(
                    tw_lim,
                    {
                        "transaction_hash": "0xtx_lim_pct_stop",
                        "condition_id": "0xc_next",
                        "token_id": "tok_next",
                        "outcome": "Yes",
                        "title": "Next Game",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                await bot._handle_whale_buy(
                    tw_oth,
                    {
                        "transaction_hash": "0xtx_other_still_ok",
                        "condition_id": "0xc_other",
                        "token_id": "tok_other",
                        "outcome": "Yes",
                        "title": "Other Game",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                actions = await _tx_actions(bot)
                self.assertEqual(actions["0xtx_lim_pct_stop"], "SKIP_WHALE_DAILY_STOP")
                self.assertEqual(actions["0xtx_other_still_ok"], "BUY")
                self.assertEqual(bot.tg.notify_whale_daily_stop.await_count, 1)
            finally:
                await bot.db.close()


class TestDailyKillSwitchRolling24hAndManualResumeReanchor(unittest.IsolatedAsyncioTestCase):
    async def test_daily_loss_7pct_uses_max_of_daily_start_and_rolling_24h_peak_across_1700_utc(self) -> None:
        """Simulates 17:00 UTC (00:00 Tomsk) rollover resetting daily_start mid-drawdown:
        rolling_24h_peak=$500 prevents the reset ($475) from masking an ongoing -7.2% drop to $464."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "live.db"),
                initial_balance_usd=500.0,
                daily_loss_limit_pct=7.0,
                max_drawdown_pct=14.0,
                timezone="Asia/Tomsk",
            )
            bot = PolyCopyBot(cfg)
            bot.tg.notify_kill_switch = AsyncMock()
            await bot.db.connect()
            try:
                t_1500 = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc).timestamp()
                t_1630 = datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc).timestamp()
                t_1705 = datetime(2026, 12, 28, 17, 5, tzinfo=timezone.utc).timestamp()
                t_1800 = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc).timestamp()

                # 15:00 UTC (22:00 Tomsk Dec 28): equity=$500
                await bot.db.ensure_bot_state(cfg.bot_id, 500.0, "2026-12-28")
                bot._today_local_str = lambda: "2026-12-28"  # type: ignore[method-assign]
                snap1 = await bot.compute_portfolio_snapshot(update_watermarks=True, now_epoch=t_1500)
                self.assertAlmostEqual(snap1.rolling_24h_peak_equity_usd, 500.0, places=2)
                self.assertFalse(await bot._evaluate_kill_switch_snapshot(snap1))

                # 16:30 UTC: equity drops to $475 (-5.0% < -7.0% limit -> still active)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 475.0 WHERE bot_id = ?", (cfg.bot_id,)
                )
                await bot.db.conn.commit()
                snap2 = await bot.compute_portfolio_snapshot(update_watermarks=True, now_epoch=t_1630)
                self.assertFalse(await bot._evaluate_kill_switch_snapshot(snap2))

                # 17:05 UTC (00:05 Tomsk Dec 29): midnight rollover resets daily_start_equity_usd -> $475!
                bot._today_local_str = lambda: "2026-12-29"  # type: ignore[method-assign]
                snap3 = await bot.compute_portfolio_snapshot(update_watermarks=True, now_epoch=t_1705)
                self.assertAlmostEqual(snap3.state.daily_start_equity_usd, 475.0, places=2)
                self.assertAlmostEqual(snap3.rolling_24h_peak_equity_usd, 500.0, places=2)
                self.assertAlmostEqual(snap3.daily_base_equity_usd, 500.0, places=2)
                self.assertFalse(await bot._evaluate_kill_switch_snapshot(snap3))

                # 18:00 UTC: equity drops to $464 (-2.3% vs new daily_start=$475, BUT -7.2% vs 24h peak=$500!)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 464.0 WHERE bot_id = ?", (cfg.bot_id,)
                )
                await bot.db.conn.commit()
                snap4 = await bot.compute_portfolio_snapshot(update_watermarks=True, now_epoch=t_1800)
                tripped = await bot._evaluate_kill_switch_snapshot(snap4)
                self.assertTrue(tripped)

                st = await bot.db.get_bot_state(cfg.bot_id)
                assert st is not None
                self.assertFalse(st.is_active)
                self.assertIn("Daily loss limit breached", st.pause_reason or "")
                self.assertIn("24h_peak=$500.00", st.pause_reason or "")
                self.assertEqual(bot.tg.notify_kill_switch.await_count, 1)
            finally:
                await bot.db.close()

    async def test_manual_resume_reanchor_hwm_prevents_tick1_repause_external_db_and_cmd(self) -> None:
        """Reproduces exact live_poly_copy paused state ($410.79 vs stale peak $536.43):
        external SQLite is_active 0->1 (TG Hub / Dashboard) must log MANUAL_RESUME_REANCHOR_HWM,
        re-anchor peak/daily_start/24h_peak to $410.79, and NOT re-trigger Kill-Switch on tick 1."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "live.db"),
                initial_balance_usd=396.06,
                daily_loss_limit_pct=7.0,
                max_drawdown_pct=14.0,
            )
            bot = PolyCopyBot(cfg)
            bot.tg.notify_kill_switch = AsyncMock()
            await bot.db.connect()
            try:
                today = bot._today_local_str()
                await bot.db.ensure_bot_state(cfg.bot_id, 396.06, today)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 410.79 WHERE bot_id = ?", (cfg.bot_id,)
                )
                await bot.db.update_equity_watermarks(cfg.bot_id, 536.43, 500.50, today)
                await bot.db.record_equity_sample(cfg.bot_id, 536.43, 536.43)
                await bot.db.set_bot_active(
                    cfg.bot_id,
                    is_active=False,
                    pause_reason="Max drawdown breached (MTM / плавающий, 3/3 тиков): peak $536.43 -> $428.99 (-20.0% >= -20.0%)",
                )

                # Simulate startup reading paused state (bot remains PAUSED!)
                st_boot = await bot.db.get_bot_state(cfg.bot_id)
                assert st_boot is not None
                bot._last_known_is_active = bool(st_boot.is_active)
                bot._last_known_pause_reason = st_boot.pause_reason or st_boot.last_pause_reason
                self.assertFalse(st_boot.is_active)

                # Simulate owner later pressing "Возобновить торговлю" in TG Hub / Dashboard
                # (hub_collector.py updates is_active=1, pause_reason=NULL directly in SQLite!)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET is_active = 1, pause_reason = NULL WHERE bot_id = ?",
                    (cfg.bot_id,),
                )
                await bot.db.conn.commit()

                # Tick 1 of kill_switch_loop: detect external resume -> MANUAL_RESUME_REANCHOR_HWM
                with self.assertLogs("poly_copy", level="WARNING") as cm:
                    reanchored = await bot._check_manual_resume_reanchor(source="kill_switch_loop")
                self.assertTrue(reanchored)
                self.assertTrue(any("MANUAL_RESUME_REANCHOR_HWM" in m for m in cm.output))

                # Immediately evaluate Kill-Switch on tick 1 -> MUST stay active with 0% dd!
                snap = await bot.compute_portfolio_snapshot(update_watermarks=True)
                tripped = await bot._evaluate_kill_switch_snapshot(snap)
                self.assertFalse(tripped)
                self.assertAlmostEqual(snap.state.peak_equity_usd, 410.79, places=2)
                self.assertAlmostEqual(snap.state.daily_start_equity_usd, 410.79, places=2)
                self.assertAlmostEqual(snap.rolling_24h_peak_equity_usd, 410.79, places=2)
                self.assertAlmostEqual(snap.drawdown_pct, 0.0, places=2)
                st_after = await bot.db.get_bot_state(cfg.bot_id)
                assert st_after is not None
                self.assertTrue(st_after.is_active)
                self.assertIsNone(st_after.last_pause_reason)
                self.assertEqual(bot.tg.notify_kill_switch.await_count, 0)

                # Also verify Telegram /resume path after a daily_loss Kill-Switch pause
                await bot.db.update_equity_watermarks(cfg.bot_id, 450.00, 445.00, today)
                await bot.db.record_equity_sample(cfg.bot_id, 450.00, 450.00)
                await bot.db.set_bot_active(
                    cfg.bot_id,
                    is_active=False,
                    pause_reason="kill_switch: daily_loss (-7.7% <= -7.0%)",
                )
                with self.assertLogs("poly_copy", level="WARNING") as cm2:
                    reply = await bot.cmd_resume("")
                self.assertTrue(any("MANUAL_RESUME_REANCHOR_HWM" in m for m in cm2.output))
                self.assertIn("410.79", reply)
                st_cmd = await bot.db.get_bot_state(cfg.bot_id)
                assert st_cmd is not None
                self.assertTrue(st_cmd.is_active)
                self.assertAlmostEqual(st_cmd.peak_equity_usd, 410.79, places=2)
                self.assertAlmostEqual(st_cmd.daily_start_equity_usd, 410.79, places=2)
                self.assertAlmostEqual(
                    await bot.db.get_rolling_24h_peak_equity(cfg.bot_id) or 0.0, 410.79, places=2
                )
            finally:
                await bot.db.close()

    def test_max_order_pct_config_ceiling_25pct_overrides_looser_vault_4pct(self) -> None:
        eff, conflict = resolve_effective_max_order_pct(4.0, 2.0, config_max_order_pct=2.5)
        self.assertAlmostEqual(eff or 0.0, 2.5)
        self.assertFalse(conflict)

        ex = ClobExecutor(ClobExecutorConfig(execution_mode="LIVE_DRY_RUN", max_order_pct=4.0))
        eff2, conflict2 = ex.sync_guardrails(
            configured_trade_pct=2.0,
            guardrails=WalletSafetyGuardrails(max_trade_pct=4.0, source="vault_db"),
            config_max_order_pct=2.5,
        )
        self.assertEqual(eff2 or 0.0, 2.5)
        self.assertFalse(conflict2)
        self.assertAlmostEqual(ex.cfg.max_order_pct or 0.0, 2.5)

    async def test_paper_3tick_fact_drawdown_debounce_prevents_closing_book_false_pause_and_live_cfg_isolated(
        self,
    ) -> None:
        """Reproduces 2026-12-29 22:29:04Z sim_poly_copy 1-tick closing-book dip 57s before Everton WIN:
        with ks_debounce_fact_drawdown=True (Paper), tick 1 only warns and resets when equity recovers;
        only 3 consecutive ticks trip Kill-Switch. Also confirms Paper=12 active (no Limousin) and
        live/config.copy.live.json remains untouched (1/1 Limousin, ks_debounce_fact_drawdown=False)."""
        paper_cfg = load_config("config.json")
        live_cfg = load_config("live/config.copy.live.json")

        paper_active = [w.label.split(" · ")[0] for w in paper_cfg.tracked_wallets if w.is_active]
        self.assertEqual(len(paper_active), 12)
        self.assertNotIn("Limousin", paper_active)
        self.assertTrue(paper_cfg.ks_debounce_fact_drawdown)
        self.assertEqual(paper_cfg.max_positions_per_whale_per_event, 1)
        self.assertAlmostEqual(paper_cfg.whale_event_cooldown_hours, 24.0)
        self.assertAlmostEqual(paper_cfg.whale_daily_loss_limit_pct, 4.5)
        self.assertEqual(paper_cfg.whale_consecutive_loss_limit, 3)
        self.assertAlmostEqual(paper_cfg.whale_cooldown_hours, 20.0)
        self.assertAlmostEqual(paper_cfg.trade_size_pct, 0.03)
        self.assertEqual(paper_cfg.max_open_positions_per_whale, 3)

        live_active = [w.label.split(" · ")[0] for w in live_cfg.tracked_wallets if w.is_active]
        self.assertEqual(live_active, ["Limousin"])
        self.assertFalse(live_cfg.ks_debounce_fact_drawdown)

        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(td) / "paper_ks.db"),
                execution_mode="PAPER",
                initial_balance_usd=2000.0,
                daily_loss_limit_pct=20.0,
                max_drawdown_pct=30.0,
                ks_debounce_fact_drawdown=True,
            )
            bot = PolyCopyBot(cfg)
            bot.tg.notify_kill_switch = AsyncMock()
            await bot.db.connect()
            try:
                today = bot._today_local_str()
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, today)
                # Realized equity = $3,531.28 vs peak $5,191.91 (-32.0% >= 30%), plus open position cost $141.49
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 3389.79 WHERE bot_id = ?", (cfg.bot_id,)
                )
                await bot.db.update_equity_watermarks(cfg.bot_id, 5191.91, 4030.00, today)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet=W_OTHER,
                    tx_hash="0xeverton_open",
                    condition_id="0xcond_ev",
                    market_question="Everton vs Man City O/U 2.5",
                    token_id="tok_ev",
                    outcome="Under",
                    wallet_price=0.40,
                    sim_price=0.40,
                    slippage_pct=0.0,
                    gross_usd=141.49,
                    shares=343.42,
                    fee_usd=0.0,
                )
                # Restore cash so cash + open_cost = $3,531.28 (realized DD = -32.0%)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 3389.79 WHERE bot_id = ?", (cfg.bot_id,)
                )
                await bot.db.conn.commit()

                async def tick_bid(px: float) -> bool:
                    bot.api.get_orderbook = AsyncMock(
                        return_value={"bids": [{"price": f"{px:.2f}", "size": "500"}], "asks": [{"price": f"{min(0.99, px + 0.01):.2f}", "size": "500"}]}
                    )
                    snap = await bot.compute_portfolio_snapshot(update_watermarks=True)
                    return await bot._evaluate_kill_switch_snapshot(snap)

                # Tick 1: closing-book dip drops MTM to $3,563.50 (-31.4%) while realized=-32.0% -> WARNING 1/3, NOT paused!
                with self.assertLogs("poly_copy", level="WARNING") as cm:
                    self.assertFalse(await tick_bid(0.50))
                self.assertEqual(bot._ks_dd_mtm_breach_ticks, 1)
                self.assertTrue(any("тик 1/3" in m for m in cm.output))
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)

                # Tick 2: book/resolve recovers above -30% floor (bid=0.99 -> eq ~$3,729, -28.2%) -> resets counter to 0!
                self.assertFalse(await tick_bid(0.99))
                self.assertEqual(bot._ks_dd_mtm_breach_ticks, 0)
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)

                # Sustained 3 consecutive ticks below -30% floor MUST trigger Kill-Switch on tick 3/3
                self.assertFalse(await tick_bid(0.50))  # 1/3
                self.assertFalse(await tick_bid(0.50))  # 2/3
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)
                self.assertTrue(await tick_bid(0.50))   # 3/3 -> PAUSED!
                st = await bot.db.get_bot_state(cfg.bot_id)
                assert st is not None
                self.assertFalse(st.is_active)
                self.assertIn("3/3 тиков", st.pause_reason or "")
                self.assertEqual(bot.tg.notify_kill_switch.await_count, 1)
            finally:
                await bot.db.close()


if __name__ == "__main__":
    unittest.main()
