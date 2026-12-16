"""Quant audit 2026-12-16 (#1, #3, #7): ignore_whale_sells hold-to-resolve, [0.40, 0.65] corridor,
and real Gamma V2/V3 fee parity in Paper simulation."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import BotConfig, WalletConfig, load_config
from src.orderbook import schedule_fee_per_share, simulate_buy_from_book, simulate_sell_from_book

W_LIMOUSIN = "0x32bb3f0f842da76d3c3bba7d6d76376334733c1a"
W_RICHIDD = "0x934a375567da25fb5b8989b870d62087fd4ca684"
W_LUCKY = "0x52d93dcf81444f793dda7fedc370f7a35101fb1a"


async def _actions(bot, action: str) -> list[dict]:
    cur = await bot.db._conn.execute(  # type: ignore[union-attr]
        "SELECT * FROM trades_log WHERE action = ? ORDER BY id", (action,)
    )
    cols = [d[0] for d in cur.description]
    rows = await cur.fetchall()
    return [dict(zip(cols, r)) for r in rows]


class TestIgnoreWhaleSellsConfig(unittest.TestCase):
    def test_parse_per_wallet_and_global_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "config.json"
            p.write_text(
                json.dumps(
                    {
                        "tracked_wallets": [
                            {"address": W_LIMOUSIN, "label": "Limousin", "is_active": True, "ignore_whale_sells": True},
                            {"address": W_RICHIDD, "label": "Richidd", "is_active": True, "ignore_whale_sells": "false"},
                            {"address": W_LUCKY, "label": "LuckyLoo", "is_active": False},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            os.environ.pop("IGNORE_WHALE_SELLS", None)
            os.environ.pop("TRACKED_WALLETS", None)
            cfg = load_config(str(p))
            self.assertFalse(cfg.ignore_whale_sells)
            self.assertTrue(cfg.wallet_ignores_sells(W_LIMOUSIN))
            self.assertTrue(cfg.wallet_ignores_sells(W_LIMOUSIN.upper().replace("0X", "0x")))
            self.assertFalse(cfg.wallet_ignores_sells(W_RICHIDD))  # string "false" must be False
            self.assertFalse(cfg.wallet_ignores_sells(W_LUCKY))  # missing -> global default False
            self.assertFalse(cfg.wallet_ignores_sells("0x" + "1" * 40))  # unknown wallet

            # Global default True is inherited only by wallets without an explicit flag
            raw = json.loads(p.read_text(encoding="utf-8"))
            raw["ignore_whale_sells"] = True
            p.write_text(json.dumps(raw), encoding="utf-8")
            cfg2 = load_config(str(p))
            self.assertTrue(cfg2.wallet_ignores_sells(W_LUCKY))
            self.assertFalse(cfg2.wallet_ignores_sells(W_RICHIDD))


class TestIgnoreWhaleSellsHoldToResolve(unittest.IsolatedAsyncioTestCase):
    async def test_sell_signal_is_skipped_position_stays_open_and_resolve_closes_it(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(tmpdir) / "live_copy.db"),
                reaction_delay_sec=0.0,
                tracked_wallets=[
                    WalletConfig(address=W_LIMOUSIN, label="Limousin", is_active=True, ignore_whale_sells=True),
                    WalletConfig(address=W_RICHIDD, label="Richidd", is_active=True, ignore_whale_sells=False),
                ],
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                await bot.db.sync_tracked_wallets(cfg.tracked_wallets, now_ts=1797400000)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id, source_wallet=W_LIMOUSIN, tx_hash="0xbuy_lim",
                    condition_id="0xcond_lim", market_question="Jets vs. Blues: O/U 5.5",
                    token_id="tok_under", outcome="Under",
                    wallet_price=0.42, sim_price=0.43, slippage_pct=2.4,
                    gross_usd=11.24, shares=25.0, fee_usd=0.32,
                )

                class _FakeAPI:
                    def __init__(self) -> None:
                        self.book_calls = 0
                        self.position_calls = 0

                    async def get_orderbook(self, _tid: str):
                        self.book_calls += 1
                        return {"asks": [{"price": "0.60", "size": "500"}], "bids": [{"price": "0.58", "size": "500"}]}

                    async def get_user_positions(self, **_kw):
                        self.position_calls += 1
                        return ([], None)

                    async def get_clob_market(self, condition_id: str):
                        if condition_id == "0xcond_lim":
                            return {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_over", "outcome": "Over", "price": 0, "winner": False},
                                    {"token_id": "tok_under", "outcome": "Under", "price": 1, "winner": True},
                                ],
                            }
                        return None

                    async def get_market_by_condition(self, *_a, **_kw):
                        return None

                fake = _FakeAPI()
                bot.api = fake  # type: ignore[assignment]
                wallet = TrackedWallet(W_LIMOUSIN, "Limousin", True, 0)

                await bot._handle_whale_sell(
                    wallet,
                    {
                        "transaction_hash": "0xwhale_sell_1",
                        "condition_id": "0xcond_lim",
                        "token_id": "tok_under",
                        "outcome": "Under",
                        "title": "Jets vs. Blues: O/U 5.5",
                        "price": 0.58,
                        "size": 400.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # No SELL machinery touched at all
                self.assertEqual(fake.book_calls, 0)
                self.assertEqual(fake.position_calls, 0)
                self.assertEqual(await _actions(bot, "SELL"), [])
                holds = await _actions(bot, "SKIP_HOLD_TO_RESOLVE")
                self.assertEqual(len(holds), 1)
                self.assertIn("Limousin", holds[0]["note"])
                self.assertEqual(holds[0]["market_question"], "Jets vs. Blues: O/U 5.5")
                self.assertEqual(holds[0]["tx_hash"], "0xwhale_sell_1")

                open_pos = await bot.db.get_open_positions(cfg.bot_id)
                self.assertEqual(len(open_pos), 1)
                self.assertAlmostEqual(open_pos[0].shares, 25.0, places=6)

                # Duplicate whale tx is deduplicated (tx_hash already logged)
                self.assertTrue(await bot.db.tx_exists("0xwhale_sell_1"))

                # Official RESOLVE still closes the held position normally
                resolved = await bot.check_resolutions_once()
                self.assertEqual(resolved, 1)
                self.assertEqual(await bot.db.get_open_positions(cfg.bot_id), [])
                res = await _actions(bot, "RESOLVE")
                self.assertEqual(len(res), 1)
                self.assertAlmostEqual(res[0]["pnl_usd"], 25.0 - 11.24, places=4)
            finally:
                await bot.db.close()

    async def test_wallet_without_flag_still_copies_sell(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                reaction_delay_sec=0.0,
                tracked_wallets=[
                    WalletConfig(address=W_LIMOUSIN, label="Limousin", is_active=True, ignore_whale_sells=True),
                    WalletConfig(address=W_RICHIDD, label="Richidd", is_active=True),
                ],
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-16")
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id, source_wallet=W_RICHIDD, tx_hash="0xbuy_r",
                    condition_id="0xcond_r", market_question="G2 vs THE ONE",
                    token_id="tok_g2", outcome="G2",
                    wallet_price=0.50, sim_price=0.50, slippage_pct=0.0,
                    gross_usd=60.0, shares=118.5, fee_usd=0.75,
                )

                class _FakeAPI:
                    async def get_orderbook(self, _tid: str):
                        return {"asks": [{"price": "0.62", "size": "500"}], "bids": [{"price": "0.60", "size": "500"}]}

                    async def get_user_positions(self, **_kw):
                        return ([], None)

                bot.api = _FakeAPI()  # type: ignore[assignment]
                await bot._handle_whale_sell(
                    TrackedWallet(W_RICHIDD, "Richidd", True, 0),
                    {"transaction_hash": "0xsell_r", "condition_id": "0xcond_r", "token_id": "tok_g2",
                     "outcome": "G2", "title": "G2 vs THE ONE", "price": 0.60, "size": 2000.0},
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual(len(await _actions(bot, "SELL")), 1)
                self.assertEqual(await _actions(bot, "SKIP_HOLD_TO_RESOLVE"), [])
                self.assertEqual(await bot.db.get_open_positions(cfg.bot_id), [])
            finally:
                await bot.db.close()

    async def test_hot_reload_toggles_flag_without_restart(self) -> None:
        from bot_poly_copy import PolyCopyBot

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            base = {"tracked_wallets": [{"address": W_RICHIDD, "label": "Richidd", "is_active": True}]}
            cfg_path.write_text(json.dumps(base), encoding="utf-8")
            os.environ.pop("TRACKED_WALLETS", None)
            cfg = load_config(str(cfg_path))
            cfg.db_path = str(Path(tmpdir) / "t.db")
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-16")
                await bot.db.sync_tracked_wallets(cfg.tracked_wallets, now_ts=1797400000)
                await bot._maybe_hot_sync_wallets_from_config()
                self.assertFalse(bot._wallet_ignores_sells(W_RICHIDD))
                base["tracked_wallets"][0]["ignore_whale_sells"] = True
                cfg_path.write_text(json.dumps(base), encoding="utf-8")
                st = cfg_path.stat()
                os.utime(cfg_path, (st.st_atime, st.st_mtime + 5))
                await bot._maybe_hot_sync_wallets_from_config()
                self.assertTrue(bot._wallet_ignores_sells(W_RICHIDD))
            finally:
                await bot.db.close()


class TestCorridorAndPaperFees(unittest.IsolatedAsyncioTestCase):
    def test_exec_corridor_040_065(self) -> None:
        def run(ask: str, wallet_price: float):
            return simulate_buy_from_book(
                {"asks": [{"price": ask, "size": "1000"}], "bids": [{"price": f"{float(ask) - 0.01:.2f}", "size": "1000"}]},
                order_usd=12.0, wallet_price=wallet_price, fee_rate=0.0125,
                max_slippage_pct=4.0, max_slippage_abs=0.03,
                min_exec_price=0.40, max_exec_price=0.65,
                max_negative_slippage_pct=0.25, max_relative_spread_pct=0.08,
            )

        self.assertEqual(run("0.39", 0.40).skip_action, "SKIP_PRICE_LOW")
        self.assertEqual(run("0.66", 0.65).skip_action, "SKIP_PRICE_HIGH")
        ok = run("0.50", 0.50)
        self.assertTrue(ok.ok)
        self.assertAlmostEqual(ok.vwap_price, 0.50, places=6)

    async def test_whale_price_filter_blocks_outside_corridor_without_book_call(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(tmpdir) / "c.db"),
                reaction_delay_sec=0.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                max_days_to_resolution=2.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 400.0, "2026-12-16")
                end_soon = (datetime.now(timezone.utc) + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

                class _FakeAPI:
                    def __init__(self) -> None:
                        self.book_calls = 0

                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, _tid: str):
                        self.book_calls += 1
                        return {"asks": [{"price": "0.50", "size": "500"}], "bids": [{"price": "0.49", "size": "500"}]}

                fake = _FakeAPI()
                bot.api = fake  # type: ignore[assignment]
                w = TrackedWallet(W_LIMOUSIN, "Limousin", True, 0)
                for tx, price in (("0xlow", 0.35), ("0xhigh", 0.72)):
                    await bot._handle_whale_buy(
                        w,
                        {"transaction_hash": tx, "condition_id": f"0xc_{tx}", "token_id": f"t_{tx}",
                         "outcome": "Yes", "title": f"Mkt {tx}", "price": price, "usdc_size": 900.0},
                    )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual(fake.book_calls, 0)
                self.assertEqual(len(await _actions(bot, "SKIP_PRICE_LOW")), 1)
                self.assertEqual(len(await _actions(bot, "SKIP_PRICE_HIGH")), 1)
                self.assertEqual(await _actions(bot, "BUY"), [])
            finally:
                await bot.db.close()

    def test_v2_v3_fee_formulas_in_simulation(self) -> None:
        book = {"asks": [{"price": "0.50", "size": "1000"}], "bids": [{"price": "0.49", "size": "1000"}]}
        # Sports V3 (rate 0.05) at p=0.50: fee per share 0.0125, 2.5% of notional
        sim = simulate_buy_from_book(book, 100.0, 0.50, 0.0125, 4.0, 0.03, fee_schedule_rate=0.05)
        self.assertTrue(sim.ok)
        self.assertAlmostEqual(sim.fee_usd, 0.05 * 0.5 * 0.5 * sim.shares, places=9)
        self.assertAlmostEqual(sim.fee_usd + sim.net_usd, 100.0, places=9)
        self.assertAlmostEqual(sim.fee_usd, 100.0 * 0.025 / 1.025, places=9)
        # Crypto/weather V2 (rate 0.01) -> 5x cheaper than V3 at the same price
        sim_c = simulate_buy_from_book(book, 100.0, 0.50, 0.0125, 4.0, 0.03, fee_schedule_rate=0.01)
        self.assertAlmostEqual(sim_c.fee_usd, 0.01 * 0.25 * sim_c.shares, places=9)
        self.assertLess(sim_c.fee_usd, sim.fee_usd / 4.5)
        # Legacy flat fee remains the default when no schedule is supplied
        sim_flat = simulate_buy_from_book(book, 100.0, 0.50, 0.0125, 4.0, 0.03)
        self.assertAlmostEqual(sim_flat.fee_usd, 1.25, places=9)
        # SELL: fee = rate * p * (1 - p) * shares_sold
        sell = simulate_sell_from_book(book, 100.0, 0.49, 0.0125, fee_schedule_rate=0.05)
        self.assertAlmostEqual(sell.fee_usd, 0.05 * 0.49 * 0.51 * 100.0, places=9)
        self.assertAlmostEqual(schedule_fee_per_share(0.25, 0.05), 0.05 * 0.25 * 0.75, places=12)

    async def test_paper_buy_uses_gamma_fee_schedule(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim.db"),
                reaction_delay_sec=0.0,
                trade_size_usd=60.0,
                min_whale_price=0.20,
                max_whale_price=0.82,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            self.assertIsNone(bot.executor)  # pure PAPER
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-16")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

                class _FakeAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_market_fee_schedule(self, _cid: str):
                        return 0.05, 1.0

                    async def get_orderbook(self, _tid: str):
                        return {"asks": [{"price": "0.50", "size": "1000"}], "bids": [{"price": "0.49", "size": "1000"}]}

                bot.api = _FakeAPI()  # type: ignore[assignment]
                await bot._handle_whale_buy(
                    TrackedWallet(W_LIMOUSIN, "Limousin", True, 0),
                    {"transaction_hash": "0xpaperfee", "condition_id": "0xc_pf", "token_id": "t_pf",
                     "outcome": "Under", "title": "Warriors vs. Pacers: O/U 230.5", "price": 0.50, "usdc_size": 900.0},
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                buys = await _actions(bot, "BUY")
                self.assertEqual(len(buys), 1)
                b = buys[0]
                self.assertAlmostEqual(b["fee_usd"], 0.05 * 0.5 * 0.5 * b["shares"], places=6)
                self.assertGreater(b["fee_usd"] / b["size_usd"], 0.0240)  # ~2.44% vs legacy flat 1.25%
                self.assertIn("fee_src=gamma_v2v3(rate=0.05)", b["note"])
            finally:
                await bot.db.close()


if __name__ == "__main__":
    unittest.main()
