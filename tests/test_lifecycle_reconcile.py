"""Unit tests for Batch 3: Order Lifecycle, Real CLOB Fees, SELL Fixes & On-Chain Reconciliation.

Covers:
1. P0-2: DELAYED/LIVE order cancel + post-cancel reconcile_fill (confirmed 0-fill vs filled-right-before-cancel
   vs unresolved PENDING_RECONCILE), pending_orders intent journal, asyncio.shield on shutdown, and
   CRITICAL alert + pause on DB commit failure after live fill.
2. P1-1: Real CLOB V2/V3 fee formula `rate * p * (1-p) * shares` (0.01 crypto, 0.05 sports), explicit
   CLOB fee override, cash deduction on BUY & SELL, and `accounting_ok` invariant across BUY/SELL/RESOLVE.
3. P1-4: Separation of `not enough balance/allowance` (`CLOB_INSUFFICIENT_BALANCE` -> error counter) vs
   `order couldn't be fully filled` (`SKIP_FOK_UNFILLED`), dust closure (`0.0033 < 0.01` shares -> CLOSED),
   and bounded `sell-retry` queue with backoff.
4. P1-2: `reconcile_onchain_state` clean match, cash drift > max($1, 1% eq) -> kill_switch: reconcile_drift,
   ghost on-chain position -> kill_switch: reconcile_drift, and AutoRedeem catch-up avoiding false alarms.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from bot_poly_copy import PolyCopyBot, match_onchain_redeem_for_position
from shared.clob_executor import (
    ClobExecutor,
    ClobExecutorConfig,
    LiveCredentials,
    OrderResult,
    calc_clob_taker_fee_usd,
    is_fok_unfilled_error,
    is_insufficient_balance_error,
)
from src.config import BotConfig
from src.db import TrackedWallet


def _make_live_executor(mock_client: MagicMock, **cfg_overrides) -> ClobExecutor:
    async def _geo(_px):
        return {"blocked": False, "country": "LV", "ip": "1.2.3.4", "region": "RIX"}

    cfg_kwargs = dict(
        execution_mode="MICRO_LIVE",
        proxy_url="http://u:p@1.2.3.4:31280",
        require_proxy=True,
        min_shares=5.0,
        min_order_usd=1.0,
        max_consecutive_errors=3,
        reconcile_poll_delays_sec=(0.0, 0.0),
        post_cancel_reconcile_delay_sec=0.0,
    )
    cfg_kwargs.update(cfg_overrides)
    cfg = ClobExecutorConfig(**cfg_kwargs)
    creds = LiveCredentials(
        wallet_address="0x1111111111111111111111111111111111111111",
        funder_address="0xc9018c2e95fd14c9f44d6009873d132e543328f3",
        signature_type=3,
        private_key="0x" + "11" * 32,
        api_key="k",
        api_secret="s",
        api_passphrase="p",
        proxy_url="http://u:p@1.2.3.4:31280",
    )
    return ClobExecutor(cfg, credentials=creds, clob_client=mock_client, geoblock_fetcher=_geo)


class TestOrderLifecycleAndFeesP02P11P14(unittest.IsolatedAsyncioTestCase):
    """P0-2 (cancel + post-cancel reconcile), P1-1 (CLOB V2/V3 fees), P1-4 (balance vs FOK split)."""

    async def test_delayed_order_cancelled_and_reconciled_zero_fill(self) -> None:
        """Hanging DELAYED order -> cancel_order(oid) -> final reconcile returns CANCELED 0 shares -> UNFILLED."""
        client = MagicMock()
        client.create_order.return_value = {"signed": True}
        client.post_order.return_value = {"orderID": "ord_delay_0", "status": "DELAYED", "success": True}
        client.get_order.side_effect = [
            {"status": "DELAYED", "size_matched": "0", "original_size": "20", "price": "0.50"},
            {"status": "DELAYED", "size_matched": "0", "original_size": "20", "price": "0.50"},
            # Final reconcile AFTER cancel_order confirms terminal CANCELED with 0 matched shares
            {"status": "CANCELED", "size_matched": "0", "original_size": "20", "price": "0.50"},
        ]
        client.cancel_order.return_value = {"canceled": ["ord_delay_0"]}

        ex = _make_live_executor(client)
        res = await ex.place_order(token_id="tok_1", side="BUY", price=0.50, size_usd=10.0, order_type="FOK")

        self.assertFalse(res.ok)
        self.assertEqual(res.status, "UNFILLED")
        self.assertEqual(res.reason, "SKIP_FOK_UNFILLED")
        self.assertFalse(res.needs_reconcile)
        self.assertEqual(client.cancel_order.call_count, 1)
        self.assertEqual(client.get_order.call_count, 3)
        self.assertEqual(ex.consecutive_errors, 0)

    async def test_delayed_order_filled_right_before_cancel_is_recorded(self) -> None:
        """Hanging DELAYED order fills right before cancel_order -> final reconcile sees fill -> returns ok=True!"""
        client = MagicMock()
        client.create_order.return_value = {"signed": True}
        client.post_order.return_value = {"orderID": "ord_race_fill", "status": "DELAYED", "success": True}
        client.get_order.side_effect = [
            {"status": "DELAYED", "size_matched": "0", "original_size": "20", "price": "0.50"},
            {"status": "LIVE", "size_matched": "0", "original_size": "20", "price": "0.50"},
            # Post-cancel reconcile catches fill that raced ahead of cancel!
            {"status": "MATCHED", "size_matched": "20", "original_size": "20", "price": "0.50"},
        ]
        client.cancel_order.return_value = {"not_canceled": {"ord_race_fill": "already_matched"}}

        ex = _make_live_executor(client)
        res = await ex.place_order(
            token_id="tok_race",
            side="BUY",
            price=0.50,
            size_usd=10.0,
            order_type="FOK",
            fee_schedule_rate=0.01,
        )

        self.assertTrue(res.ok)
        self.assertEqual(res.shares, 20.0)
        self.assertAlmostEqual(res.fill_price, 0.50, places=4)
        self.assertAlmostEqual(res.filled_usd, 10.0, places=4)
        # Real CLOB V2 fee: 0.01 * 0.50 * 0.50 * 20 = $0.05 (NOT fake 1.25% = $0.125)
        self.assertAlmostEqual(res.fee_usd, 0.05, places=6)
        self.assertEqual(res.fee_source, "clob_v2_formula")
        self.assertEqual(client.cancel_order.call_count, 1)
        self.assertEqual(client.get_order.call_count, 3)

    async def test_delayed_order_still_pending_after_cancel_flags_needs_reconcile(self) -> None:
        """If cancel + final reconcile cannot prove terminal 0-fill, mark PENDING_RECONCILE (never UNFILLED!)."""
        client = MagicMock()
        client.create_order.return_value = {"signed": True}
        client.post_order.return_value = {"orderID": "ord_stuck", "status": "LIVE", "success": True}
        client.get_order.return_value = {"status": "LIVE", "size_matched": "0", "original_size": "20", "price": "0.50"}
        client.cancel_order.side_effect = RuntimeError("timeout cancelling")

        ex = _make_live_executor(client)
        res = await ex.place_order(token_id="tok_stuck", side="BUY", price=0.50, size_usd=10.0)

        self.assertFalse(res.ok)
        self.assertEqual(res.status, "PENDING_RECONCILE")
        self.assertEqual(res.reason, "CLOB_ORDER_PENDING_RECONCILE")
        self.assertTrue(res.needs_reconcile)
        self.assertEqual(ex.consecutive_errors, 1)

    def test_real_clob_v2_v3_fee_formula_matches_empirical_onchain_fills(self) -> None:
        """Exact verification against observed Polymarket live fills (crypto v2 = 0.01, sports v3 = 0.05)."""
        # Real BTC > $44k fill: p=0.81, shares=14.024692 -> on-chain entry_fees_usdc = 0.021584
        btc_fee = calc_clob_taker_fee_usd(0.81, 14.024692, rate=0.01, exponent=1.0)
        self.assertAlmostEqual(btc_fee, 0.021584, places=6)

        # Real NBA Pelicans fill: p=0.32, shares=18.03125 -> on-chain entry_fees_usdc = 0.196180
        nba_fee = calc_clob_taker_fee_usd(0.32, 18.03125, rate=0.05, exponent=1.0)
        self.assertAlmostEqual(nba_fee, 0.196180, places=6)

        # Default fallback (no explicit schedule, base_fee=1000 cap ignored) uses 0.01 * p * (1-p) * shares
        default_fee = calc_clob_taker_fee_usd(0.50, 20.0, rate=None, fee_rate_bps=1000)
        self.assertAlmostEqual(default_fee, 0.05, places=6)

    async def test_insufficient_balance_not_masked_as_fok_unfilled(self) -> None:
        """P1-4: 'not enough balance / allowance' must classify as CLOB_INSUFFICIENT_BALANCE and increment errors."""
        self.assertTrue(is_insufficient_balance_error("not enough balance / allowance"))
        self.assertFalse(is_fok_unfilled_error("not enough balance / allowance"))
        self.assertTrue(is_fok_unfilled_error("order couldn't be fully filled or killed"))

        # 1) Rejected via dict response
        client_resp = MagicMock()
        client_resp.create_order.return_value = {"signed": True}
        client_resp.post_order.return_value = {
            "success": False,
            "errorMsg": "not enough balance / allowance",
        }
        ex1 = _make_live_executor(client_resp)
        res1 = await ex1.place_order(token_id="tok_bal", side="SELL", price=0.50, size_usd=10.0, shares=20.0, order_type="FAK")
        self.assertFalse(res1.ok)
        self.assertEqual(res1.reason, "CLOB_INSUFFICIENT_BALANCE")
        self.assertEqual(res1.status, "ERROR")
        self.assertEqual(ex1.consecutive_errors, 1)

        # 2) Rejected via raised exception (PolyApiException)
        client_exc = MagicMock()
        client_exc.create_order.return_value = {"signed": True}
        client_exc.post_order.side_effect = RuntimeError("PolyApiException[status_code=400, error_message={'error': 'not enough balance / allowance'}]")
        ex2 = _make_live_executor(client_exc, max_consecutive_errors=2)
        res2a = await ex2.place_order(token_id="tok_bal", side="SELL", price=0.50, size_usd=10.0, shares=20.0, order_type="FAK")
        self.assertEqual(res2a.reason, "CLOB_INSUFFICIENT_BALANCE")
        self.assertEqual(ex2.consecutive_errors, 1)
        self.assertFalse(res2a.kill_switch_triggered)

        res2b = await ex2.place_order(token_id="tok_bal", side="SELL", price=0.50, size_usd=10.0, shares=20.0, order_type="FAK")
        self.assertEqual(res2b.reason, "CLOB_INSUFFICIENT_BALANCE")
        self.assertEqual(ex2.consecutive_errors, 2)
        self.assertTrue(res2b.kill_switch_triggered)

        # 3) Contrast: genuine FOK miss still returns SKIP_FOK_UNFILLED with 0 errors
        client_fok = MagicMock()
        client_fok.create_order.return_value = {"signed": True}
        client_fok.post_order.side_effect = RuntimeError("order couldn't be fully filled. FOK orders are fully filled or killed.")
        ex3 = _make_live_executor(client_fok)
        res3 = await ex3.place_order(token_id="tok_fok", side="BUY", price=0.50, size_usd=10.0, order_type="FOK")
        self.assertEqual(res3.reason, "SKIP_FOK_UNFILLED")
        self.assertEqual(ex3.consecutive_errors, 0)


class TestEndToEndLifecycleAccountingSellAndReconcile(unittest.IsolatedAsyncioTestCase):
    """End-to-end bot tests for P1-1 accounting, P1-4 dust + sell-retry, P0-2 pending_orders/shield, P1-2 reconcile."""

    async def test_live_fee_deduction_and_accounting_invariant_across_buy_sell_resolve(self) -> None:
        """P1-1: initial + realized_net == cash + open_cost + open_entry_fees holds exact across BUY/SELL/RESOLVE."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "acct.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
                reaction_delay_sec=0.0,
                max_days_to_resolution=30.0,
            )
            client = MagicMock()
            ex = _make_live_executor(client)
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")

                # 1) Live BUY #1: $12.00 notional + $0.30 sports fee -> cash = $387.70, open_cost = $12.00, open_entry_fees = $0.30
                ok1, cash1 = await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy1",
                    condition_id="0xc1",
                    market_question="Match 1",
                    token_id="tok1",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=12.0,
                    shares=24.0,
                    fee_usd=0.30,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                self.assertTrue(ok1)
                self.assertAlmostEqual(cash1, 387.70, places=6)
                inv1 = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-5)
                self.assertTrue(inv1["accounting_ok"], inv1)
                self.assertAlmostEqual(inv1["open_entry_fees_usd"], 0.30, places=6)

                # 2) Live BUY #2: $10.00 notional + $0.05 crypto fee -> cash = $377.65
                ok2, cash2 = await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy2",
                    condition_id="0xc2",
                    market_question="BTC Market",
                    token_id="tok2",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=10.0,
                    shares=20.0,
                    fee_usd=0.05,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                self.assertTrue(ok2)
                self.assertAlmostEqual(cash2, 377.65, places=6)
                inv2 = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-5)
                self.assertTrue(inv2["accounting_ok"], inv2)

                # 3) Live SELL on pos#1: gross=$14.40, exit fee=$0.24, net=$14.16 -> pnl = 14.16 - 12.00 - 0.30 = +1.86
                positions = await bot.db.get_open_positions(cfg.bot_id)
                pos1 = next(p for p in positions if p.token_id == "tok1")
                s_ok, s_pnl, cash3 = await bot.db.commit_sell(
                    bot_id=cfg.bot_id,
                    position_id=pos1.id,
                    source_wallet="0xwhale1",
                    tx_hash="0xsell1",
                    market_question="Match 1",
                    token_id="tok1",
                    outcome="Yes",
                    wallet_price=0.60,
                    sim_price=0.60,
                    slippage_pct=0.0,
                    shares_sold=24.0,
                    gross_proceeds_usd=14.40,
                    net_proceeds_usd=14.16,
                    fee_usd=0.24,
                    cost_basis_sold=12.0,
                    close_completely=True,
                    execution_status="live",
                )
                self.assertTrue(s_ok)
                self.assertAlmostEqual(s_pnl, 1.86, places=6)
                self.assertAlmostEqual(cash3, 391.81, places=6)
                inv3 = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-5)
                self.assertTrue(inv3["accounting_ok"], inv3)

                # 4) Live RESOLVE WIN on pos#2: payout=$20.00 -> pnl = 20.00 - 10.00 - 0.05 = +9.95
                pos2 = next(p for p in await bot.db.get_open_positions(cfg.bot_id) if p.token_id == "tok2")
                r_ok, payout, r_pnl, cash4 = await bot.db.commit_resolve(
                    bot_id=cfg.bot_id,
                    position=pos2,
                    settlement_price=1.0,
                    note="resolved_binary (WIN)",
                )
                self.assertTrue(r_ok)
                self.assertAlmostEqual(payout, 20.0, places=6)
                self.assertAlmostEqual(r_pnl, 9.95, places=6)
                self.assertAlmostEqual(cash4, 411.81, places=6)
                inv4 = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-5)
                self.assertTrue(inv4["accounting_ok"], inv4)
                self.assertAlmostEqual(inv4["realized_net_usd"], 11.81, places=6)
                self.assertAlmostEqual(inv4["open_cost_usd"], 0.0, places=6)
                self.assertAlmostEqual(inv4["open_entry_fees_usd"], 0.0, places=6)
            finally:
                await bot.db.close()

    async def test_sell_dust_residual_closure_and_sell_retry_queue(self) -> None:
        """P1-4: 15.8333 -> 15.83 (rem 0.0033 < 0.01) closes position; retryable SELL miss retries and succeeds."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "sell.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
                reaction_delay_sec=0.0,
                min_sell_shares=5.0,
                sell_retry_backoffs_sec=(0.01, 0.01),
                sell_retry_max_attempts=3,
            )
            ex = _make_live_executor(MagicMock())
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                w = TrackedWallet("0x934a375567da25fb5b8989b870d62087fd4ca684", "Richidd", True, 0)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet=w.address,
                    tx_hash="0xbuy_dust",
                    condition_id="0xcond_btc",
                    market_question="Will BTC hit $47k?",
                    token_id="tok_btc",
                    outcome="No",
                    wallet_price=0.72,
                    sim_price=0.72,
                    slippage_pct=0.0,
                    gross_usd=11.40,
                    shares=15.8333,
                    fee_usd=0.0319,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )

                class _FakeSellAPI:
                    async def get_user_positions(self, **_kwargs):
                        return ([], None)

                    async def get_orderbook(self, _tid: str):
                        return {
                            "bids": [{"price": "0.80", "size": "500"}],
                            "asks": [{"price": "0.81", "size": "500"}],
                            "min_order_size": "5",
                        }

                    async def get_market_fee_schedule(self, _cid: str):
                        return (0.01, 1.0)

                bot.api = _FakeSellAPI()  # type: ignore[assignment]

                # Attempt 1 -> SKIP_FOK_UNFILLED; Attempt 2 -> fills 15.83 shares (leaving 0.0033 dust!)
                call_count = 0

                async def _fake_place_order(**kwargs):
                    nonlocal call_count
                    call_count += 1
                    if call_count == 1:
                        return OrderResult(
                            ok=False,
                            mode="MICRO_LIVE",
                            dry_run=False,
                            status="UNFILLED",
                            token_id=kwargs["token_id"],
                            side="SELL",
                            reason="SKIP_FOK_UNFILLED",
                            error="zero_fill",
                        )
                    return OrderResult(
                        ok=True,
                        mode="MICRO_LIVE",
                        dry_run=False,
                        order_id="ord_sell_retry2",
                        status="FILLED",
                        token_id=kwargs["token_id"],
                        side="SELL",
                        fill_price=0.80,
                        filled_usd=round(15.83 * 0.80, 4),
                        shares=15.83,
                        fee_usd=calc_clob_taker_fee_usd(0.80, 15.83, rate=0.01),
                        signed=True,
                        reason="LIVE_ORDER_FILLED",
                        fee_source="clob_v2_formula",
                    )

                ex.place_order = _fake_place_order  # type: ignore[method-assign]

                await bot._execute_delayed_sell(
                    wallet=w,
                    tx_hash="0xsell_orig",
                    condition_id="0xcond_btc",
                    token_id="tok_btc",
                    outcome="No",
                    question="Will BTC hit $47k?",
                    wallet_price=0.80,
                    whale_sold_shares=100.0,
                )
                # Wait for scheduled retry task to finish
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(call_count, 2)
                # Position MUST be completely CLOSED (0.0033 dust did not stay OPEN!)
                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 0)
                self.assertEqual(await bot.db.get_whale_open_positions_count(cfg.bot_id, w.address), 0)
                # Accounting invariant exact after dust-closed live SELL!
                inv = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-4)
                self.assertTrue(inv["accounting_ok"], inv)
                # pending_orders recorded both attempts cleanly
                cur = await bot.db.conn.execute("SELECT status FROM pending_orders ORDER BY id")
                statuses = [r["status"] for r in await cur.fetchall()]
                self.assertEqual(statuses, ["CLOSED_UNFILLED", "COMMITTED"])
            finally:
                await bot.db.close()

    async def test_pending_orders_and_critical_alert_on_live_commit_failure(self) -> None:
        """P0-2: Live BUY fills on-chain but DB commit_buy returns False -> CRITICAL + COMMIT_FAILED + bot paused!"""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "crit.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
                reaction_delay_sec=0.0,
            )
            ex = _make_live_executor(MagicMock())

            async def _bal(**_kwargs):
                return 400.0

            async def _fill(**kwargs):
                return OrderResult(
                    ok=True,
                    mode="MICRO_LIVE",
                    dry_run=False,
                    order_id="ord_live_commit_fail",
                    status="FILLED",
                    token_id=kwargs["token_id"],
                    side="BUY",
                    fill_price=0.50,
                    filled_usd=12.0,
                    shares=24.0,
                    fee_usd=0.06,
                    signed=True,
                    reason="LIVE_ORDER_FILLED",
                )

            ex.get_usdc_balance = _bal  # type: ignore[method-assign]
            ex.place_order = _fill  # type: ignore[method-assign]

            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")

                class _FakeAPI:
                    async def get_orderbook(self, _tid: str):
                        return {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}

                    async def get_market_fee_schedule(self, _cid: str):
                        return (0.01, 1.0)

                bot.api = _FakeAPI()  # type: ignore[assignment]

                # Force commit_buy to fail (e.g. duplicate tx / DB error after on-chain fill)
                async def _fail_commit(**_kwargs):
                    return False, 400.0

                bot.db.commit_buy = _fail_commit  # type: ignore[method-assign]

                w = TrackedWallet("0x934a375567da25fb5b8989b870d62087fd4ca684", "Richidd", True, 0)
                with self.assertLogs("poly_copy", level="CRITICAL") as cm:
                    await bot._execute_delayed_buy(
                        wallet=w,
                        tx_hash="0xdup_live_fill",
                        condition_id="0xc_fail",
                        token_id="tok_fail",
                        outcome="Yes",
                        question="Commit Failure Test",
                        wallet_price=0.50,
                        whale_usdc=500.0,
                    )
                self.assertTrue(any("FAILED TO COMMIT TO DB" in m for m in cm.output))
                st = await bot.db.get_bot_state(cfg.bot_id)
                assert st is not None
                self.assertFalse(st.is_active)
                self.assertIn("live_buy_db_commit_failed", st.pause_reason or "")
                pending = await bot.db.get_pending_orders(cfg.bot_id, statuses=("COMMIT_FAILED",))
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["order_id"], "ord_live_commit_fail")
            finally:
                await bot.db.close()

    async def test_shutdown_waits_for_shielded_live_order(self) -> None:
        """P0-2: Graceful shutdown waits for in-progress shielded order+commit before closing DB."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "shield.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
            )
            ex = _make_live_executor(MagicMock())
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            finished = False

            async def _slow_order_commit() -> str:
                nonlocal finished
                await asyncio.sleep(0.08)
                finished = True
                return "done"

            parent = asyncio.create_task(bot._run_shielded_order(_slow_order_commit()))
            await asyncio.sleep(0.01)
            # Cancel parent (simulating loop cancel on SIGTERM) then call shutdown()
            parent.cancel()
            await bot.shutdown()
            self.assertTrue(finished, "shutdown() must wait for shielded live order to complete!")

    async def test_reconcile_onchain_state_clean_drift_ghost_and_autoredeem_catchup(self) -> None:
        """P1-2: Clean match -> OK; Cash drift > $1 -> pause; Ghost pos -> pause; AutoRedeem race -> catch-up OK."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "recon.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
                reconcile_cash_drift_min_usd=1.0,
                reconcile_cash_drift_pct=0.01,
                reconcile_dust_shares=0.01,
            )
            ex = _make_live_executor(MagicMock())
            ex.get_open_orders = lambda *_a, **_kw: asyncio.sleep(0, result=[])  # type: ignore[method-assign]
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy_rec_1",
                    condition_id="0xcond_open1",
                    market_question="Open Match 1",
                    token_id="tok_open1",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=12.0,
                    shares=24.0,
                    fee_usd=0.30,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                # DB cash is now 387.70, 1 OPEN position (tok_open1, 24 shares)
                state_bal = {"pusd": 387.70}
                state_pos: dict[str, list] = {
                    "rows": [
                        {
                            "token_id": "tok_open1",
                            "condition_id": "0xcond_open1",
                            "title": "Open Match 1",
                            "outcome": "Yes",
                            "current_size": 24.0,
                            "current_value": 12.0,
                            "status": "OPEN",
                            "redeemable": False,
                        },
                        # Losing redeemable ticket ($0 value) must be ignored cleanly!
                        {
                            "token_id": "tok_old_loss",
                            "condition_id": "0xcond_loss",
                            "title": "Old Losing Ticket",
                            "outcome": "Yes",
                            "current_size": 100.0,
                            "current_value": 0.0,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        },
                    ]
                }

                async def _get_bal(**_kwargs):
                    return state_bal["pusd"]

                ex.get_usdc_balance = _get_bal  # type: ignore[method-assign]

                class _FakeReconAPI:
                    clob_resolved = False

                    async def get_user_positions(self, **_kwargs):
                        return (list(state_pos["rows"]), None)

                    async def get_clob_market(self, cid: str):
                        if self.clob_resolved and cid == "0xcond_open1":
                            return {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_open1", "outcome": "Yes", "winner": True},
                                    {"token_id": "tok_open1_no", "outcome": "No", "winner": False},
                                ],
                            }
                        return {"closed": False, "tokens": []}

                    async def get_market_by_condition(self, _cid: str, include_closed: bool = True):
                        return None

                fake_api = _FakeReconAPI()
                bot.api = fake_api  # type: ignore[assignment]

                # 1) Clean match -> ok=True, bot stays active
                r_ok = await bot.reconcile_onchain_state()
                self.assertTrue(r_ok["ok"], r_ok)
                self.assertAlmostEqual(r_ok["cash_drift_usd"], 0.0, places=4)
                self.assertEqual(r_ok["onchain_open_count"], 1)
                self.assertEqual(r_ok["db_open_count"], 1)
                self.assertTrue(r_ok["accounting"]["accounting_ok"])
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)  # type: ignore[union-attr]

                # 2) Cash drift > max($1.00, 1% of $400 = $4.00) -> CRITICAL + kill_switch: reconcile_drift
                state_bal["pusd"] = 380.00  # -$7.70 drift
                with self.assertLogs("poly_copy", level="CRITICAL"):
                    r_drift = await bot.reconcile_onchain_state()
                self.assertFalse(r_drift["ok"])
                st_drift = await bot.db.get_bot_state(cfg.bot_id)
                assert st_drift is not None
                self.assertFalse(st_drift.is_active)
                self.assertIn("reconcile_drift", st_drift.pause_reason or "")

                # Re-activate and restore balance, then inject a GHOST on-chain position
                await bot.db.set_bot_active(cfg.bot_id, True, None)
                state_bal["pusd"] = 387.70
                state_pos["rows"].append(
                    {
                        "token_id": "tok_ghost_99",
                        "condition_id": "0xcond_ghost",
                        "title": "Ghost Unrecorded Market",
                        "outcome": "Yes",
                        "current_size": 15.0,
                        "current_value": 7.50,
                        "status": "OPEN",
                        "redeemable": False,
                    }
                )
                with self.assertLogs("poly_copy", level="CRITICAL"):
                    r_ghost = await bot.reconcile_onchain_state()
                self.assertFalse(r_ghost["ok"])
                self.assertEqual(len(r_ghost["ghost_positions"]), 1)
                st_ghost = await bot.db.get_bot_state(cfg.bot_id)
                assert st_ghost is not None
                self.assertFalse(st_ghost.is_active)
                self.assertIn("ghost_positions=1", st_ghost.pause_reason or "")

                # 4) AutoRedeem catch-up: market resolves & auto-redeems (+$24 pUSD, token disappears from OPEN)
                # right before resolution_loop runs -> reconcile runs check_resolutions_once and stays OK!
                await bot.db.set_bot_active(cfg.bot_id, True, None)
                state_pos["rows"] = []
                state_bal["pusd"] = 387.70 + 24.00  # 411.70
                fake_api.clob_resolved = True
                r_catchup = await bot.reconcile_onchain_state()
                self.assertTrue(r_catchup["ok"], r_catchup)
                self.assertEqual(r_catchup["db_open_count"], 0)
                self.assertAlmostEqual(r_catchup["cash_drift_usd"], 0.0, places=4)
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)  # type: ignore[union-attr]
            finally:
                await bot.db.close()

    async def test_autoredeem_before_clob_gamma_closed_resolves_via_data_api_redeem_no_kill_switch(self) -> None:
        """Exact Osasuna (+$13.00) & Suns (+$22.693878) race: on-chain REDEEM precedes CLOB/Gamma closed=true."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "redeem_race.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=332.789245,
                reconcile_cash_drift_min_usd=1.0,
                reconcile_cash_drift_pct=0.01,
                reconcile_dust_shares=0.01,
            )
            ex = _make_live_executor(MagicMock())
            ex.get_open_orders = lambda *_a, **_kw: asyncio.sleep(0, result=[])  # type: ignore[method-assign]
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 332.789245, "2026-12-16")
                # Buy 1: Osasuna (13.0 shares @ 0.44 = $5.72 + $0.16016 fee)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                    tx_hash="0xbuy_osasuna",
                    condition_id="0x02f7f6eeeb84a51ac8de9c6645fc75343a000300000000000000000000000200",
                    market_question="Will CA Osasuna win on 2026-12-16?",
                    token_id="tok_osasuna_no",
                    outcome="No",
                    wallet_price=0.43,
                    sim_price=0.44,
                    slippage_pct=0.0,
                    gross_usd=5.72,
                    shares=13.0,
                    fee_usd=0.16016,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                # Buy 2: Suns vs. Pistons (22.6939 shares @ 0.49 = $11.12 + $0.28356 fee)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                    tx_hash="0xbuy_suns",
                    condition_id="0x83ae496d380a4c95f0aad515e3a5090b32a462e726c251fa62ada48bd3c18152",
                    market_question="Suns vs. Pistons: O/U 215.5",
                    token_id="tok_suns_over",
                    outcome="Over",
                    wallet_price=0.49,
                    sim_price=0.49,
                    slippage_pct=0.0,
                    gross_usd=11.12,
                    shares=22.6939,
                    fee_usd=0.28356,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                # Buy 3: Heat vs. Grizzlies (remains OPEN on-chain)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0x934a375567da25fb5b8989b870d62087fd4ca684",
                    tx_hash="0xbuy_heat",
                    condition_id="0xa8da8addd1d2564e9922daeeef0da78a354cecc7cd03822fedf2679fe12b58cc",
                    market_question="Heat vs. Grizzlies",
                    token_id="tok_heat",
                    outcome="Heat",
                    wallet_price=0.55,
                    sim_price=0.55,
                    slippage_pct=0.0,
                    gross_usd=8.69,
                    shares=15.8,
                    fee_usd=0.195525,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                st_before = await bot.db.get_bot_state(cfg.bot_id)
                assert st_before is not None
                # DB cash = 332.789245 - (5.72+0.16016) - (11.12+0.28356) - (8.69+0.195525) = 306.62
                self.assertAlmostEqual(st_before.cash_usd, 306.62, places=6)

                # On-chain AutoRedeem already paid +$13.00 (Osasuna) and +$22.693878 (Suns) into pUSD!
                redeem_ts = int(datetime.now(timezone.utc).timestamp()) + 10
                state_bal = {"pusd": round(st_before.cash_usd + 13.0 + 22.693878, 6)}

                async def _get_bal(**_kwargs):
                    return state_bal["pusd"]

                ex.get_usdc_balance = _get_bal  # type: ignore[method-assign]

                class _LaggingClobGammaAPI:
                    async def get_user_positions(self, **_kwargs):
                        # Only Heat remains active; Osasuna & Suns already vanished post-AutoRedeem
                        return (
                            [
                                {
                                    "token_id": "tok_heat",
                                    "condition_id": "0xa8da8addd1d2564e9922daeeef0da78a354cecc7cd03822fedf2679fe12b58cc",
                                    "title": "Heat vs. Grizzlies",
                                    "outcome": "Heat",
                                    "current_size": 15.8,
                                    "current_value": 7.82,
                                    "status": "OPEN",
                                    "redeemable": False,
                                }
                            ],
                            None,
                        )

                    async def get_clob_market(self, _cid: str):
                        # CLOB still lagging: closed=False!
                        return {"closed": False, "tokens": []}

                    async def get_market_by_condition(self, _cid: str, include_closed: bool = True):
                        # Gamma also lagging: returns None / not closed yet!
                        return None

                    async def get_user_activity(self, **_kwargs):
                        return (
                            [
                                {
                                    "type": "REDEEM",
                                    "condition_id": "0x02f7f6eeeb84a51ac8de9c6645fc75343a000300000000000000000000000200",
                                    "token_id": "tok_osasuna_no",
                                    "outcome": "No",
                                    "size": 13.0,
                                    "usdc_size": 13.0,
                                    "timestamp": redeem_ts,
                                    "transaction_hash": "0x0c4ba2c83d51ff1a88b6e7029c9c590929c6e4d68c2df0b768fad447ca705e41",
                                },
                                {
                                    "type": "REDEEM",
                                    "condition_id": "0x83ae496d380a4c95f0aad515e3a5090b32a462e726c251fa62ada48bd3c18152",
                                    "token_id": "tok_suns_over",
                                    "outcome": "Over",
                                    "size": 22.693878,
                                    "usdc_size": 22.693878,
                                    "timestamp": redeem_ts + 5,
                                    "transaction_hash": "0x106ca7491debe3ffa575e37a466e9f64cbf5cbc02af71d556235cfeeef625039",
                                },
                                # Stale historical REDEEM on Heat (before opened_at) must be ignored!
                                {
                                    "type": "REDEEM",
                                    "condition_id": "0xa8da8addd1d2564e9922daeeef0da78a354cecc7cd03822fedf2679fe12b58cc",
                                    "token_id": "tok_heat",
                                    "size": 15.8,
                                    "usdc_size": 15.8,
                                    "timestamp": redeem_ts - 86400,
                                    "transaction_hash": "0xold_redeem",
                                },
                            ],
                            None,
                        )

                bot.api = _LaggingClobGammaAPI()  # type: ignore[assignment]

                res = await bot.reconcile_onchain_state()
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["redeem_resolved_count"], 2)
                self.assertAlmostEqual(res["cash_drift_usd"], 0.0, places=5)
                self.assertEqual(res["db_open_count"], 1)
                self.assertEqual(res["onchain_open_count"], 1)
                self.assertTrue(res["accounting"]["accounting_ok"], res["accounting"])
                self.assertAlmostEqual(res["accounting"]["diff_usd"], 0.0, places=5)

                st_after = await bot.db.get_bot_state(cfg.bot_id)
                assert st_after is not None
                self.assertTrue(st_after.is_active)
                self.assertIsNone(st_after.pause_reason)
                self.assertAlmostEqual(st_after.cash_usd, state_bal["pusd"], places=6)

                cur = await bot.db.conn.execute(
                    "SELECT token_id, size_usd, pnl_usd, note FROM trades_log WHERE action='RESOLVE' ORDER BY id"
                )
                rows = [dict(r) for r in await cur.fetchall()]
                self.assertEqual(len(rows), 2)
                by_tok = {r["token_id"]: r for r in rows}
                self.assertAlmostEqual(by_tok["tok_osasuna_no"]["size_usd"], 13.0, places=6)
                self.assertAlmostEqual(by_tok["tok_osasuna_no"]["pnl_usd"], 13.0 - 5.72 - 0.16016, places=6)
                self.assertIn("source=data_api_redeem", by_tok["tok_osasuna_no"]["note"])
                self.assertAlmostEqual(by_tok["tok_suns_over"]["size_usd"], 22.693878, places=6)
                self.assertAlmostEqual(
                    by_tok["tok_suns_over"]["pnl_usd"], 22.693878 - 11.12 - 0.28356, places=6
                )
            finally:
                await bot.db.close()

    async def test_onchain_redeem_loss_void_and_resolution_loop_fallback(self) -> None:
        """LOSS REDEEM (usdc_size=0 via asset field) & condition-only 50/50 VOID close cleanly via check_resolutions_once."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "redeem_loss_void.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
            )
            ex = _make_live_executor(MagicMock())
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy_loss_red",
                    condition_id="0xcond_loss_red",
                    market_question="Losing Redeemed Market",
                    token_id="tok_loss_red",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=10.0,
                    shares=20.0,
                    fee_usd=0.25,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy_void_red",
                    condition_id="0xcond_void_red",
                    market_question="Void 50/50 Market",
                    token_id="tok_void_red",
                    outcome="No",
                    wallet_price=0.40,
                    sim_price=0.40,
                    slippage_pct=0.0,
                    gross_usd=8.0,
                    shares=20.0,
                    fee_usd=0.20,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                redeem_ts = int(datetime.now(timezone.utc).timestamp()) + 10

                class _RedeemFallbackAPI:
                    async def get_clob_market(self, _cid: str):
                        return {"closed": False, "tokens": []}

                    async def get_market_by_condition(self, _cid: str, include_closed: bool = True):
                        return None

                    async def get_user_positions(self, **_kwargs):
                        return ([], None)

                    async def get_user_activity(self, **_kwargs):
                        return (
                            [
                                {
                                    "type": "REDEEM",
                                    "conditionId": "0xcond_loss_red",
                                    "asset": "tok_loss_red",
                                    "size": 20.0,
                                    "usdcSize": 0.0,
                                    "timestamp": redeem_ts,
                                    "transactionHash": "0xtx_loss_0",
                                },
                                {
                                    "type": "REDEEM",
                                    "condition_id": "0xcond_void_red",
                                    "token_id": "",
                                    "size": 20.0,
                                    "usdc_size": 10.0,
                                    "timestamp": redeem_ts + 2,
                                    "transaction_hash": "0xtx_void_50",
                                },
                            ],
                            None,
                        )

                bot.api = _RedeemFallbackAPI()  # type: ignore[assignment]
                resolved_n = await bot.check_resolutions_once(check_onchain_redeems=True)
                self.assertEqual(resolved_n, 2)
                self.assertEqual(len(await bot.db.get_open_positions(cfg.bot_id)), 0)

                inv = await bot.db.check_accounting_invariant(cfg.bot_id, tolerance=1e-5)
                self.assertTrue(inv["accounting_ok"], inv)
                # Cash: 400 - 10.25 - 8.20 + 0.0 (loss) + 10.0 (void) = 391.55
                self.assertAlmostEqual(inv["cash_usd"], 391.55, places=6)
                self.assertAlmostEqual(inv["realized_net_usd"], -10.25 + (10.0 - 8.20), places=6)
            finally:
                await bot.db.close()

    async def test_positive_drift_without_redeem_still_triggers_kill_switch_and_unredeemed_open_safe(self) -> None:
        """Manual SELL / anomalous payout STILL trips kill-switch; unredeemed REDEEMABLE still OPEN in DB is safe."""
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "redeem_guards.db"),
                execution_mode="MICRO_LIVE",
                sizing_mode="percent",
                initial_balance_usd=400.0,
                reconcile_cash_drift_min_usd=1.0,
                reconcile_cash_drift_pct=0.01,
            )
            ex = _make_live_executor(MagicMock())
            ex.get_open_orders = lambda *_a, **_kw: asyncio.sleep(0, result=[])  # type: ignore[method-assign]
            bot = PolyCopyBot(cfg, executor=ex)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0xwhale1",
                    tx_hash="0xbuy_guard1",
                    condition_id="0xcond_guard1",
                    market_question="Guard Test Market",
                    token_id="tok_guard1",
                    outcome="Yes",
                    wallet_price=0.50,
                    sim_price=0.50,
                    slippage_pct=0.0,
                    gross_usd=10.0,
                    shares=20.0,
                    fee_usd=0.20,
                    execution_status="live",
                    deduct_fee_from_cash=True,
                )
                # DB cash = 389.80
                redeem_ts = int(datetime.now(timezone.utc).timestamp()) + 10
                state_bal = {"pusd": 389.80}
                state_pos: dict[str, list] = {
                    "rows": [
                        # Case 1: Market flipped REDEEMABLE ($20 value) before AutoRedeem & before CLOB closed=True
                        {
                            "token_id": "tok_guard1",
                            "condition_id": "0xcond_guard1",
                            "title": "Guard Test Market",
                            "outcome": "Yes",
                            "current_size": 20.0,
                            "current_value": 20.0,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        }
                    ]
                }
                state_act: dict[str, list] = {"rows": []}

                async def _get_bal(**_kwargs):
                    return state_bal["pusd"]

                ex.get_usdc_balance = _get_bal  # type: ignore[method-assign]

                class _GuardAPI:
                    async def get_user_positions(self, **_kwargs):
                        return (list(state_pos["rows"]), None)

                    async def get_clob_market(self, _cid: str):
                        return {"closed": False, "tokens": []}

                    async def get_market_by_condition(self, _cid: str, include_closed: bool = True):
                        return None

                    async def get_user_activity(self, **_kwargs):
                        return (list(state_act["rows"]), None)

                bot.api = _GuardAPI()  # type: ignore[assignment]

                # 1) Unredeemed REDEEMABLE still OPEN in DB -> neither pUSD nor DB_cash credited yet -> drift=$0, OK!
                r_unred = await bot.reconcile_onchain_state()
                self.assertTrue(r_unred["ok"], r_unred)
                self.assertAlmostEqual(r_unred["cash_drift_usd"], 0.0, places=5)
                self.assertEqual(r_unred["redeemable_usd"], 0.0)
                self.assertTrue((await bot.db.get_bot_state(cfg.bot_id)).is_active)  # type: ignore[union-attr]

                # 2) Positive cash drift from manual SELL (type=TRADE, NOT REDEEM) -> MUST still trigger kill-switch!
                state_pos["rows"] = []
                state_bal["pusd"] = 389.80 + 15.0
                state_act["rows"] = [
                    {
                        "type": "TRADE",
                        "side": "SELL",
                        "condition_id": "0xcond_guard1",
                        "token_id": "tok_guard1",
                        "size": 20.0,
                        "usdc_size": 15.0,
                        "timestamp": redeem_ts,
                    }
                ]
                with self.assertLogs("poly_copy", level="CRITICAL"):
                    r_sell_drift = await bot.reconcile_onchain_state()
                self.assertFalse(r_sell_drift["ok"])
                self.assertEqual(r_sell_drift["redeem_resolved_count"], 0)
                st_sell = await bot.db.get_bot_state(cfg.bot_id)
                assert st_sell is not None
                self.assertFalse(st_sell.is_active)
                self.assertIn("reconcile_drift", st_sell.pause_reason or "")

                # 3) Anomalous REDEEM payout way above DB shares (e.g. $50 for 20 shares) -> rejected, trips kill-switch!
                await bot.db.set_bot_active(cfg.bot_id, True, None)
                state_bal["pusd"] = 389.80 + 50.0
                state_act["rows"] = [
                    {
                        "type": "REDEEM",
                        "condition_id": "0xcond_guard1",
                        "token_id": "tok_guard1",
                        "size": 50.0,
                        "usdc_size": 50.0,
                        "timestamp": redeem_ts,
                        "transaction_hash": "0xanomalous_redeem",
                    }
                ]
                with self.assertLogs("poly_copy", level="WARNING"):
                    r_anom = await bot.reconcile_onchain_state()
                self.assertFalse(r_anom["ok"])
                self.assertEqual(r_anom["redeem_resolved_count"], 0)
                self.assertFalse((await bot.db.get_bot_state(cfg.bot_id)).is_active)  # type: ignore[union-attr]

                # Direct sanity check on helper
                pos_open = (await bot.db.get_open_positions(cfg.bot_id))[0]
                ok_m, _, _, reason_m = match_onchain_redeem_for_position(pos_open, state_act["rows"])
                self.assertFalse(ok_m)
                self.assertIn("redeem_payout_exceeds_shares", reason_m)
            finally:
                await bot.db.close()


if __name__ == "__main__":
    unittest.main()
