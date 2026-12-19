from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from src.config import BotConfig
from src.db import SimDatabase
from src.orderbook import (
    calc_max_buy_price,
    get_best_ask,
    get_best_bid,
    simulate_buy_from_book,
    simulate_sell_from_book,
)
from datetime import datetime, timedelta, timezone
from src.polymarket_api import PolymarketClient, evaluate_market_horizon, parse_market_resolution, resolve_position_from_sources
from src.telegram_bot import (
    TelegramNotifier,
    calc_win_potential,
    fmt_signed_pct,
    fmt_signed_usd,
)


class TestOrderbook(unittest.TestCase):
    def test_clob_reverse_ordering_and_multilevel_buy_vwap(self) -> None:
        # Mirrors real Polymarket CLOB ordering: asks descending, bids ascending
        book = {
            "asks": [
                {"price": "0.99", "size": "1000"},
                {"price": "0.52", "size": "100"},  # $52 capacity
                {"price": "0.50", "size": "60"},   # $30 capacity
            ],
            "bids": [
                {"price": "0.01", "size": "1000"},
                {"price": "0.48", "size": "50"},
                {"price": "0.49", "size": "40"},
            ],
        }
        self.assertAlmostEqual(get_best_ask(book), 0.50)
        self.assertAlmostEqual(get_best_bid(book), 0.49)

        # Buy $60 with 1.25% fee => fee=$0.75, net_usd=$59.25
        # Level 1 (0.50): $30 -> 60 shares; remaining net = $29.25
        # Level 2 (0.52): $29.25 -> 56.25 shares
        # Total shares = 116.25, VWAP = 59.25 / 116.25 = 0.5096774...
        res = simulate_buy_from_book(
            book=book,
            order_usd=60.0,
            wallet_price=0.50,
            fee_rate=0.0125,
            max_slippage_pct=4.0,
            max_slippage_abs=0.03,
        )
        self.assertTrue(res.ok, res.reason)
        self.assertAlmostEqual(res.fee_usd, 0.75, places=6)
        self.assertAlmostEqual(res.net_usd, 59.25, places=6)
        self.assertAlmostEqual(res.shares, 116.25, places=6)
        self.assertAlmostEqual(res.vwap_price, 59.25 / 116.25, places=6)
        self.assertEqual(res.levels_used, 2)

    def test_stricter_slippage_threshold(self) -> None:
        # At $0.20: +4% => $0.208 (stricter), +$0.03 => $0.230
        self.assertAlmostEqual(calc_max_buy_price(0.20, 4.0, 0.03), 0.208, places=6)
        # At $0.80: +4% => $0.832, +$0.03 => $0.830 (stricter)
        self.assertAlmostEqual(calc_max_buy_price(0.80, 4.0, 0.03), 0.830, places=6)

        book_low_pass = {"asks": [{"price": "0.207", "size": "1000"}]}
        self.assertTrue(
            simulate_buy_from_book(book_low_pass, 60.0, 0.20, 0.0125, 4.0, 0.03).ok
        )
        book_low_fail = {"asks": [{"price": "0.209", "size": "1000"}]}
        r_low = simulate_buy_from_book(book_low_fail, 60.0, 0.20, 0.0125, 4.0, 0.03)
        self.assertFalse(r_low.ok)
        self.assertIn("slippage_exceeded", r_low.reason)

        book_high_pass = {"asks": [{"price": "0.829", "size": "1000"}]}
        self.assertTrue(
            simulate_buy_from_book(book_high_pass, 60.0, 0.80, 0.0125, 4.0, 0.03).ok
        )
        book_high_fail = {"asks": [{"price": "0.831", "size": "1000"}]}
        r_high = simulate_buy_from_book(book_high_fail, 60.0, 0.80, 0.0125, 4.0, 0.03)
        self.assertFalse(r_high.ok)
        self.assertIn("slippage_exceeded", r_high.reason)

    def test_insufficient_liquidity_and_multilevel_sell(self) -> None:
        thin_book = {"asks": [{"price": "0.50", "size": "50"}]}  # only $25
        r = simulate_buy_from_book(thin_book, 60.0, 0.50, 0.0125, 4.0, 0.03)
        self.assertFalse(r.ok)
        self.assertIn("insufficient_liquidity", r.reason)

        sell_book = {
            "bids": [
                {"price": "0.45", "size": "100"},
                {"price": "0.50", "size": "60"},
            ]
        }
        # Sell 100 shares: 60 @ 0.50 ($30) + 40 @ 0.45 ($18) = $48 gross, vwap = $0.48
        s = simulate_sell_from_book(sell_book, 100.0, wallet_price=0.50, fee_rate=0.0125)
        self.assertTrue(s.ok)
        self.assertAlmostEqual(s.gross_usd, 48.0, places=6)
        self.assertAlmostEqual(s.fee_usd, 0.60, places=6)
        self.assertAlmostEqual(s.net_usd, 47.40, places=6)
        self.assertAlmostEqual(s.vwap_price, 0.48, places=6)
        self.assertAlmostEqual(s.slippage_pct, 4.0, places=6)


class TestGammaResolution(unittest.TestCase):
    def test_resolution_states(self) -> None:
        open_mkt = {
            "closed": False,
            "outcomes": json.dumps(["Yes", "No"]),
            "outcomePrices": json.dumps(["0.65", "0.35"]),
            "clobTokenIds": json.dumps(["111", "222"]),
        }
        self.assertEqual(parse_market_resolution(open_mkt, "111", "Yes")[0], False)

        pending_mkt = {
            "closed": True,
            "outcomes": json.dumps(["Yes", "No"]),
            "outcomePrices": json.dumps(["0.92", "0.08"]),
            "clobTokenIds": json.dumps(["111", "222"]),
        }
        self.assertEqual(parse_market_resolution(pending_mkt, "111", "Yes")[0], False)

        resolved_mkt = {
            "closed": True,
            "outcomes": json.dumps(["Yes", "No"]),
            "outcomePrices": json.dumps(["1", "0"]),
            "clobTokenIds": json.dumps(["111", "222"]),
        }
        ok0, px0, _ = parse_market_resolution(resolved_mkt, "111", "Yes")
        ok1, px1, _ = parse_market_resolution(resolved_mkt, "222", "No")
        self.assertTrue(ok0 and px0 == 1.0)
        self.assertTrue(ok1 and px1 == 0.0)


class TestSQLiteAccounting(unittest.IsolatedAsyncioTestCase):
    async def test_multi_bot_isolation_and_position_averaging(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = SimDatabase(Path(tmpdir) / "sim_bots.db")
            await db.connect()

            await db.ensure_bot_state("poly_copy", 2000.0, "2026-12-11")
            await db.ensure_bot_state("other_bot", 5000.0, "2026-12-11")

            # Buy 1: $60 @ 0.40 (net 59.25 -> 148.125 shares)
            ok1, cash1 = await db.commit_buy(
                bot_id="poly_copy",
                source_wallet="0xabc",
                tx_hash="0xtx1",
                condition_id="0xcond1",
                market_question="Test Q",
                token_id="tok1",
                outcome="Yes",
                wallet_price=0.40,
                sim_price=0.40,
                slippage_pct=0.0,
                gross_usd=60.0,
                shares=148.125,
                fee_usd=0.75,
            )
            self.assertTrue(ok1)
            self.assertAlmostEqual(cash1, 1940.0)

            # Buy 2 same position: $60 @ 0.50 (net 59.25 -> 118.5 shares)
            ok2, cash2 = await db.commit_buy(
                bot_id="poly_copy",
                source_wallet="0xabc",
                tx_hash="0xtx2",
                condition_id="0xcond1",
                market_question="Test Q",
                token_id="tok1",
                outcome="Yes",
                wallet_price=0.50,
                sim_price=0.50,
                slippage_pct=0.0,
                gross_usd=60.0,
                shares=118.5,
                fee_usd=0.75,
            )
            self.assertTrue(ok2)
            self.assertAlmostEqual(cash2, 1880.0)

            # Verify other_bot untouched
            other = await db.get_bot_state("other_bot")
            self.assertIsNotNone(other)
            self.assertAlmostEqual(other.cash_usd, 5000.0)

            # Verify merged position
            pos = await db.get_open_position_for_wallet_token("poly_copy", "0xabc", "tok1")
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos.shares, 266.625, places=6)
            self.assertAlmostEqual(pos.cost_usd, 120.0, places=6)
            expected_avg = (148.125 * 0.40 + 118.5 * 0.50) / 266.625
            self.assertAlmostEqual(pos.avg_entry_price, expected_avg, places=6)

            # Resolve WIN at $1.00 (0% fee)
            res_ok, payout, pnl, final_cash = await db.commit_resolve("poly_copy", pos, 1.0, "win")
            self.assertTrue(res_ok)
            self.assertAlmostEqual(payout, 266.625, places=6)
            self.assertAlmostEqual(pnl, 266.625 - 120.0, places=6)
            self.assertAlmostEqual(final_cash, 2000.0 + pnl, places=6)

            await db.close()

    async def test_per_wallet_stats_breakdown_and_config_wallets(self) -> None:
        from src.config import load_config

        cfg = load_config("config.json")
        self.assertEqual(len(cfg.tracked_wallets), 27)
        self.assertEqual(cfg.sizing_mode, "percent")
        self.assertAlmostEqual(cfg.trade_size_pct, 0.035)
        self.assertAlmostEqual(cfg.max_usd_per_market_pct, 0.035)
        self.assertEqual(cfg.max_buys_per_market, 1)
        self.assertAlmostEqual(cfg.max_event_exposure_pct, 0.07)
        self.assertAlmostEqual(cfg.min_whale_price, 0.40)
        self.assertAlmostEqual(cfg.max_whale_price, 0.65)
        self.assertAlmostEqual(cfg.max_drawdown_pct, 30.0)
        self.assertIsNone(cfg.hard_max_order_usd)
        self.assertEqual(cfg.min_order_usd, 5.0)
        self.assertEqual(cfg.max_days_to_resolution, 30.0)
        self.assertEqual(cfg.max_open_positions_per_whale, 5)
        labels = [w.label for w in cfg.tracked_wallets]
        self.assertEqual(
            labels,
            [
                "COMEONDUDE · Спорт",
                "Richidd · Спорт/Кибер",
                "LuckyLoo · Спорт",
                "Limousin · Спорт",
                "GetsOnBase · Спорт",
                "CORGII · Киберспорт",
                "sange772 · Киберспорт",
                "Ticklepickles4444 · Киберспорт",
                "Samael-of-Rome · События",
                "WarriorPooh · События",
                "cornboy · Крипта-короткая",
                "Liquidifier · Микс",
                "rowdymoose7215 · Спорт",
                "jembolen · Спорт",
                "0to200k · Киберспорт",
                "RNGUzi · Киберспорт",
                "monohydrate · Крипта-короткая",
                "iagoWFLD · Крипта-короткая",
                "clazzy1 · События",
                "Sdfghji · События",
                "cosmicxbt · Спорт",
                "sinasinner · Спорт",
                "JhonAlexanderHinestroza · Спорт",
                "skk1ch · Спорт",
                "fg383dgjdflk2 · Киберспорт",
                "0xb14d_nba · Спорт",
                "PeruvianPuffPepper · События",
            ],
        )
        self.assertTrue(all(w.category for w in cfg.tracked_wallets))
        # Audit 2026-12-19 cleanup: Richidd disabled alongside sinasinner/fg383/LuckyLoo/iagoWFLD -> 13/27 active
        self.assertEqual(sum(1 for w in cfg.tracked_wallets if w.is_active), 13)
        by_name = {w.label.split(" · ")[0]: w for w in cfg.tracked_wallets}
        for disabled_name in ("Richidd", "sinasinner", "fg383dgjdflk2", "LuckyLoo", "iagoWFLD"):
            self.assertFalse(by_name[disabled_name].is_active, f"{disabled_name} must be disabled")
        for new5_name in ("cosmicxbt", "JhonAlexanderHinestroza", "skk1ch", "0xb14d_nba", "PeruvianPuffPepper"):
            self.assertTrue(by_name[new5_name].is_active, f"{new5_name} must remain active")
        self.assertTrue(by_name["Liquidifier"].is_active)
        self.assertTrue(by_name["Liquidifier"].ignore_whale_sells)
        self.assertTrue(cfg.wallet_ignores_sells(by_name["Liquidifier"].address))
        new_whales = cfg.tracked_wallets[20:]
        self.assertEqual(len(new_whales), 7)
        self.assertTrue(all(w.ignore_whale_sells is True for w in new_whales))
        self.assertTrue(all(cfg.wallet_ignores_sells(w.address) for w in new_whales))
        self.assertTrue(
            all(
                (w.ignore_whale_sells is True if "Liquidifier" in w.label else w.ignore_whale_sells is None)
                for w in cfg.tracked_wallets[:20]
            )
        )
        self.assertFalse(cfg.wallet_ignores_sells(cfg.tracked_wallets[3].address))  # Limousin unchanged
        self.assertEqual(len({w.address.lower() for w in cfg.tracked_wallets}), 27)
        self.assertTrue(all(len(w.address) == 42 and w.address.startswith("0x") for w in new_whales))
        tickle = next(w for w in cfg.tracked_wallets if "Ticklepickles4444" in w.label)
        self.assertFalse(tickle.is_active)
        limousin = next(w for w in cfg.tracked_wallets if "Limousin" in w.label)
        self.assertTrue(limousin.is_active)

        with tempfile.TemporaryDirectory() as tmpdir:
            db = SimDatabase(Path(tmpdir) / "sim_bots.db")
            await db.connect()
            await db.ensure_bot_state("poly_copy", 2000.0, "2026-12-11")
            await db.sync_tracked_wallets(cfg.tracked_wallets, now_ts=1797000000)

            w1 = cfg.tracked_wallets[0].address  # CoffeeDespiser
            w2 = cfg.tracked_wallets[1].address  # Richidd

            # Wallet 1: 1 BUY -> WIN (+58.50) + 1 SKIP_SLIPPAGE
            await db.commit_buy(
                bot_id="poly_copy",
                source_wallet=w1,
                tx_hash="0xw1_buy",
                condition_id="0xc1",
                market_question="M1",
                token_id="t1",
                outcome="Yes",
                wallet_price=0.50,
                sim_price=0.50,
                slippage_pct=0.5,
                gross_usd=60.0,
                shares=118.5,
                fee_usd=0.75,
            )
            pos1 = await db.get_open_position_for_wallet_token("poly_copy", w1, "t1")
            assert pos1 is not None
            await db.commit_resolve("poly_copy", pos1, 1.0, "win")
            await db.record_skip(
                "poly_copy", "SKIP_SLIPPAGE", w1, "0xw1_skip1", "M1b", "t1b", "Yes", 0.5, 0.55, 10.0, 60.0, "slip"
            )

            # Wallet 2: 1 BUY -> LOSS (-60.00) + 2 SKIP_SLIPPAGE
            await db.commit_buy(
                bot_id="poly_copy",
                source_wallet=w2,
                tx_hash="0xw2_buy",
                condition_id="0xc2",
                market_question="M2",
                token_id="t2",
                outcome="No",
                wallet_price=0.40,
                sim_price=0.41,
                slippage_pct=2.5,
                gross_usd=60.0,
                shares=144.5,
                fee_usd=0.75,
            )
            pos2 = await db.get_open_position_for_wallet_token("poly_copy", w2, "t2")
            assert pos2 is not None
            await db.commit_resolve("poly_copy", pos2, 0.0, "loss")
            await db.record_skip(
                "poly_copy", "SKIP_SLIPPAGE", w2, "0xw2_skip1", "M2b", "t2b", "No", 0.4, 0.46, 15.0, 60.0, "slip"
            )
            await db.record_skip(
                "poly_copy", "SKIP_SLIPPAGE", w2, "0xw2_skip2", "M2c", "t2c", "No", 0.4, 0.45, 12.5, 60.0, "slip"
            )

            # Also verify sync_tracked_wallets prunes removed zero-trade wallets cleanly
            from src.config import WalletConfig as _WC
            await db.sync_tracked_wallets(
                cfg.tracked_wallets + [_WC(address="0xdead00000000000000000000000000000000beef", label="Dormant")],
                now_ts=1797000005,
            )
            self.assertEqual(len(await db.get_active_wallets()), 14)
            active_after_prune = await db.sync_tracked_wallets(cfg.tracked_wallets, now_ts=1797000010)
            self.assertEqual(len(active_after_prune), 13)

            wstats = await db.get_wallet_stats("poly_copy")
            # 13 active tracked wallets + 1 disabled wallet with historical trades (Richidd) = 14 entries
            self.assertEqual(len(wstats), 14)
            self.assertEqual(wstats[0]["label"], "COMEONDUDE · Спорт")
            self.assertAlmostEqual(wstats[0]["realized_pnl_usd"], 58.5, places=4)
            self.assertEqual(wstats[0]["skip_slippage"], 1)
            self.assertEqual(wstats[0]["wins"], 1)

            self.assertEqual(wstats[-1]["label"], "Richidd · Спорт/Кибер")
            self.assertAlmostEqual(wstats[-1]["realized_pnl_usd"], -60.0, places=4)
            self.assertEqual(wstats[-1]["skip_slippage"], 2)
            self.assertEqual(wstats[-1]["losses"], 1)

            await db.close()


class TestTelegramFormattingAndSerialization(unittest.IsolatedAsyncioTestCase):
    def test_calc_win_potential_and_buy_format(self) -> None:
        # Buy $60 @ $0.45 with 1.25% fee => fee=$0.75, net=$59.25 => 131.666666... shares
        book = {"asks": [{"price": "0.45", "size": "500"}]}
        sim = simulate_buy_from_book(book, 60.0, 0.45, 0.0125, 4.0, 0.03)
        self.assertTrue(sim.ok)

        pot = calc_win_potential(shares=sim.shares, cost_usd=sim.gross_usd)
        self.assertAlmostEqual(pot.payout_usd, sim.shares, places=6)
        self.assertAlmostEqual(pot.net_profit_usd, sim.shares - 60.0, places=6)
        self.assertAlmostEqual(pot.roi_pct, ((sim.shares - 60.0) / 60.0) * 100.0, places=4)

        # Edge cases: zero cost and negative net profit
        zero_pot = calc_win_potential(shares=10.0, cost_usd=0.0)
        self.assertEqual(zero_pot.roi_pct, 0.0)
        self.assertEqual(fmt_signed_usd(-2.5), "-$2.50")
        self.assertEqual(fmt_signed_usd(-0.001), "+$0.00")
        self.assertEqual(fmt_signed_pct(-5.2), "-5.2%")

        msg = TelegramNotifier.format_buy_message(
            market_question="Spurs vs. Celtics",
            outcome="Celtics",
            wallet_label="COMEONDUDE",
            wallet_addr="0x054900000000000000000000000000000000c052",
            wallet_price=0.45,
            sim_price=sim.vwap_price or 0.45,
            slippage_pct=sim.slippage_pct or 0.0,
            size_usd=sim.gross_usd,
            shares=sim.shares,
            fee_usd=sim.fee_usd,
            cash_after=1940.0,
        )
        self.assertNotIn("slippage", msg.lower())
        self.assertIn("проскальзывание", msg)
        self.assertIn("<b>Цена кита:</b> $0.4500 → <b>Наша:</b> $0.4500 (проскальзывание: <b>+0.00%</b>)", msg)
        self.assertIn("<b>Вход:</b> $60.00 (комиссия $0.75) | <b>Акций:</b> 131.67", msg)
        self.assertIn("💰 <b>При победе:</b> выручка $131.67 | чистая прибыль <b>+$71.67 (+119.4%)</b>", msg)
        self.assertIn("<b>Свободный кэш:</b> $1,940.00", msg)

    async def test_positions_command_win_potential_and_portfolio_summary(self) -> None:
        from bot_poly_copy import PolyCopyBot

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                telegram_bot_token="",
                telegram_chat_id="",
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-12")
            bot._wallet_labels = {"0x054900000000000000000000000000000000c052": "COMEONDUDE"}

            class _FakeAPI:
                async def get_orderbook(self, token_id: str) -> dict[str, list[dict[str, str]]]:
                    px = "0.47" if token_id == "tok1" else "0.60"
                    return {"bids": [{"price": px, "size": "500"}], "asks": [{"price": "0.99", "size": "500"}]}

            bot.api = _FakeAPI()  # type: ignore[assignment]
            try:
                # Empty state has no portfolio summary
                empty_txt = await bot.cmd_positions("")
                self.assertIn("нет", empty_txt)
                self.assertNotIn("Итого по открытым позициям", empty_txt)

                # Position 1: cost=$60, shares=131.6667 (payout=$131.67, net=+$71.67, ROI=+119.4%)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0x054900000000000000000000000000000000c052",
                    tx_hash="0xtx_pos1",
                    condition_id="0xc1",
                    market_question="Spurs vs. Celtics",
                    token_id="tok1",
                    outcome="Celtics",
                    wallet_price=0.45,
                    sim_price=0.45,
                    slippage_pct=0.0,
                    gross_usd=60.0,
                    shares=59.25 / 0.45,
                    fee_usd=0.75,
                )
                # Position 2: cost=$60, shares=100.00 (payout=$100.00, net=+$40.00, ROI=+66.7%)
                await bot.db.commit_buy(
                    bot_id=cfg.bot_id,
                    source_wallet="0x054900000000000000000000000000000000c052",
                    tx_hash="0xtx_pos2",
                    condition_id="0xc2",
                    market_question="Lakers vs. Heat",
                    token_id="tok2",
                    outcome="Heat",
                    wallet_price=0.5925,
                    sim_price=0.5925,
                    slippage_pct=0.0,
                    gross_usd=60.0,
                    shares=100.0,
                    fee_usd=0.75,
                )

                pos_txt = await bot.cmd_positions("")
                self.assertIn("При победе: выручка $131.67 (чистыми <b>+$71.67 / +119.4%</b>)", pos_txt)
                self.assertIn("При победе: выручка $100.00 (чистыми <b>+$40.00 / +66.7%</b>)", pos_txt)
                self.assertIn(
                    "суммарно вложено $120.00 → максимальная выручка $231.67 (чистыми <b>+$111.67 / +93.1%</b>)",
                    pos_txt,
                )
            finally:
                await bot.db.close()

    async def test_send_message_strictly_sequential(self) -> None:
        tg = TelegramNotifier("dummy_token", "12345")
        in_flight = 0
        max_in_flight = 0
        delivered: list[str] = []

        class _FakeResp:
            status_code = 200
            text = "ok"

        class _FakeClient:
            async def post(self, _url: str, json: dict[str, object]) -> _FakeResp:
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                text = str(json["text"])
                # First message takes longer to verify lock prevents second message from overtaking it
                if "1,940.00" in text:
                    await asyncio.sleep(0.05)
                delivered.append(text)
                in_flight -= 1
                return _FakeResp()

        tg._client = _FakeClient()  # type: ignore[assignment]
        t1 = asyncio.create_task(
            tg.notify_buy("M1", "Yes", "W", "0x1234567890ab", 0.5, 0.5, 0.0, 60.0, 118.5, 0.75, 1940.0)
        )
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(
            tg.notify_buy("M2", "No", "W", "0x1234567890ab", 0.5, 0.5, 0.0, 60.0, 118.5, 0.75, 1880.0)
        )
        await asyncio.gather(t1, t2)

        self.assertEqual(max_in_flight, 1)
        self.assertEqual(len(delivered), 2)
        self.assertIn("$1,940.00", delivered[0])
        self.assertIn("$1,880.00", delivered[1])

    async def test_concurrent_delayed_buys_preserve_cash_order_in_telegram(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                telegram_bot_token="dummy_token",
                telegram_chat_id="12345",
                reaction_delay_sec=0.0,
                trade_size_usd=60.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-12")

                class _FakeAPI:
                    async def get_orderbook(self, _token_id: str) -> dict[str, list[dict[str, str]]]:
                        return {"asks": [{"price": "0.45", "size": "500"}], "bids": [{"price": "0.44", "size": "500"}]}

                delivered: list[str] = []

                class _FakeResp:
                    status_code = 200
                    text = "ok"

                class _FakeTgClient:
                    async def post(self, _url: str, json: dict[str, object]) -> _FakeResp:
                        text = str(json["text"])
                        if "$1,940.00" in text:
                            await asyncio.sleep(0.05)
                        delivered.append(text)
                        return _FakeResp()

                bot.api = _FakeAPI()  # type: ignore[assignment]
                bot.tg._client = _FakeTgClient()  # type: ignore[assignment]
                wallet = TrackedWallet(
                    address="0x054900000000000000000000000000000000c052",
                    label="COMEONDUDE",
                    is_active=True,
                    last_processed_ts=0,
                )
                await asyncio.gather(
                    bot._execute_delayed_buy(wallet, "0xtxA", "0xcA", "tokA", "Celtics", "Game A", 0.45, 500.0),
                    bot._execute_delayed_buy(wallet, "0xtxB", "0xcB", "tokB", "Heat", "Game B", 0.45, 500.0),
                )
                self.assertEqual(len(delivered), 2)
                self.assertIn("$1,940.00", delivered[0])
                self.assertIn("$1,880.00", delivered[1])
            finally:
                await bot.db.close()


class TestCopyHorizonFilter(unittest.IsolatedAsyncioTestCase):
    def test_evaluate_market_horizon_boundaries(self) -> None:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        ok_14, d14, _ = evaluate_market_horizon("2026-12-26T12:00:00Z", max_days=30, now_utc=now)
        self.assertTrue(ok_14)
        self.assertAlmostEqual(d14 or 0.0, 14.0, places=1)

        ok_384, d384, reason_384 = evaluate_market_horizon("2027-12-31T23:59:59Z", max_days=30, now_utc=now)
        self.assertFalse(ok_384)
        self.assertGreater(d384 or 0.0, 380.0)
        self.assertIn("days_to_resolution=", reason_384)

        ok_missing, _, reason_m = evaluate_market_horizon(None, max_days=30, now_utc=now)
        self.assertFalse(ok_missing)
        self.assertEqual(reason_m, "missing_end_date")

    async def test_gamma_end_date_cache_avoids_repeat_requests(self) -> None:
        client = PolymarketClient()
        calls = 0

        async def _fake_get_market(cid: str) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"conditionId": cid, "endDate": "2026-12-25T23:59:59Z"}

        client.get_market_by_condition = _fake_get_market  # type: ignore[method-assign]
        first = await client.get_market_end_date("0xABC")
        second = await client.get_market_end_date("0xabc")
        self.assertEqual(first, "2026-12-25T23:59:59Z")
        self.assertEqual(second, "2026-12-25T23:59:59Z")
        self.assertEqual(calls, 1)

    async def test_handle_whale_buy_skips_long_horizon_and_allows_short(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                reaction_delay_sec=0.0,
                trade_size_usd=60.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-12")
                now = datetime.now(timezone.utc)
                end_384 = (now + timedelta(days=384)).strftime("%Y-%m-%dT23:59:59Z")
                end_14 = (now + timedelta(days=14)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeCopyAPI:
                    def __init__(self) -> None:
                        self.book_calls = 0

                    async def get_market_end_date(self, condition_id: str) -> str | None:
                        if condition_id == "0xlong384":
                            return end_384
                        if condition_id == "0xshort14":
                            return end_14
                        return None

                    async def get_orderbook(self, _token_id: str) -> dict[str, list[dict[str, str]]]:
                        self.book_calls += 1
                        return {
                            "asks": [{"price": "0.45", "size": "500"}],
                            "bids": [{"price": "0.44", "size": "500"}],
                        }

                fake_api = _FakeCopyAPI()
                bot.api = fake_api  # type: ignore[assignment]
                wallet = TrackedWallet(
                    address="0x054900000000000000000000000000000000c052",
                    label="COMEONDUDE",
                    is_active=True,
                    last_processed_ts=0,
                )

                # 384-day market -> SKIP_HORIZON logged, 0 CLOB calls, no buy executed
                await bot._handle_whale_buy(
                    wallet,
                    {
                        "transaction_hash": "0xtx_long_384",
                        "condition_id": "0xlong384",
                        "token_id": "tok_long",
                        "outcome": "No",
                        "title": "Long 2027 Market",
                        "price": 0.45,
                        "usdc_size": 500.0,
                    },
                )
                # Missing end_date -> SKIP_HORIZON logged
                await bot._handle_whale_buy(
                    wallet,
                    {
                        "transaction_hash": "0xtx_missing",
                        "condition_id": "0xmissing",
                        "token_id": "tok_miss",
                        "outcome": "Yes",
                        "title": "Undated Market",
                        "price": 0.45,
                        "usdc_size": 500.0,
                    },
                )
                self.assertEqual(fake_api.book_calls, 0)
                st_before = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_before["skip_horizon"], 2)
                self.assertEqual(st_before["buys"], 0)

                # 14-day market -> passes horizon check and executes BUY
                await bot._handle_whale_buy(
                    wallet,
                    {
                        "transaction_hash": "0xtx_short_14",
                        "condition_id": "0xshort14",
                        "token_id": "tok_short",
                        "outcome": "Yes",
                        "title": "Short 14d Market",
                        "price": 0.45,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(fake_api.book_calls, 1)
                st_after = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_after["skip_horizon"], 2)
                self.assertEqual(st_after["buys"], 1)
            finally:
                await bot.db.close()




class TestSportsMarketResolution(unittest.IsolatedAsyncioTestCase):
    def test_parse_sports_team_markets_clob_and_gamma(self) -> None:
        # 1. CLOB /markets/{cid} format with team names (Spurs vs. Celtics)
        clob_celtics_win = {
            "closed": True,
            "active": True,
            "accepting_orders": False,
            "tokens": [
                {"token_id": "tok_spurs", "outcome": "Spurs", "price": 0, "winner": False},
                {"token_id": "tok_celtics", "outcome": "Celtics", "price": 1, "winner": True},
            ],
        }
        ok_win, px_win, note_win = parse_market_resolution(clob_celtics_win, "tok_celtics", "Celtics")
        self.assertTrue(ok_win)
        self.assertEqual(px_win, 1.0)
        self.assertIn("WIN", note_win)

        ok_loss, px_loss, note_loss = parse_market_resolution(clob_celtics_win, "tok_spurs", "Spurs")
        self.assertTrue(ok_loss)
        self.assertEqual(px_loss, 0.0)
        self.assertIn("LOSS", note_loss)

        # 2. Gamma /markets?closed=true format with team names (Bucks vs. Grizzlies)
        gamma_grizzlies_win = {
            "closed": True,
            "outcomes": json.dumps(["Bucks", "Grizzlies"]),
            "outcomePrices": json.dumps(["0", "1"]),
            "clobTokenIds": json.dumps(["tok_bucks", "tok_grizzlies"]),
        }
        ok_gw, px_gw, note_gw = parse_market_resolution(gamma_grizzlies_win, "tok_grizzlies", "Grizzlies")
        self.assertTrue(ok_gw)
        self.assertEqual(px_gw, 1.0)
        self.assertIn("WIN", note_gw)

        ok_gl, px_gl, note_gl = parse_market_resolution(gamma_grizzlies_win, "tok_bucks", "Bucks")
        self.assertTrue(ok_gl)
        self.assertEqual(px_gl, 0.0)
        self.assertIn("LOSS", note_gl)

        # 3. Closed market without official winner yet must NOT settle prematurely
        clob_pending = {
            "closed": True,
            "tokens": [
                {"token_id": "tok_knicks", "outcome": "Knicks", "price": 0.42, "winner": False},
                {"token_id": "tok_heat", "outcome": "Heat", "price": 0.58, "winner": False},
            ],
        }
        ok_pend, px_pend, note_pend = resolve_position_from_sources(clob_pending, None, "tok_heat", "Heat")
        self.assertFalse(ok_pend)
        self.assertIsNone(px_pend)
        self.assertIn("closed_pending", note_pend)

    async def test_gamma_get_market_by_condition_retries_closed_true(self) -> None:
        client = PolymarketClient()
        seen_params: list[dict[str, object]] = []

        async def _fake_get_json(url: str, params=None, allow_404: bool = False):
            seen_params.append(dict(params or {}))
            if (params or {}).get("closed") == "true":
                return [
                    {
                        "conditionId": "0xceltics",
                        "closed": True,
                        "outcomes": json.dumps(["Spurs", "Celtics"]),
                        "outcomePrices": json.dumps(["0", "1"]),
                        "clobTokenIds": json.dumps(["tok_spurs", "tok_celtics"]),
                    }
                ]
            return []

        client._get_json = _fake_get_json  # type: ignore[method-assign]
        market = await client.get_market_by_condition("0xceltics", include_closed=True)
        self.assertIsNotNone(market)
        self.assertTrue(market["closed"])
        self.assertEqual(len(seen_params), 2)
        self.assertNotIn("closed", seen_params[0])
        self.assertEqual(seen_params[1].get("closed"), "true")

    async def test_check_resolutions_once_settles_sports_without_whale_sell_and_preserves_accounting(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.config import WalletConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                initial_balance_usd=2000.0,
                resolution_check_interval_sec=180.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-13")
                w_comeon = "0x054964a95e2cb3fc2105a62a1edf3da44979c052"
                w_richidd = "0x934a375567da25fb5b8989b870d62087fd4ca684"
                await bot.db.sync_tracked_wallets(
                    [
                        WalletConfig(address=w_comeon, label="COMEONDUDE", is_active=True),
                        WalletConfig(address=w_richidd, label="Richidd", is_active=True),
                    ],
                    now_ts=1797100000,
                )

                # Open 3 NBA sports positions + 1 still-open CS2 position (NO whale SELLs!)
                # 1) Spurs vs. Celtics [Celtics] -> WIN ($120 cost, 263.3333 shares -> payout $263.3333)
                await bot.db.commit_buy(
                    bot_id="poly_copy", source_wallet=w_comeon, tx_hash="0xbuy_celtics",
                    condition_id="0xcond_celtics", market_question="Spurs vs. Celtics",
                    token_id="tok_celtics", outcome="Celtics",
                    wallet_price=0.45, sim_price=0.45, slippage_pct=0.0,
                    gross_usd=120.0, shares=263.333333, fee_usd=1.50,
                )
                # 2) Bucks vs. Grizzlies [Grizzlies] -> WIN via Gamma closed=true fallback ($60 cost, 77.9605 shares)
                await bot.db.commit_buy(
                    bot_id="poly_copy", source_wallet=w_richidd, tx_hash="0xbuy_grizzlies",
                    condition_id="0xcond_grizzlies", market_question="Bucks vs. Grizzlies",
                    token_id="tok_grizzlies", outcome="Grizzlies",
                    wallet_price=0.76, sim_price=0.76, slippage_pct=0.0,
                    gross_usd=60.0, shares=77.960526, fee_usd=0.75,
                )
                # 3) Knicks vs. Heat [Heat] -> LOSS test case ($60 cost, 107.7273 shares -> payout $0.00)
                await bot.db.commit_buy(
                    bot_id="poly_copy", source_wallet=w_richidd, tx_hash="0xbuy_heat",
                    condition_id="0xcond_heat", market_question="Knicks vs. Heat",
                    token_id="tok_heat", outcome="Heat",
                    wallet_price=0.55, sim_price=0.55, slippage_pct=0.0,
                    gross_usd=60.0, shares=107.727273, fee_usd=0.75,
                )
                # 4) Still open CS2 match [FURIA] -> stays OPEN ($60 cost)
                await bot.db.commit_buy(
                    bot_id="poly_copy", source_wallet=w_richidd, tx_hash="0xbuy_furia",
                    condition_id="0xcond_furia", market_question="Natus Vincere vs FURIA",
                    token_id="tok_furia", outcome="FURIA",
                    wallet_price=0.63, sim_price=0.63, slippage_pct=0.0,
                    gross_usd=60.0, shares=94.047619, fee_usd=0.75,
                )

                class _FakeResolveAPI:
                    async def get_clob_market(self, condition_id: str):
                        if condition_id == "0xcond_celtics":
                            return {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_spurs", "outcome": "Spurs", "price": 0, "winner": False},
                                    {"token_id": "tok_celtics", "outcome": "Celtics", "price": 1, "winner": True},
                                ],
                            }
                        if condition_id == "0xcond_grizzlies":
                            # Simulate CLOB returning None so Gamma closed=true fallback is exercised
                            return None
                        if condition_id == "0xcond_heat":
                            return {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_knicks", "outcome": "Knicks", "price": 1, "winner": True},
                                    {"token_id": "tok_heat", "outcome": "Heat", "price": 0, "winner": False},
                                ],
                            }
                        if condition_id == "0xcond_furia":
                            return {
                                "closed": False,
                                "tokens": [
                                    {"token_id": "tok_navi", "outcome": "Natus Vincere", "price": 0.40, "winner": False},
                                    {"token_id": "tok_furia", "outcome": "FURIA", "price": 0.60, "winner": False},
                                ],
                            }
                        return None

                    async def get_market_by_condition(self, condition_id: str, include_closed: bool = True):
                        if condition_id == "0xcond_grizzlies" and include_closed:
                            return {
                                "conditionId": "0xcond_grizzlies",
                                "closed": True,
                                "outcomes": json.dumps(["Bucks", "Grizzlies"]),
                                "outcomePrices": json.dumps(["0", "1"]),
                                "clobTokenIds": json.dumps(["tok_bucks", "tok_grizzlies"]),
                            }
                        return None

                bot.api = _FakeResolveAPI()  # type: ignore[assignment]

                resolved_n = await bot.check_resolutions_once()
                self.assertEqual(resolved_n, 3)

                # Idempotency check: second pass settles nothing
                resolved_again = await bot.check_resolutions_once()
                self.assertEqual(resolved_again, 0)

                # Only FURIA remains OPEN
                remaining = await bot.db.get_open_positions("poly_copy")
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0].outcome, "FURIA")

                # Exact accounting check: cash + open_cost == initial_balance + realized_pnl
                state = await bot.db.get_bot_state("poly_copy")
                assert state is not None
                open_cost = await bot.db.get_total_open_cost("poly_copy")
                stats = await bot.db.get_stats("poly_copy")
                expected_realized = (263.333333 - 120.0) + (77.960526 - 60.0) + (0.0 - 60.0)
                accounting_diff = abs(
                    (state.cash_usd + open_cost) - (cfg.initial_balance_usd + stats["realized_pnl_usd"])
                )
                accounting_ok = accounting_diff < 1e-6
                self.assertTrue(accounting_ok, f"accounting_diff={accounting_diff}")
                self.assertAlmostEqual(stats["realized_pnl_usd"], expected_realized, places=4)
                self.assertEqual(stats["resolves"], 3)
                self.assertEqual(stats["wins"], 2)
                self.assertEqual(stats["losses"], 1)

                # Per-wallet stats match COMEONDUDE (1W/0L) and Richidd (1W/1L)
                w_stats = {w["label"]: w for w in await bot.db.get_wallet_stats("poly_copy")}
                self.assertEqual(w_stats["COMEONDUDE"]["wins"], 1)
                self.assertEqual(w_stats["COMEONDUDE"]["losses"], 0)
                self.assertAlmostEqual(w_stats["COMEONDUDE"]["realized_pnl_usd"], 263.333333 - 120.0, places=4)
                self.assertEqual(w_stats["Richidd"]["wins"], 1)
                self.assertEqual(w_stats["Richidd"]["losses"], 1)
                self.assertAlmostEqual(w_stats["Richidd"]["realized_pnl_usd"], (77.960526 - 60.0) - 60.0, places=4)
            finally:
                await bot.db.close()




class TestOppositeSideProtection(unittest.IsolatedAsyncioTestCase):
    async def test_blocks_opposite_outcome_but_allows_same_side_and_sell(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                reaction_delay_sec=0.0,
                trade_size_usd=60.0,
                max_market_exposure_usd=180.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-13")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeOppAPI:
                    def __init__(self) -> None:
                        self.book_calls: list[str] = []

                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, token_id: str) -> dict[str, list[dict[str, str]]]:
                        self.book_calls.append(token_id)
                        return {
                            "asks": [{"price": "0.50", "size": "500"}],
                            "bids": [{"price": "0.52", "size": "500"}],
                        }

                    async def get_user_positions(self, **_kwargs):
                        return ([], None)

                fake_api = _FakeOppAPI()
                bot.api = fake_api  # type: ignore[assignment]

                w1 = TrackedWallet("0x054900000000000000000000000000000000c052", "COMEONDUDE", True, 0)
                w2 = TrackedWallet("0x934a00000000000000000000000000000000a684", "Richidd", True, 0)

                # 1) Whale 1 buys Celtics -> opens position
                await bot._handle_whale_buy(
                    w1,
                    {
                        "transaction_hash": "0xtx_celtics_1",
                        "condition_id": "0xcond_nba",
                        "token_id": "tok_celtics",
                        "outcome": "Celtics",
                        "title": "Spurs vs. Celtics",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(len(await bot.db.get_open_positions("poly_copy")), 1)
                self.assertEqual(fake_api.book_calls, ["tok_celtics"])

                # 2) Whale 2 buys OPPOSITE side (Spurs) -> MUST BE BLOCKED with SKIP_OPPOSITE_SIDE
                await bot._handle_whale_buy(
                    w2,
                    {
                        "transaction_hash": "0xtx_spurs_opp",
                        "condition_id": "0xcond_nba",
                        "token_id": "tok_spurs",
                        "outcome": "Spurs",
                        "title": "Spurs vs. Celtics",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                # No CLOB call for Spurs; logged as SKIP_OPPOSITE_SIDE
                self.assertEqual(fake_api.book_calls, ["tok_celtics"])
                st = await bot.db.get_stats("poly_copy")
                self.assertEqual(st["skip_opposite_side"], 1)
                self.assertEqual(st["buys"], 1)

                # 3) Post-delay race check: direct _execute_delayed_buy on opposite token under lock also skips
                await bot._execute_delayed_buy(
                    wallet=w2,
                    tx_hash="0xtx_spurs_race",
                    condition_id="0xcond_nba",
                    token_id="tok_spurs",
                    outcome="Spurs",
                    question="Spurs vs. Celtics",
                    wallet_price=0.50,
                    whale_usdc=500.0,
                )
                st_race = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_race["skip_opposite_side"], 2)
                self.assertEqual(st_race["buys"], 1)

                # 4) Adding to SAME side (Celtics, same token_id) by another non-MM whale MUST STILL BE ALLOWED
                # (Note: w2 just bought Spurs on 0xcond_nba milliseconds ago, so w2 buying Celtics is now
                # intentionally caught by P0-1 bilateral MM detection; use w3 to test same-side co-buying.)
                w3 = TrackedWallet("0x52d93dcf81444f793dda7fedc370f7a35101fb1a", "LuckyLoo", True, 0)
                await bot._handle_whale_buy(
                    w3,
                    {
                        "transaction_hash": "0xtx_celtics_add",
                        "condition_id": "0xcond_nba",
                        "token_id": "tok_celtics",
                        "outcome": "Celtics",
                        "title": "Spurs vs. Celtics",
                        "price": 0.50,
                        "usdc_size": 600.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                st_add = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_add["buys"], 2)

                # 5) SELL on Celtics continues to work normally
                await bot._handle_whale_sell(
                    w1,
                    {
                        "transaction_hash": "0xtx_celtics_sell",
                        "condition_id": "0xcond_nba",
                        "token_id": "tok_celtics",
                        "outcome": "Celtics",
                        "title": "Spurs vs. Celtics",
                        "price": 0.52,
                        "size": 1000.0,
                        "usdc_size": 520.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                st_sell = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_sell["sells"], 1)
            finally:
                await bot.db.close()


class TestWhaleOpenCapProtection(unittest.IsolatedAsyncioTestCase):
    async def test_blocks_new_market_at_whale_cap_but_allows_same_market_sell_and_other_whales(self) -> None:
        from datetime import datetime, timedelta, timezone
        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                reaction_delay_sec=0.0,
                trade_size_usd=40.0,
                max_market_exposure_usd=180.0,
                max_total_open_usd=1400.0,
                min_cash_reserve_usd=200.0,
                max_open_positions_per_whale=5,
                max_days_to_resolution=30.0,
                market_dedup_cooldown_sec=0.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-13")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeCapAPI:
                    def __init__(self) -> None:
                        self.book_calls: list[str] = []

                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, token_id: str) -> dict[str, list[dict[str, str]]]:
                        self.book_calls.append(token_id)
                        return {
                            "asks": [{"price": "0.50", "size": "500"}],
                            "bids": [{"price": "0.52", "size": "500"}],
                        }

                    async def get_user_positions(self, **_kwargs):
                        return ([], None)

                fake_api = _FakeCapAPI()
                bot.api = fake_api  # type: ignore[assignment]

                w1 = TrackedWallet("0x52d93dcf81444f793dda7fedc370f7a35101fb1a", "LuckyLoo · Спорт", True, 0)
                w2 = TrackedWallet("0x79ae097215202b5d01f98e4479fb219102469a4a", "CORGII · Киберспорт", True, 0)

                # 1) Whale 1 opens 5 distinct markets -> all 5 succeed
                for i in range(1, 6):
                    await bot._handle_whale_buy(
                        w1,
                        {
                            "transaction_hash": f"0xtx_w1_m{i}",
                            "condition_id": f"0xcond_m{i}",
                            "token_id": f"tok_m{i}",
                            "outcome": "Yes",
                            "title": f"Match {i}",
                            "price": 0.50,
                            "usdc_size": 500.0,
                        },
                    )
                    if bot._bg_tasks:
                        await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(await bot.db.get_whale_open_positions_count("poly_copy", w1.address), 5)
                self.assertEqual(len(fake_api.book_calls), 5)

                # 2) Whale 1 tries to open a 6th NEW market -> BLOCKED with SKIP_WHALE_CAP (no CLOB call!)
                await bot._handle_whale_buy(
                    w1,
                    {
                        "transaction_hash": "0xtx_w1_m6_blocked",
                        "condition_id": "0xcond_m6",
                        "token_id": "tok_m6",
                        "outcome": "Yes",
                        "title": "Match 6",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                self.assertEqual(len(fake_api.book_calls), 5)
                st = await bot.db.get_stats("poly_copy")
                self.assertEqual(st["skip_whale_cap"], 1)
                self.assertEqual(st["buys"], 5)

                # 3) Post-delay race guard under _trade_lock also skips 6th market with SKIP_WHALE_CAP
                await bot._execute_delayed_buy(
                    wallet=w1,
                    tx_hash="0xtx_w1_m6_race",
                    condition_id="0xcond_m6",
                    token_id="tok_m6",
                    outcome="Yes",
                    question="Match 6",
                    wallet_price=0.50,
                    whale_usdc=500.0,
                )
                st_race = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_race["skip_whale_cap"], 2)
                self.assertEqual(st_race["buys"], 5)

                # 4) Adding to an ALREADY-OPEN market (tok_m1) by Whale 1 MUST STILL SUCCEED
                await bot._handle_whale_buy(
                    w1,
                    {
                        "transaction_hash": "0xtx_w1_m1_add",
                        "condition_id": "0xcond_m1",
                        "token_id": "tok_m1",
                        "outcome": "Yes",
                        "title": "Match 1",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                st_add = await bot.db.get_stats("poly_copy")
                self.assertEqual(st_add["buys"], 6)
                self.assertEqual(await bot.db.get_whale_open_positions_count("poly_copy", w1.address), 5)

                # 5) Whale 2 is completely unaffected and can open its own market
                await bot._handle_whale_buy(
                    w2,
                    {
                        "transaction_hash": "0xtx_w2_m1",
                        "condition_id": "0xcond_w2_1",
                        "token_id": "tok_w2_1",
                        "outcome": "TeamA",
                        "title": "Esports 1",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual(await bot.db.get_whale_open_positions_count("poly_copy", w2.address), 1)
                self.assertEqual((await bot.db.get_stats("poly_copy"))["buys"], 7)

                # 6) SELL by Whale 1 works normally and frees a slot for a new 6th market
                await bot._handle_whale_sell(
                    w1,
                    {
                        "transaction_hash": "0xtx_w1_m5_sell",
                        "condition_id": "0xcond_m5",
                        "token_id": "tok_m5",
                        "outcome": "Yes",
                        "title": "Match 5",
                        "price": 0.52,
                        "size": 1000.0,
                        "usdc_size": 520.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual((await bot.db.get_stats("poly_copy"))["sells"], 1)
                self.assertEqual(await bot.db.get_whale_open_positions_count("poly_copy", w1.address), 4)

                # Now Whale 1 can open Match 6!
                await bot._handle_whale_buy(
                    w1,
                    {
                        "transaction_hash": "0xtx_w1_m6_ok",
                        "condition_id": "0xcond_m6",
                        "token_id": "tok_m6",
                        "outcome": "Yes",
                        "title": "Match 6",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                self.assertEqual(await bot.db.get_whale_open_positions_count("poly_copy", w1.address), 5)
                self.assertEqual((await bot.db.get_stats("poly_copy"))["buys"], 8)
            finally:
                await bot.db.close()


class TestPercentAutoCompoundingAndWhaleThrottle(unittest.IsolatedAsyncioTestCase):
    def test_percent_sizing_scales_without_upper_usd_ceiling(self) -> None:
        from bot_poly_copy import compute_copy_sizing
        from shared.sizing_core import compute_effective_equity
        from src.config import BotConfig

        cfg = BotConfig(
            sizing_mode="percent",
            trade_size_pct=0.03,
            max_usd_per_market_pct=0.03,
            max_total_open_pct=0.60,
            min_cash_reserve_pct=0.40,
            min_order_usd=5.0,
            min_order_max_equity_pct=0.05,
            hard_max_order_usd=None,
            max_order_usd=None,
        )

        # Auto-compounding across $200, $400, $1000, $2000, $5000 with NO fixed USD ceiling
        expected = [
            (200.0, 6.0),
            (400.0, 12.0),
            (1000.0, 30.0),
            (2000.0, 60.0),
            (5000.0, 150.0),
        ]
        for eq, exp_usd in expected:
            plan = compute_copy_sizing(eq, cfg)
            self.assertTrue(plan.ok, f"eq={eq} failed: {plan.reason}")
            self.assertAlmostEqual(plan.order_usd, exp_usd, places=2)
            self.assertAlmostEqual(plan.max_total_open_usd, eq * 0.60, places=2)
            self.assertAlmostEqual(plan.min_cash_reserve_usd, eq * 0.40, places=2)

        # Technical floor $5.00 applies at $150 (3% = $4.50 -> $5.00 <= 5% * $150 = $7.50)
        plan_150 = compute_copy_sizing(150.0, cfg)
        self.assertTrue(plan_150.ok)
        self.assertAlmostEqual(plan_150.order_usd, 5.0, places=2)

        # Guard skips entry if $5.00 > 5% * effective_equity (e.g. $90 -> 5% = $4.50)
        plan_90 = compute_copy_sizing(90.0, cfg)
        self.assertFalse(plan_90.ok)
        self.assertIn("min_order_exceeds", plan_90.reason)

        # effective_equity = min(realized_equity, mtm_equity)
        self.assertAlmostEqual(compute_effective_equity(120.0, 80.0, 110.0), 200.0)  # ignores MTM spike
        self.assertAlmostEqual(compute_effective_equity(120.0, 80.0, 50.0), 170.0)   # shrinks on MTM DD

    def test_whale_cap_log_throttle_per_whale_and_condition(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig

        bot = PolyCopyBot(BotConfig(whale_cap_log_throttle_sec=1200.0))
        ok1, sup1 = bot._should_log_whale_cap("0xCornboy", "0xCond1", now_mono=1000.0)
        self.assertTrue(ok1)
        self.assertEqual(sup1, 0)

        # Repeated spam within 20 min window is suppressed (counts preserved)
        ok2, sup2 = bot._should_log_whale_cap("0xCornboy", "0xCond1", now_mono=1005.0)
        ok3, sup3 = bot._should_log_whale_cap("0xCornboy", "0xCond1", now_mono=1010.0)
        self.assertFalse(ok2)
        self.assertEqual(sup2, 1)
        self.assertFalse(ok3)
        self.assertEqual(sup3, 2)

        # Different condition_id logs independently
        ok_other, sup_other = bot._should_log_whale_cap("0xCornboy", "0xCond2", now_mono=1010.0)
        self.assertTrue(ok_other)
        self.assertEqual(sup_other, 0)

        # After throttle window expires, logs again and reports suppressed count
        ok4, sup4 = bot._should_log_whale_cap("0xCornboy", "0xCond1", now_mono=2201.0)
        self.assertTrue(ok4)
        self.assertEqual(sup4, 2)


if __name__ == "__main__":
    unittest.main()


class TestCrossBotOppositeGuard(unittest.IsolatedAsyncioTestCase):
    async def test_cross_bot_opposite_blocks_opposite_allows_same_token(self) -> None:
        import sqlite3
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            sport_db = Path(tmpdir) / "sim_sport.db"
            conn = sqlite3.connect(sport_db)
            conn.executescript(
                """
                CREATE TABLE positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot_id TEXT, condition_id TEXT, token_id TEXT, outcome TEXT, status TEXT
                );
                INSERT INTO positions (bot_id, condition_id, token_id, outcome, status)
                VALUES ('poly_sport', '0xcond_nba_xbot', 'tok_celtics', 'Celtics', 'OPEN');
                """
            )
            conn.commit()
            conn.close()

            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                sibling_sport_db_path=str(sport_db),
                reaction_delay_sec=0.0,
                trade_size_usd=60.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-13")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeCrossAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, _tid: str) -> dict[str, list[dict[str, str]]]:
                        return {
                            "asks": [{"price": "0.50", "size": "500"}],
                            "bids": [{"price": "0.49", "size": "500"}],
                        }

                bot.api = _FakeCrossAPI()  # type: ignore[assignment]
                w = TrackedWallet("0x054900000000000000000000000000000000c052", "COMEONDUDE", True, 0)

                # 1) Opposite token (Nets vs poly_sport's Celtics) -> HARD BLOCK pre-delay
                await bot._handle_whale_buy(
                    w,
                    {
                        "transaction_hash": "0xtx_xbot_opp_1",
                        "condition_id": "0xcond_nba_xbot",
                        "token_id": "tok_nets",
                        "outcome": "Nets",
                        "title": "Celtics vs. Nets",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                st1 = await bot.db.get_stats("poly_copy")
                self.assertEqual(st1["skip_cross_bot_opposite"], 1)
                self.assertEqual(st1["buys"], 0)

                # 2) Post-delay race check also blocks opposite token
                await bot._execute_delayed_buy(
                    wallet=w,
                    tx_hash="0xtx_xbot_opp_2",
                    condition_id="0xcond_nba_xbot",
                    token_id="tok_nets",
                    outcome="Nets",
                    question="Celtics vs. Nets",
                    wallet_price=0.50,
                    whale_usdc=500.0,
                )
                st2 = await bot.db.get_stats("poly_copy")
                self.assertEqual(st2["skip_cross_bot_opposite"], 2)
                self.assertEqual(st2["buys"], 0)

                # 3) Same token (Celtics == poly_sport's Celtics) from a directional (non-MM) whale -> ALLOWED!
                # (Note: w just bought Nets on 0xcond_nba_xbot milliseconds ago, so w buying Celtics is now
                # intentionally blocked by P0-1 bilateral MM guard; use w_same for directional same-side entry.)
                w_same = TrackedWallet("0x934a00000000000000000000000000000000a684", "Richidd", True, 0)
                await bot._handle_whale_buy(
                    w_same,
                    {
                        "transaction_hash": "0xtx_xbot_same",
                        "condition_id": "0xcond_nba_xbot",
                        "token_id": "tok_celtics",
                        "outcome": "Celtics",
                        "title": "Celtics vs. Nets",
                        "price": 0.50,
                        "usdc_size": 500.0,
                    },
                )
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))
                st3 = await bot.db.get_stats("poly_copy")
                self.assertEqual(st3["buys"], 1)
                self.assertEqual(st3["skip_cross_bot_opposite"], 2)
            finally:
                await bot.db.close()


class TestMarketCapAndDedupProtection(unittest.IsolatedAsyncioTestCase):
    async def test_split_fill_dedup_and_atomic_race_prevents_double_buy(self) -> None:
        """Reproduces Dec 14 01:51 Limousin Celtics split-fill: 2 fills in same second -> strictly 1 BUY."""
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_bots.db"),
                reaction_delay_sec=0.05,
                trade_size_usd=40.0,
                max_buys_per_market=2,
                max_usd_per_market=80.0,
                market_dedup_cooldown_sec=90.0,
                max_days_to_resolution=30.0,
            )
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 2000.0, "2026-12-14")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeBookAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, _token_id: str) -> dict[str, list[dict[str, str]]]:
                        return {
                            "asks": [{"price": "0.46", "size": "1000"}],
                            "bids": [{"price": "0.45", "size": "1000"}],
                        }

                bot.api = _FakeBookAPI()  # type: ignore[assignment]
                limousin = TrackedWallet("0x32bb3f0f842da76d3c3bba7d6d76376334733c1a", "Limousin · Спорт", True, 0)

                # Two split fills of the same whale order arrive in the exact same second
                ev1 = {
                    "transaction_hash": "0xtx_celtics_split_1",
                    "condition_id": "0xcond_celtics",
                    "token_id": "tok_celtics",
                    "outcome": "Celtics",
                    "title": "Spread: Celtics (-8.5)",
                    "price": 0.46,
                    "usdc_size": 531.60,
                }
                ev2 = {
                    "transaction_hash": "0xtx_celtics_split_2",
                    "condition_id": "0xcond_celtics",
                    "token_id": "tok_celtics",
                    "outcome": "Celtics",
                    "title": "Spread: Celtics (-8.5)",
                    "price": 0.46,
                    "usdc_size": 605.83,
                }

                await bot._handle_whale_buy(limousin, ev1)
                await bot._handle_whale_buy(limousin, ev2)
                if bot._bg_tasks:
                    await asyncio.gather(*list(bot._bg_tasks))

                st = await bot.db.get_stats("poly_copy")
                self.assertEqual(st["buys"], 1)
                self.assertEqual(st["skip_dedup_cooldown"], 1)
                bstate = await bot.db.get_bot_state("poly_copy")
                assert bstate is not None
                self.assertAlmostEqual(bstate.cash_usd, 1960.0, places=2)

                # Direct concurrent _execute_delayed_buy calls (bypassing pre-delay) ALSO deduplicated atomically!
                await asyncio.gather(
                    bot._execute_delayed_buy(
                        limousin, "0xtx_celtics_direct_1", "0xcond_celtics", "tok_celtics", "Celtics", "Spread: Celtics (-8.5)", 0.46, 500.0
                    ),
                    bot._execute_delayed_buy(
                        limousin, "0xtx_celtics_direct_2", "0xcond_celtics", "tok_celtics", "Celtics", "Spread: Celtics (-8.5)", 0.46, 500.0
                    ),
                )
                st2 = await bot.db.get_stats("poly_copy")
                self.assertEqual(st2["buys"], 1)
                self.assertEqual(st2["skip_dedup_cooldown"], 3)
                bstate2 = await bot.db.get_bot_state("poly_copy")
                assert bstate2 is not None
                self.assertAlmostEqual(bstate2.cash_usd, 1960.0, places=2)
            finally:
                await bot.db.close()

    async def test_max_buys_per_market_and_auto_2x_usd_cap(self) -> None:
        """Verifies max_buys_per_market=2 and max_usd_per_market auto-scaling (2*base_stake: $5 -> $10)."""
        from bot_poly_copy import PolyCopyBot
        from src.db import TrackedWallet

        with tempfile.TemporaryDirectory() as tmpdir:
            # Live-like micro config: trade_size_usd=$5, max_usd_per_market=None -> auto $10 cap!
            cfg = BotConfig(
                bot_id="poly_copy",
                db_path=str(Path(tmpdir) / "sim_live_cap.db"),
                reaction_delay_sec=0.0,
                initial_balance_usd=200.0,
                trade_size_usd=5.0,
                max_buys_per_market=2,
                max_usd_per_market=None,
                market_dedup_cooldown_sec=0.0,
                max_total_open_usd=140.0,
                min_cash_reserve_usd=40.0,
                max_days_to_resolution=30.0,
            )
            self.assertAlmostEqual(cfg.effective_max_usd_per_market, 10.0)
            bot = PolyCopyBot(cfg)
            await bot.db.connect()
            try:
                await bot.db.ensure_bot_state(cfg.bot_id, 200.0, "2026-12-14")
                end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")

                class _FakeBookAPI:
                    async def get_market_end_date(self, _cid: str) -> str:
                        return end_soon

                    async def get_orderbook(self, _token_id: str) -> dict[str, list[dict[str, str]]]:
                        return {"asks": [{"price": "0.50", "size": "500"}], "bids": [{"price": "0.49", "size": "500"}]}

                bot.api = _FakeBookAPI()  # type: ignore[assignment]
                corgii = TrackedWallet("0x79ae097215202b5d01f98e4479fb219102469a4a", "CORGII · Киберспорт", True, 0)

                for idx in range(1, 5):
                    await bot._handle_whale_buy(
                        corgii,
                        {
                            "transaction_hash": f"0xtx_dota_{idx}",
                            "condition_id": "0xcond_dota_g3",
                            "token_id": "tok_liquid",
                            "outcome": "Team Liquid",
                            "title": "Dota 2: Game 3",
                            "price": 0.50,
                            "usdc_size": 1000.0,
                        },
                    )
                    if bot._bg_tasks:
                        await asyncio.gather(*list(bot._bg_tasks))

                st = await bot.db.get_stats("poly_copy")
                self.assertEqual(st["buys"], 2)
                self.assertEqual(st["skip_market_cap"], 2)
                self.assertEqual(await bot.db.get_market_open_buy_count("poly_copy", "0xcond_dota_g3"), 2)
                self.assertAlmostEqual(await bot.db.get_market_open_cost("poly_copy", "0xcond_dota_g3"), 10.0, places=2)
                bstate = await bot.db.get_bot_state("poly_copy")
                assert bstate is not None
                self.assertAlmostEqual(bstate.cash_usd, 190.0, places=2)
            finally:
                await bot.db.close()
