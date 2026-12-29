"""Unit tests for Batch 2 Copytrader Entry Protection Guards (P0-1 & P1-6).

Covers:
1. Execution price corridor (`[min_whale_price, max_whale_price]` on `best_ask` & `vwap_price`)
   and negative slippage block (`SKIP_PRICE_MISMATCH`), including exact `cornboy` incident
   reproduction (`wallet_price=0.315`, `vwap=0.061`).
2. Orderbook relative spread filter (`max_relative_spread_pct = 8%`) and empty-bid rejection
   (`SKIP_WIDE_SPREAD`).
3. Bilateral market-maker detector (`mm_window_sec = 60s`) across single poll batch,
   sequential signals, and static `is_market_maker` config flag (`SKIP_MARKET_MAKER`).
4. Correlated event exposure cap (`max_event_exposure_pct` = 6% in fixtures, 7% = 2x3.5% stakes in live config, on `event_slug` / `negRiskMarketID`),
   safe non-destructive SQLite schema migration, startup Gamma backfill, and atomic commit check
   (`SKIP_EVENT_CAP`).
5. Soft whale conviction sizing (`clamp(whale_usd / median_fill, 0.5, 1.0)`), strict `<= 1.0x`
   3% Wallet Safety Guardrail adherence, `min_order_usd` floor, and dust/hedge rejection
   (`SKIP_WHALE_CONVICTION`).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot_poly_copy import PolyCopyBot, compute_copy_sizing
from src.config import BotConfig, WalletConfig, load_config
from src.db import SimDatabase, TrackedWallet
from src.entry_guards import (
    BilateralMMDetector,
    WhaleConvictionTracker,
    canonical_event_key,
    extract_event_meta_from_event,
    extract_event_meta_from_gamma,
    normalize_event_slug,
)
from src.orderbook import calc_relative_spread, simulate_buy_from_book

REPO_ROOT = Path(__file__).resolve().parent.parent


async def _fetch_trade_log_actions(db: SimDatabase, bot_id: str) -> dict[str, str]:
    assert db._conn is not None
    cur = await db._conn.execute(
        "SELECT tx_hash, action FROM trades_log WHERE bot_id = ?",
        (bot_id,),
    )
    rows = await cur.fetchall()
    return {str(r["tx_hash"]): str(r["action"]) for r in rows}


class TestOrderbookEntryGuardsP01(unittest.TestCase):
    """P0-1: execution price corridor, negative slippage mismatch, and relative spread guard."""

    def test_cornboy_incident_rejected_by_price_low_and_price_mismatch(self) -> None:
        """Reproduces cornboy Dec 15 incident: whale bought @ $0.315, live ask collapsed to $0.061 (-80.6%)."""
        book = {
            "bids": [{"price": "0.060", "size": "500"}],
            "asks": [{"price": "0.061", "size": "500"}],
        }
        # 1) With full live corridor [$0.20, $0.82] -> blocked as SKIP_PRICE_LOW
        res_corridor = simulate_buy_from_book(
            book=book,
            order_usd=11.88,
            wallet_price=0.315,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res_corridor.ok)
        self.assertEqual(res_corridor.skip_action, "SKIP_PRICE_LOW")
        self.assertAlmostEqual(res_corridor.vwap_price or 0.0, 0.061, places=4)
        self.assertIn("exec_price_low", res_corridor.reason)

        # 2) Even if corridor floor were lower ($0.05), negative slippage (-80.6% < -25%) blocks with SKIP_PRICE_MISMATCH
        res_mismatch = simulate_buy_from_book(
            book=book,
            order_usd=11.88,
            wallet_price=0.315,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.05,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res_mismatch.ok)
        self.assertEqual(res_mismatch.skip_action, "SKIP_PRICE_MISMATCH")
        self.assertLess(res_mismatch.slippage_pct or 0.0, -75.0)
        self.assertIn("price_mismatch", res_mismatch.reason)

    def test_in_corridor_negative_slippage_beyond_25pct_rejected_as_price_mismatch(self) -> None:
        """Whale @ $0.60, live VWAP @ $0.40 (-33.3%): inside [$0.20,$0.82] but violates -25% -> SKIP_PRICE_MISMATCH."""
        book = {
            "bids": [{"price": "0.39", "size": "500"}],
            "asks": [{"price": "0.40", "size": "500"}],
        }
        res = simulate_buy_from_book(
            book=book,
            order_usd=12.0,
            wallet_price=0.60,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.skip_action, "SKIP_PRICE_MISMATCH")
        self.assertAlmostEqual(res.vwap_price or 0.0, 0.40, places=4)
        self.assertAlmostEqual(res.slippage_pct or 0.0, -33.3333, places=2)

    def test_exec_price_above_max_corridor_rejected_as_price_high(self) -> None:
        """Whale @ $0.81 (within corridor), live ask @ $0.83 (> $0.82) -> SKIP_PRICE_HIGH."""
        book = {
            "bids": [{"price": "0.82", "size": "500"}],
            "asks": [{"price": "0.83", "size": "500"}],
        }
        res = simulate_buy_from_book(
            book=book,
            order_usd=12.0,
            wallet_price=0.81,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.skip_action, "SKIP_PRICE_HIGH")

    def test_wide_spread_and_empty_bid_rejected_as_skip_wide_spread(self) -> None:
        """(ask - bid) / mid > 8% AND empty bids must both reject with SKIP_WIDE_SPREAD."""
        # 1) bid=0.45, ask=0.50 -> spread = 0.05 / 0.475 = 10.53% > 8%
        wide_book = {
            "bids": [{"price": "0.45", "size": "500"}],
            "asks": [{"price": "0.50", "size": "500"}],
        }
        sp = calc_relative_spread(0.45, 0.50)
        self.assertIsNotNone(sp)
        self.assertGreater(sp or 0.0, 0.10)

        res_wide = simulate_buy_from_book(
            book=wide_book,
            order_usd=12.0,
            wallet_price=0.50,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res_wide.ok)
        self.assertEqual(res_wide.skip_action, "SKIP_WIDE_SPREAD")
        self.assertIn("wide_spread", res_wide.reason)

        # 2) Empty bids (no live bid) -> SKIP_WIDE_SPREAD
        empty_bid_book = {
            "bids": [],
            "asks": [{"price": "0.50", "size": "500"}],
        }
        res_nobid = simulate_buy_from_book(
            book=empty_bid_book,
            order_usd=12.0,
            wallet_price=0.50,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertFalse(res_nobid.ok)
        self.assertEqual(res_nobid.skip_action, "SKIP_WIDE_SPREAD")
        self.assertIn("no_live_bid", res_nobid.reason)

        # 3) Tight spread (0.48 / 0.50 -> 4.08% <= 8%) and healthy negative slippage (-10% >= -25%) -> OK
        good_book = {
            "bids": [{"price": "0.44", "size": "500"}],
            "asks": [{"price": "0.45", "size": "500"}],
        }
        res_ok = simulate_buy_from_book(
            book=good_book,
            order_usd=12.0,
            wallet_price=0.50,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
            min_exec_price=0.20,
            max_exec_price=0.82,
            max_negative_slippage_pct=0.25,
            max_relative_spread_pct=0.08,
        )
        self.assertTrue(res_ok.ok)
        self.assertAlmostEqual(res_ok.vwap_price or 0.0, 0.45, places=4)


class TestBilateralMMAndConvictionUnit(unittest.TestCase):
    """Unit tests for BilateralMMDetector, WhaleConvictionTracker, and compute_copy_sizing."""

    def test_bilateral_mm_detector_window_and_static_flag(self) -> None:
        det = BilateralMMDetector(
            window_sec=60.0,
            market_cooldown_sec=900.0,
            wallet_cooldown_sec=300.0,
            static_mm_wallets=["0xstaticmm"],
        )
        # Static MM flag always blocked
        blk, reason = det.check("0xSTATICMM", "0xcond1")
        self.assertTrue(blk)
        self.assertEqual(reason, "static_market_maker_flag")

        # Same token twice within 60s -> NOT MM
        self.assertFalse(det.record_buy("0xw1", "0xcond_a", "tok_yes", event_ts=1000.0)[0])
        self.assertFalse(det.record_buy("0xw1", "0xcond_a", "tok_yes", event_ts=1020.0)[0])

        # Opposite token > 60s later (1085 - 1020 = 65s > 60s) -> NOT MM
        self.assertFalse(det.record_buy("0xw1", "0xcond_a", "tok_no", event_ts=1085.0)[0])

        # Opposite token within 60s (1120 - 1085 = 35s <= 60s) -> DETECTED as MM!
        is_mm, mm_reason = det.record_buy("0xw1", "0xcond_a", "tok_yes", event_ts=1120.0)
        self.assertTrue(is_mm)
        self.assertIn("bilateral_mm_detected", mm_reason)

        # Wallet cooldown also blocks another condition immediately after
        blk_w, w_reason = det.check("0xw1", "0xcond_other", now_ts=1130.0)
        self.assertTrue(blk_w)
        self.assertIn("wallet_cooldown", w_reason)

    def test_whale_conviction_sizing_respects_3pct_guardrail_and_min_order_floor(self) -> None:
        tracker = WhaleConvictionTracker(
            enabled=True,
            min_samples=5,
            window=40,
            min_mult=0.50,
            max_mult=1.00,
            dust_ratio=0.25,
        )
        w = "0xwhale1"

        # < 5 samples -> fallback 1.0x
        for i in range(4):
            tracker.record_fill(w, 1000.0, f"0xtx_{i}")
        res_fb = tracker.evaluate(w, 300.0)
        self.assertTrue(res_fb.ok)
        self.assertAlmostEqual(res_fb.multiplier, 1.0)
        self.assertIn("fallback_1.0x", res_fb.reason)

        # 5th sample -> median = $1000
        tracker.record_fill(w, 1000.0, "0xtx_4")

        # Huge whale bet ($5000 = 5x median) -> strictly clamped to 1.0x (never exceeds 3% guardrail)
        res_big = tracker.evaluate(w, 5000.0)
        self.assertTrue(res_big.ok)
        self.assertAlmostEqual(res_big.multiplier, 1.0)

        # 75% of median -> 0.75x
        res_mid = tracker.evaluate(w, 750.0)
        self.assertTrue(res_mid.ok)
        self.assertAlmostEqual(res_mid.multiplier, 0.75)

        # 40% of median -> clamped to 0.50x
        res_low = tracker.evaluate(w, 400.0)
        self.assertTrue(res_low.ok)
        self.assertAlmostEqual(res_low.multiplier, 0.50)

        # 20% of median (< 0.25x dust_ratio) -> rejected!
        res_dust = tracker.evaluate(w, 200.0)
        self.assertFalse(res_dust.ok)
        self.assertIn("whale_conviction_dust", res_dust.reason)

        # Verify compute_copy_sizing NEVER exceeds 3% guardrail even if caller passes > 1.0
        cfg = BotConfig(
            sizing_mode="percent",
            trade_size_pct=0.03,
            max_usd_per_market_pct=0.06,
            max_event_exposure_pct=0.06,
            min_order_usd=5.0,
            min_order_max_equity_pct=0.05,
        )
        plan_hi = compute_copy_sizing(400.0, cfg, conviction_mult=2.5)
        self.assertTrue(plan_hi.ok)
        self.assertAlmostEqual(plan_hi.order_usd, 12.00)  # strictly 3.0% of $400
        self.assertAlmostEqual(plan_hi.stake_pct, 0.03, places=4)
        self.assertAlmostEqual(plan_hi.conviction_mult, 1.0)
        self.assertAlmostEqual(plan_hi.max_event_exposure_usd, 24.00)  # 6.0% of $400

        # Reduced stake at 0.5x on $400 equity -> $6.00 (1.5%, >= $5.0 min_order_usd)
        plan_half = compute_copy_sizing(400.0, cfg, conviction_mult=0.5)
        self.assertTrue(plan_half.ok)
        self.assertAlmostEqual(plan_half.order_usd, 6.00)
        self.assertAlmostEqual(plan_half.stake_pct, 0.015, places=4)

        # Reduced stake below min_order_usd ($250 * 3% = $7.50, 0.5x = $3.75) -> floored to $5.00 (<= 3%)
        plan_floor = compute_copy_sizing(250.0, cfg, conviction_mult=0.5)
        self.assertTrue(plan_floor.ok)
        self.assertAlmostEqual(plan_floor.order_usd, 5.00)
        self.assertLessEqual(plan_floor.stake_pct, 0.03 + 1e-9)


class TestEndToEndCopyEntryGuards(unittest.IsolatedAsyncioTestCase):
    """End-to-end async tests on PolyCopyBot + SimDatabase covering all P0-1 & P1-6 paths."""

    async def test_cornboy_incident_and_wide_spread_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "copy.db"),
                execution_mode="PAPER",
                sizing_mode="percent",
                trade_size_pct=0.03,
                max_usd_per_market_pct=0.06,
                max_event_exposure_pct=0.06,
                min_order_usd=5.0,
                min_whale_trade_usd=200.0,
                min_whale_price=0.20,
                max_whale_price=0.82,
                max_negative_slippage_pct=0.25,
                max_relative_spread_pct=0.08,
                reaction_delay_sec=0.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-15")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")

                books = {
                    # 1) cornboy incident: whale @ 0.315, book collapsed to 0.061 -> SKIP_PRICE_LOW
                    "tok_cornboy": {
                        "bids": [{"price": "0.060", "size": "1000"}],
                        "asks": [{"price": "0.061", "size": "1000"}],
                    },
                    # 2) negative slippage inside corridor: whale @ 0.65, book @ 0.40 (-38.5%) -> SKIP_PRICE_MISMATCH
                    "tok_mismatch": {
                        "bids": [{"price": "0.39", "size": "1000"}],
                        "asks": [{"price": "0.40", "size": "1000"}],
                    },
                    # 3) wide spread (bid=0.45, ask=0.50 -> 10.5% > 8%) -> SKIP_WIDE_SPREAD
                    "tok_wide": {
                        "bids": [{"price": "0.45", "size": "1000"}],
                        "asks": [{"price": "0.50", "size": "1000"}],
                    },
                    # 4) no live bid -> SKIP_WIDE_SPREAD
                    "tok_nobid": {
                        "bids": [],
                        "asks": [{"price": "0.50", "size": "1000"}],
                    },
                }

                class _FakeAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_market_event_meta(self, cid: str) -> tuple[str, str]:
                        return f"evt-{cid}", ""

                    async def get_orderbook(self, token_id: str) -> dict:
                        return books[token_id]

                bot.api = _FakeAPI()  # type: ignore[assignment]
                cornboy = TrackedWallet("0xa1637e689a20a163ff07daab425c610c5ea44dd3", "cornboy", True, 0)

                scenarios = [
                    ("0xtx1", "0xc1", "tok_cornboy", 0.315, "SKIP_PRICE_LOW"),
                    ("0xtx2", "0xc2", "tok_mismatch", 0.65, "SKIP_PRICE_MISMATCH"),
                    ("0xtx3", "0xc3", "tok_wide", 0.50, "SKIP_WIDE_SPREAD"),
                    ("0xtx4", "0xc4", "tok_nobid", 0.50, "SKIP_WIDE_SPREAD"),
                ]
                for tx, cid, tid, px, _expected in scenarios:
                    await bot._handle_whale_buy(
                        cornboy,
                        {
                            "transaction_hash": tx,
                            "condition_id": cid,
                            "token_id": tid,
                            "outcome": "Yes",
                            "title": f"Market {tid}",
                            "price": px,
                            "usdc_size": 500.0,
                        },
                    )
                    if bot._bg_tasks:
                        await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 0)
                by_tx = await _fetch_trade_log_actions(bot.db, cfg.bot_id)
                for tx, _cid, _tid, _px, expected in scenarios:
                    self.assertEqual(by_tx.get(tx), expected, f"tx={tx} expected {expected}, got {by_tx.get(tx)}")
            finally:
                await bot.db.close()

    async def test_bilateral_mm_single_poll_batch_blocks_both_legs(self) -> None:
        """Two opposite token_ids of the same condition_id in ONE poll batch -> BOTH blocked with SKIP_MARKET_MAKER."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "mm.db"),
                execution_mode="PAPER",
                sizing_mode="percent",
                reaction_delay_sec=0.0,
                mm_window_sec=60.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-15")
                now_ts = int(datetime.now(timezone.utc).timestamp())
                w_mm = TrackedWallet("0xa1637e689a20a163ff07daab425c610c5ea44dd3", "cornboy · MM", True, now_ts - 10)
                await bot.db.sync_tracked_wallets(
                    [WalletConfig(address=w_mm.address, label=w_mm.label, is_active=True)],
                    now_ts - 10,
                )

                class _FakeMMAPI:
                    def __init__(self) -> None:
                        self.book_calls = 0

                    async def get_user_activity(self, **_kwargs):
                        return (
                            [
                                {
                                    "type": "TRADE",
                                    "side": "BUY",
                                    "timestamp": now_ts - 2,
                                    "transaction_hash": "0xmm_leg_yes",
                                    "condition_id": "0xcond_xrp_15m",
                                    "token_id": "tok_up",
                                    "outcome": "Up",
                                    "title": "XRP Up or Down 15m",
                                    "price": 0.52,
                                    "usdc_size": 450.0,
                                },
                                {
                                    "type": "TRADE",
                                    "side": "BUY",
                                    "timestamp": now_ts - 1,
                                    "transaction_hash": "0xmm_leg_no",
                                    "condition_id": "0xcond_xrp_15m",
                                    "token_id": "tok_down",
                                    "outcome": "Down",
                                    "title": "XRP Up or Down 15m",
                                    "price": 0.47,
                                    "usdc_size": 450.0,
                                },
                            ],
                            None,
                        )

                    async def get_orderbook(self, _tid: str) -> dict:
                        self.book_calls += 1
                        return {"bids": [{"price": "0.50", "size": "500"}], "asks": [{"price": "0.51", "size": "500"}]}

                fake_api = _FakeMMAPI()
                bot.api = fake_api  # type: ignore[assignment]

                with self.assertLogs("poly_copy", level="WARNING") as cm:
                    ok = await bot._poll_single_wallet(w_mm)
                self.assertTrue(ok)
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # Zero CLOB calls and zero open positions — BOTH legs rejected!
                self.assertEqual(fake_api.book_calls, 0)
                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 0)
                actions = await _fetch_trade_log_actions(bot.db, cfg.bot_id)
                self.assertEqual(actions.get("0xmm_leg_yes"), "SKIP_MARKET_MAKER")
                self.assertEqual(actions.get("0xmm_leg_no"), "SKIP_MARKET_MAKER")
                self.assertTrue(
                    any("SKIP_MARKET_MAKER" in line and "cornboy" in line and "0xcond_xrp_15m" in line for line in cm.output)
                )
            finally:
                await bot.db.close()

    async def test_correlated_event_cap_allows_two_blocks_third_and_migrates_legacy_db(self) -> None:
        """2 correlated strikes sharing event_slug up to 6% pass; 3rd -> SKIP_EVENT_CAP; unrelated passes."""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy_live_copy.db"
            # Seed a legacy DB WITHOUT event_slug / neg_risk_market_id columns and with 1 existing OPEN row
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE bots_state (
                    bot_id TEXT PRIMARY KEY,
                    initial_balance_usd REAL NOT NULL,
                    cash_usd REAL NOT NULL,
                    peak_equity_usd REAL NOT NULL,
                    daily_start_equity_usd REAL NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    pause_reason TEXT,
                    updated_at TEXT NOT NULL,
                    daily_reset_date TEXT
                );
                CREATE TABLE positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot_id TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    market_question TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    shares REAL NOT NULL,
                    avg_entry_price REAL NOT NULL,
                    cost_usd REAL NOT NULL,
                    source_wallet TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    buy_count INTEGER NOT NULL DEFAULT 1
                );
                INSERT INTO bots_state VALUES (
                    'live_poly_copy', 400.0, 388.0, 400.0, 400.0, 1, NULL, '2026-12-15T00:00:00Z', '2026-12-15'
                );
                INSERT INTO positions (
                    bot_id, source_wallet, condition_id, market_question, token_id, outcome,
                    shares, avg_entry_price, cost_usd, status, opened_at, buy_count
                ) VALUES (
                    'live_poly_copy', '0xwhale', '0xcond_xrp_1', 'Will XRP reach $2.00?',
                    'tok_xrp_1', 'Yes', 20.0, 0.59, 12.00, 'OPEN', '2026-12-15T00:00:00Z', 1
                );
                """
            )
            conn.commit()
            conn.close()

            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(db_path),
                execution_mode="PAPER",
                sizing_mode="percent",
                trade_size_pct=0.03,
                max_usd_per_market_pct=0.06,
                max_event_exposure_pct=0.06,
                min_order_usd=5.0,
                reaction_delay_sec=0.0,
                max_days_to_resolution=30.0,
                enable_whale_conviction_sizing=False,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeEventAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_market_event_meta(self, cid: str) -> tuple[str, str]:
                        if cid.startswith("0xcond_xrp"):
                            return "what-price-will-xrp-hit-on-december-15-2026", "0xnrm_xrp"
                        return "what-price-will-btc-hit-on-december-15-2026", "0xnrm_btc"

                    async def get_orderbook(self, _tid: str) -> dict:
                        return {
                            "bids": [{"price": "0.58", "size": "1000"}],
                            "asks": [{"price": "0.59", "size": "1000"}],
                        }

                bot.api = _FakeEventAPI()  # type: ignore[assignment]

                # Existing open row survived schema migration and gets backfilled from Gamma!
                await bot._backfill_open_position_event_meta()
                open_before = await bot.db.get_open_positions(cfg.bot_id)
                self.assertEqual(len(open_before), 1)
                self.assertEqual(open_before[0].event_slug, "what-price-will-xrp-hit-on-december-15-2026")
                self.assertEqual(open_before[0].neg_risk_market_id, "0xnrm_xrp")

                w = TrackedWallet("0x934a375567da25fb5b8989b870d62087fd4ca684", "Richidd", True, 0)

                # Strike #2 on same XRP event: $12 existing + $12 new = $24 <= $24 (6% of $400) -> PASSES!
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_xrp_2",
                        "condition_id": "0xcond_xrp_2",
                        "token_id": "tok_xrp_2",
                        "outcome": "Yes",
                        "title": "Will XRP reach $2.20?",
                        "event_slug": "what-price-will-xrp-hit-on-december-15-2026",
                        "price": 0.59,
                        "usdc_size": 600.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 2)
                xrp_cost = await bot.db.get_event_open_cost(
                    cfg.bot_id, event_slug="what-price-will-xrp-hit-on-december-15-2026"
                )
                self.assertLessEqual(xrp_cost, 24.0 + 1e-6)
                self.assertGreaterEqual(xrp_cost, 23.5)

                # Strike #3 on SAME XRP event: $24 + $12 = $36 > $24 (6%) -> BLOCKED with SKIP_EVENT_CAP!
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_xrp_3_blocked",
                        "condition_id": "0xcond_xrp_3",
                        "token_id": "tok_xrp_3",
                        "outcome": "Yes",
                        "title": "Will XRP reach $2.40?",
                        "event_slug": "what-price-will-xrp-hit-on-december-15-2026",
                        "price": 0.59,
                        "usdc_size": 600.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 2)

                # Direct atomic DB check via neg_risk_market_id fallback (empty event_slug) ALSO enforces SKIP_EVENT_CAP
                committed, _cash, rej_act, _rej_rsn = await bot.db.commit_buy_atomic(
                    bot_id=cfg.bot_id,
                    source_wallet=w.address,
                    tx_hash="0xtx_xrp_4_nrm_atomic",
                    condition_id="0xcond_xrp_4",
                    market_question="Will XRP reach $2.60?",
                    token_id="tok_xrp_4",
                    outcome="Yes",
                    wallet_price=0.59,
                    sim_price=0.59,
                    slippage_pct=0.0,
                    gross_usd=12.0,
                    shares=20.0,
                    fee_usd=0.15,
                    max_buys_per_market=2,
                    max_usd_per_market=24.0,
                    max_total_open_usd=280.0,
                    min_cash_reserve_usd=120.0,
                    dedup_cooldown_sec=0.0,
                    event_slug="",
                    neg_risk_market_id="0xnrm_xrp",
                    max_event_exposure_usd=24.0,
                )
                self.assertFalse(committed)
                self.assertEqual(rej_act, "SKIP_EVENT_CAP")

                # Unrelated BTC event STILL passes!
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_btc_1",
                        "condition_id": "0xcond_btc_1",
                        "token_id": "tok_btc_1",
                        "outcome": "Yes",
                        "title": "Will BTC reach $110k?",
                        "event_slug": "what-price-will-btc-hit-on-december-15-2026",
                        "price": 0.59,
                        "usdc_size": 600.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 3)

                by_tx = await _fetch_trade_log_actions(bot.db, cfg.bot_id)
                self.assertEqual(by_tx.get("0xtx_xrp_2"), "BUY")
                self.assertEqual(by_tx.get("0xtx_xrp_3_blocked"), "SKIP_EVENT_CAP")
                self.assertEqual(by_tx.get("0xtx_btc_1"), "BUY")
            finally:
                await bot.db.close()

    async def test_whale_conviction_end_to_end_scales_down_and_skips_dust(self) -> None:
        """End-to-end: small whale bet scales down to 0.5x; dust < 0.25x median -> SKIP_WHALE_CONVICTION."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "conv.db"),
                execution_mode="PAPER",
                sizing_mode="percent",
                trade_size_pct=0.03,
                max_usd_per_market_pct=0.06,
                max_event_exposure_pct=0.06,
                min_order_usd=5.0,
                min_whale_trade_usd=200.0,
                reaction_delay_sec=0.0,
                max_days_to_resolution=30.0,
                enable_whale_conviction_sizing=True,
                whale_conviction_min_samples=5,
                whale_conviction_min_mult=0.50,
                whale_conviction_max_mult=1.00,
                whale_conviction_dust_ratio=0.25,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-15")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeConvAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_market_event_meta(self, cid: str) -> tuple[str, str]:
                        return f"evt-{cid}", ""

                    async def get_orderbook(self, _tid: str) -> dict:
                        return {
                            "bids": [{"price": "0.49", "size": "1000"}],
                            "asks": [{"price": "0.50", "size": "1000"}],
                        }

                bot.api = _FakeConvAPI()  # type: ignore[assignment]
                w = TrackedWallet("0x52d93dcf81444f793dda7fedc370f7a35101fb1a", "LuckyLoo", True, 0)

                # Seed 5 historical BUY fills of $1000 (median = $1000)
                for idx in range(5):
                    bot._conviction.record_fill(w.address, 1000.0, f"0xseed_{idx}")

                # 1) Dust/hedge whale trade $220 (0.22x < 0.25x, >= $200 min_whale_trade_usd) -> SKIP_WHALE_CONVICTION
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_dust",
                        "condition_id": "0xcond_dust",
                        "token_id": "tok_dust",
                        "outcome": "Yes",
                        "title": "Dust Hedge Market",
                        "price": 0.50,
                        "usdc_size": 220.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # 2) Half-conviction whale trade $400 (0.40x -> clamped to 0.50x) -> $6.00 stake (vs $12.00 base)
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_half",
                        "condition_id": "0xcond_half",
                        "token_id": "tok_half",
                        "outcome": "Yes",
                        "title": "Small Conviction Market",
                        "price": 0.50,
                        "usdc_size": 400.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # 3) High-conviction whale trade $3000 (3.0x -> strictly clamped to 1.0x) -> <= 3% guardrail ($12.00)
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_high",
                        "condition_id": "0xcond_high",
                        "token_id": "tok_high",
                        "outcome": "Yes",
                        "title": "High Conviction Market",
                        "price": 0.50,
                        "usdc_size": 3000.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                positions = await bot.db.get_open_positions(cfg.bot_id)
                by_cid = {p.condition_id: p for p in positions}
                self.assertEqual(len(positions), 2)
                self.assertNotIn("0xcond_dust", by_cid)
                self.assertAlmostEqual(by_cid["0xcond_half"].cost_usd, 6.00, places=2)
                self.assertLessEqual(by_cid["0xcond_high"].cost_usd, 12.00 + 1e-6)
                self.assertGreaterEqual(by_cid["0xcond_high"].cost_usd, 11.90)

                by_tx = await _fetch_trade_log_actions(bot.db, cfg.bot_id)
                self.assertEqual(by_tx.get("0xtx_dust"), "SKIP_WHALE_CONVICTION")
                self.assertEqual(by_tx.get("0xtx_half"), "BUY")
                self.assertEqual(by_tx.get("0xtx_high"), "BUY")
            finally:
                await bot.db.close()

    def test_live_copy_config_contains_batch2_thresholds(self) -> None:
        cfg_path = REPO_ROOT / "live" / "config.copy.live.json"
        cfg = load_config(str(cfg_path))
        self.assertAlmostEqual(cfg.min_whale_price, 0.40)
        self.assertAlmostEqual(cfg.max_whale_price, 0.65)
        self.assertAlmostEqual(cfg.max_negative_slippage_pct, 0.25)
        self.assertAlmostEqual(cfg.max_relative_spread_pct, 0.08)
        self.assertAlmostEqual(cfg.mm_window_sec, 60.0)
        # Risk armor 2026-12-29: 2.0% stakes, 2.5% max_order_pct, 3 open/whale, 7% cross-whale event cap
        self.assertAlmostEqual(cfg.max_event_exposure_pct, 0.07)
        self.assertAlmostEqual(cfg.trade_size_pct, 0.02)
        self.assertAlmostEqual(cfg.max_order_pct or 0.0, 2.5)
        self.assertEqual(cfg.max_days_to_resolution, 7.0)
        self.assertEqual(cfg.max_open_positions_per_whale, 3)
        self.assertAlmostEqual(cfg.whale_event_cooldown_hours, 24.0)
        self.assertAlmostEqual(cfg.whale_daily_loss_limit_pct, 4.5)
        self.assertEqual(cfg.whale_consecutive_loss_limit, 3)
        self.assertAlmostEqual(cfg.whale_cooldown_hours, 20.0)
        self.assertAlmostEqual(cfg.daily_loss_limit_pct, 7.0)
        self.assertAlmostEqual(cfg.max_drawdown_pct, 14.0)
        self.assertAlmostEqual(cfg.max_total_open_pct, 0.75)
        self.assertAlmostEqual(cfg.min_cash_reserve_pct, 0.25)
        self.assertLessEqual(2 * cfg.trade_size_pct, cfg.max_event_exposure_pct + 1e-9)
        self.assertTrue(cfg.enable_whale_conviction_sizing)
        self.assertAlmostEqual(cfg.whale_conviction_dust_ratio, 0.25)

    async def test_event_slug_more_markets_normalization_blocks_cross_whale_bypass(self) -> None:
        """Audit 2026-12-18: aus-syd-per-2026-12-18 and aus-syd-per-2026-12-18-more-markets share ONE event_cap."""
        # 1) Pure slug normalization cases
        self.assertEqual(normalize_event_slug("aus-syd-per-2026-12-18-more-markets"), "aus-syd-per-2026-12-18")
        self.assertEqual(normalize_event_slug("AUS-SYD-PER-2026-12-18-MORE-MARKETS "), "aus-syd-per-2026-12-18")
        self.assertEqual(normalize_event_slug("sea-fro-laz-2026-12-18-total-corners"), "sea-fro-laz-2026-12-18")
        self.assertEqual(normalize_event_slug("SEA-FRO-LAZ-2026-12-18-TOTAL-CORNERS"), "sea-fro-laz-2026-12-18")
        self.assertEqual(normalize_event_slug("epl-ars-che-2026-12-20-corners"), "epl-ars-che-2026-12-20")
        self.assertEqual(normalize_event_slug("nba-atl-den-2026-12-17-player-props"), "nba-atl-den-2026-12-17")
        self.assertEqual(normalize_event_slug("nba-atl-den-2026-12-17-alt-lines"), "nba-atl-den-2026-12-17")
        self.assertEqual(normalize_event_slug("epl-mac-hul-2026-12-19"), "epl-mac-hul-2026-12-19")
        self.assertEqual(
            canonical_event_key("aus-syd-per-2026-12-18-more-markets"),
            canonical_event_key("aus-syd-per-2026-12-18"),
        )
        self.assertEqual(
            canonical_event_key("sea-fro-laz-2026-12-18-total-corners"),
            canonical_event_key("sea-fro-laz-2026-12-18"),
        )
        self.assertEqual(
            canonical_event_key("sea-fro-laz-2026-12-18-corners"),
            canonical_event_key("sea-fro-laz-2026-12-18"),
        )
        self.assertEqual(
            extract_event_meta_from_event({"eventSlug": "aus-syd-per-2026-12-18-more-markets"})[0],
            "aus-syd-per-2026-12-18",
        )
        self.assertEqual(
            extract_event_meta_from_event({"eventSlug": "sea-fro-laz-2026-12-18-total-corners"})[0],
            "sea-fro-laz-2026-12-18",
        )
        self.assertEqual(
            extract_event_meta_from_gamma({"events": [{"slug": "spl-hil-abh-2026-12-17-more-markets"}]})[0],
            "spl-hil-abh-2026-12-17",
        )
        self.assertEqual(
            extract_event_meta_from_gamma({"events": [{"slug": "sea-fro-laz-2026-12-18-total-corners"}]})[0],
            "sea-fro-laz-2026-12-18",
        )

        # 2) End-to-end DB + PolyCopyBot event_exposure_cap check (including legacy unnormalized DB row)
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(td) / "sim.db"),
                initial_balance_usd=2000.0,
                sizing_mode="percent",
                trade_size_pct=0.035,
                max_usd_per_market_pct=0.035,
                max_buys_per_market=1,
                max_event_exposure_pct=0.06,  # $120 cap on $2000 eq (< 2 * $70 = $140)
                min_whale_price=0.40,
                max_whale_price=0.65,
                reaction_delay_sec=0.0,
                enable_whale_conviction_sizing=False,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-18")
                # Seed a legacy pre-fix OPEN row storing raw '-more-markets' directly in SQLite
                await bot.db.conn.execute(
                    """
                    INSERT INTO positions (
                        bot_id, condition_id, market_question, token_id, outcome,
                        shares, avg_entry_price, cost_usd, source_wallet, status,
                        opened_at, event_slug, neg_risk_market_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, '')
                    """,
                    (
                        cfg.bot_id,
                        "0xcond_ou25",
                        "Sydney FC vs. Perth Glory FC: O/U 2.5",
                        "tok_under",
                        "Under",
                        150.0,
                        0.46,
                        70.0,
                        "0xwhale_a",
                        "2026-12-18T08:16:13Z",
                        "aus-syd-per-2026-12-18-more-markets",
                    ),
                )
                await bot.db.conn.commit()

                # Legacy row must be counted when querying base slug AND vice versa
                ev_cost_base = await bot.db.get_event_open_cost(cfg.bot_id, event_slug="aus-syd-per-2026-12-18")
                ev_cost_more = await bot.db.get_event_open_cost(
                    cfg.bot_id, event_slug="aus-syd-per-2026-12-18-more-markets"
                )
                self.assertAlmostEqual(ev_cost_base, 70.0, places=4)
                self.assertAlmostEqual(ev_cost_more, 70.0, places=4)

                # Different whale attempts main market ($70 -> $70+$70=$140 > $120 cap) -> blocked!
                allowed, reason, _ = await bot._check_event_cap(
                    "aus-syd-per-2026-12-18", "", 70.0, 120.0
                )
                self.assertFalse(allowed)
                self.assertIn("event_exposure_cap", reason)

                # Atomic commit_buy_atomic inside BEGIN IMMEDIATE must ALSO block it!
                committed, _, rej_act, rej_reason = await bot.db.commit_buy_atomic(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale_b",
                    tx_hash="0xtx_bypass_attempt",
                    condition_id="0xcond_win",
                    market_question="Will Sydney FC win on 2026-12-18?",
                    token_id="tok_no",
                    outcome="No",
                    wallet_price=0.45,
                    sim_price=0.45,
                    slippage_pct=0.0,
                    gross_usd=70.0,
                    shares=150.0,
                    fee_usd=1.7,
                    max_buys_per_market=1,
                    max_usd_per_market=70.0,
                    max_total_open_usd=1400.0,
                    min_cash_reserve_usd=600.0,
                    event_slug="aus-syd-per-2026-12-18",
                    max_event_exposure_usd=120.0,
                )
                self.assertFalse(committed)
                self.assertEqual(rej_act, "SKIP_EVENT_CAP")
                self.assertIn("aus-syd-per-2026-12-18", rej_reason)
            finally:
                await bot.db.close()


if __name__ == "__main__":
    unittest.main()
