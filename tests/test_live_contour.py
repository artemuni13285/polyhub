"""Unit tests for Live Contour: shared/clob_executor.py, dust-SELL guard, and weather city exposure cap."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from cryptography.fernet import Fernet

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bot_poly_copy import evaluate_sell_slippage, plan_sell_execution
from shared.clob_executor import (
    ClobExecutor,
    ClobExecutorConfig,
    LiveCredentials,
    load_live_credentials,
    mask_proxy_url,
    resolve_execution_mode,
    snap_price_to_tick,
)

# Import poly_weather modules via isolated path helper
WEATHER_ROOT = REPO_ROOT / "poly_weather"


def _load_weather_modules():
    import importlib.util

    # Temporarily prioritize poly_weather so `from src...` resolves cleanly inside poly_weather
    orig_path = list(sys.path)
    orig_src = {k: v for k, v in sys.modules.items() if k == "src" or k.startswith("src.")}
    for k in list(orig_src.keys()):
        sys.modules.pop(k, None)
    sys.path.insert(0, str(WEATHER_ROOT))
    try:
        from src.config import BotConfig as WeatherBotConfig
        from src.db import WeatherDB
        from src.sizing import evaluate_side_entry

        return WeatherBotConfig, WeatherDB, evaluate_side_entry
    finally:
        sys.path[:] = orig_path
        for k in [k for k in sys.modules if k == "src" or k.startswith("src.")]:
            sys.modules.pop(k, None)
        sys.modules.update(orig_src)


class TestClobExecutor(unittest.TestCase):
    def test_resolve_execution_mode_fail_safe_dry_run_default(self) -> None:
        self.assertEqual(resolve_execution_mode("PAPER", env_mode="PAPER", live_dry_run_env="true"), "PAPER")
        # Even if MICRO_LIVE is requested, LIVE_DRY_RUN=true forces LIVE_DRY_RUN!
        self.assertEqual(
            resolve_execution_mode("MICRO_LIVE", env_mode="MICRO_LIVE", live_dry_run_env="true"),
            "LIVE_DRY_RUN",
        )
        self.assertEqual(
            resolve_execution_mode("LIVE", env_mode="LIVE", live_dry_run_env=""),
            "LIVE_DRY_RUN",
        )
        # Only explicit LIVE_DRY_RUN=false unlocks MICRO_LIVE
        self.assertEqual(
            resolve_execution_mode("MICRO_LIVE", env_mode="MICRO_LIVE", live_dry_run_env="false"),
            "MICRO_LIVE",
        )

    def test_tick_snapping_and_proxy_masking(self) -> None:
        self.assertEqual(snap_price_to_tick(0.5432, 0.01, "BUY"), 0.54)
        self.assertEqual(snap_price_to_tick(0.5462, 0.01, "BUY"), 0.55)
        self.assertEqual(snap_price_to_tick(0.5499, 0.01, "SELL"), 0.54)
        self.assertEqual(snap_price_to_tick(0.999, 0.01, "BUY"), 0.99)
        self.assertEqual(snap_price_to_tick(0.001, 0.01, "SELL"), 0.01)
        self.assertEqual(
            mask_proxy_url("http://user:supersecret@198.51.100.10:31280"),
            "http://***@198.51.100.10:31280",
        )

    def test_dry_run_validates_order_and_never_calls_post_order(self) -> None:
        mock_client = MagicMock()
        seen_proxies: list[str | None] = []

        async def fake_geoblock(px: str | None) -> dict:
            seen_proxies.append(px)
            return {"blocked": False, "ip": "185.10.20.30", "country": "LV", "region": "Riga"}

        proxy = "http://rigauser:secretpass@198.51.100.42:31280"
        ex = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="LIVE_DRY_RUN",
                proxy_url=proxy,
                require_proxy=True,
                min_shares=5.0,
                max_order_usd=10.0,
            ),
            clob_client=mock_client,
            geoblock_fetcher=fake_geoblock,
        )

        res = asyncio.run(
            ex.place_order(
                token_id="12345678901234567890",
                side="BUY",
                price=0.504,
                size_usd=5.0,
                order_type="FOK",
                market_label="Test Market",
            )
        )
        self.assertTrue(res.ok)
        self.assertTrue(res.dry_run)
        self.assertEqual(res.status, "DRY_RUN_VALIDATED")
        self.assertEqual(res.limit_price, 0.50)
        self.assertAlmostEqual(res.shares, 10.0, places=3)
        self.assertEqual(seen_proxies, [proxy])
        self.assertEqual(res.payload["proxy"], "http://***@198.51.100.42:31280")
        self.assertNotIn("secretpass", json.dumps(res.payload))
        # CRITICAL: post_order MUST NEVER be invoked in LIVE_DRY_RUN!
        self.assertEqual(mock_client.post_order.call_count, 0)

    def test_clob_min_5_shares_guard(self) -> None:
        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "1.2.3.4", "country": "LV", "region": ""}

        ex = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="LIVE_DRY_RUN",
                proxy_url="http://127.0.0.1:8888",
                min_shares=5.0,
                max_order_usd=10.0,
            ),
            geoblock_fetcher=ok_geo,
        )

        # $2.00 at $0.50 = 4.0 shares < 5.0 -> REJECTED
        bad = asyncio.run(ex.place_order("tok1", "BUY", 0.50, 2.0, "FOK"))
        self.assertFalse(bad.ok)
        self.assertEqual(bad.reason, "SKIP_MIN_SIZE")
        self.assertLess(bad.shares, 5.0)

        # $5.00 at $0.89 = 5.618 shares >= 5.0 -> VALIDATED
        good = asyncio.run(ex.place_order("tok1", "BUY", 0.89, 5.0, "FOK"))
        self.assertTrue(good.ok)
        self.assertGreaterEqual(good.shares, 5.0)

    def test_proxy_required_and_geoblock_triggers_kill_switch(self) -> None:
        # Missing proxy rejected when require_proxy=True
        ex_no_proxy = ClobExecutor(
            ClobExecutorConfig(execution_mode="LIVE_DRY_RUN", proxy_url="", require_proxy=True)
        )
        res = asyncio.run(ex_no_proxy.place_order("tok1", "BUY", 0.50, 5.0, "FOK"))
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "PROXY_REQUIRED")

        # Blocked geoblock triggers immediate Kill-Switch
        async def blocked_geo(_px: str | None) -> dict:
            return {"blocked": True, "ip": "5.5.5.5", "country": "US", "region": "NY"}

        ex_blocked = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="LIVE_DRY_RUN",
                proxy_url="http://user:pw@1.2.3.4:3128",
                require_proxy=True,
            ),
            geoblock_fetcher=blocked_geo,
        )
        res2 = asyncio.run(ex_blocked.place_order("tok1", "BUY", 0.50, 5.0, "FOK"))
        self.assertFalse(res2.ok)
        self.assertEqual(res2.reason, "PROXY_GEOBLOCK_FAILED")
        self.assertTrue(res2.kill_switch_triggered)
        self.assertTrue(ex_blocked.kill_switch_triggered)

    def test_micro_live_submits_and_reconciles_and_trips_on_5_errors(self) -> None:
        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "1.2.3.4", "country": "LV", "region": ""}

        # 1. Success path with mock CLOB client
        mock_ok = MagicMock()
        mock_ok.create_order.return_value = {"signed": True}
        mock_ok.post_order.return_value = {"orderID": "ord_live_999", "status": "MATCHED", "success": True}
        mock_ok.get_order.return_value = {
            "status": "MATCHED",
            "size_matched": "10.0",
            "original_size": "10.0",
            "price": "0.50",
        }
        ex_ok = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="MICRO_LIVE",
                proxy_url="http://127.0.0.1:8888",
                max_consecutive_errors=5,
            ),
            credentials=LiveCredentials(
                wallet_address="0x" + "a" * 40,
                private_key="b" * 64,
                api_key="k",
                api_secret="s",
                api_passphrase="p",
                proxy_url="http://127.0.0.1:8888",
            ),
            clob_client=mock_ok,
            geoblock_fetcher=ok_geo,
        )
        res = asyncio.run(ex_ok.place_order("tok_live", "BUY", 0.50, 5.0, "FOK"))
        self.assertTrue(res.ok)
        self.assertFalse(res.dry_run)
        self.assertEqual(res.order_id, "ord_live_999")
        self.assertEqual(mock_ok.post_order.call_count, 1)

        # 2. 5 consecutive CLOB errors trigger Kill-Switch
        mock_fail = MagicMock()
        mock_fail.create_order.return_value = {"signed": True}
        mock_fail.post_order.side_effect = RuntimeError("clob 503 unavailable")
        ex_fail = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="MICRO_LIVE",
                proxy_url="http://127.0.0.1:8888",
                max_consecutive_errors=5,
            ),
            clob_client=mock_fail,
            geoblock_fetcher=ok_geo,
        )
        for i in range(4):
            r = asyncio.run(ex_fail.place_order("tok_live", "BUY", 0.50, 5.0, "FOK"))
            self.assertFalse(r.ok)
            self.assertFalse(r.kill_switch_triggered, f"should not trip on error #{i + 1}")
        r5 = asyncio.run(ex_fail.place_order("tok_live", "BUY", 0.50, 5.0, "FOK"))
        self.assertFalse(r5.ok)
        self.assertTrue(r5.kill_switch_triggered)

    def test_vault_credential_loading_never_leaks_secrets_in_repr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            key = Fernet.generate_key()
            f = Fernet(key)
            key_path = root / ".vault_key"
            key_path.write_bytes(key)
            db_path = root / "users.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE wallet_configs (
                    user_id INTEGER PRIMARY KEY,
                    wallet_address TEXT,
                    proxy_url_enc TEXT,
                    clob_api_key_enc TEXT,
                    clob_api_secret_enc TEXT,
                    clob_api_passphrase_enc TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO wallet_configs VALUES (1, ?, ?, ?, ?, ?)",
                (
                    "0x1111111111111111111111111111111111111111",
                    f.encrypt(b"http://u:topsecret@10.0.0.1:3128").decode("ascii"),
                    f.encrypt(b"ak_live_secret").decode("ascii"),
                    f.encrypt(b"as_live_secret").decode("ascii"),
                    f.encrypt(b"ap_live_secret").decode("ascii"),
                ),
            )
            conn.commit()
            conn.close()

            sec_dir = root / "secrets"
            sec_dir.mkdir()
            (sec_dir / "wallet_private_key.enc").write_text(
                f.encrypt(("0x" + "12" * 32).encode("utf-8")).decode("ascii"),
                encoding="utf-8",
            )

            creds = load_live_credentials(
                vault_db_path=db_path,
                vault_key_path=key_path,
                secrets_dir=sec_dir,
                proxy_env_path=root / "missing.env",
            )
            self.assertTrue(creds.has_private_key)
            self.assertTrue(creds.has_l2_credentials)
            self.assertEqual(creds.api_key, "ak_live_secret")
            self.assertNotIn("topsecret", repr(creds))
            self.assertNotIn("ak_live_secret", repr(creds))
            self.assertNotIn("121212", repr(creds))


class TestDustSellAndSlippageGuard(unittest.TestCase):
    def test_dust_sell_skip_below_50pct(self) -> None:
        # 5% sell on an 8-share ($5) position = 0.4 shares < 5 -> SKIP_SELL_DUST
        plan = plan_sell_execution(pos_shares=8.0, sell_ratio=0.05, min_shares=5.0, enforce_dust_guard=True)
        self.assertEqual(plan.action, "SKIP_SELL_DUST")
        self.assertEqual(plan.shares_to_sell, 0.0)
        self.assertFalse(plan.close_completely)

    def test_dust_sell_upgrades_to_full_exit_at_50pct_or_above(self) -> None:
        # 55% sell on an 8-share position = 4.4 shares < 5, ratio >= 50% -> close 100% (8.0 shares)
        plan = plan_sell_execution(pos_shares=8.0, sell_ratio=0.55, min_shares=5.0, enforce_dust_guard=True)
        self.assertEqual(plan.action, "SELL")
        self.assertAlmostEqual(plan.shares_to_sell, 8.0)
        self.assertTrue(plan.close_completely)

    def test_remainder_dust_upgrades_to_full_exit(self) -> None:
        # 65% sell on 8 shares = 5.2 shares, leaves 2.8 dust shares < 5 -> close 100%
        plan = plan_sell_execution(pos_shares=8.0, sell_ratio=0.65, min_shares=5.0, enforce_dust_guard=True)
        self.assertEqual(plan.action, "SELL")
        self.assertAlmostEqual(plan.shares_to_sell, 8.0)
        self.assertTrue(plan.close_completely)

    def test_valid_partial_sell_preserves_partial_ratio(self) -> None:
        # 50% sell on 20 shares = 10 sold, 10 remaining (both >= 5) -> partial sell
        plan = plan_sell_execution(pos_shares=20.0, sell_ratio=0.50, min_shares=5.0, enforce_dust_guard=True)
        self.assertEqual(plan.action, "SELL")
        self.assertAlmostEqual(plan.shares_to_sell, 10.0)
        self.assertFalse(plan.close_completely)

    def test_position_below_5_shares_skipped_as_dust(self) -> None:
        plan = plan_sell_execution(pos_shares=4.2, sell_ratio=1.0, min_shares=5.0, enforce_dust_guard=True)
        self.assertEqual(plan.action, "SKIP_SELL_DUST")

    def test_sell_slippage_never_blocks_emergency_crash_to_zero(self) -> None:
        # Normal non-emergency high slippage logs warning (allowed by default, blocked if strict)
        allow_def, warn_def, _ = evaluate_sell_slippage(7.0, 0.45, 0.49, max_sell_slippage_pct=5.0, block_non_emergency=False)
        self.assertTrue(allow_def)
        self.assertTrue(warn_def)

        allow_strict, warn_strict, _ = evaluate_sell_slippage(7.0, 0.45, 0.49, max_sell_slippage_pct=5.0, block_non_emergency=True)
        self.assertFalse(allow_strict)
        self.assertTrue(warn_strict)

        # Emergency exit toward zero (vwap=0.06) MUST NOT be blocked even in strict mode!
        allow_em, warn_em, note_em = evaluate_sell_slippage(40.0, 0.06, 0.10, max_sell_slippage_pct=5.0, block_non_emergency=True)
        self.assertTrue(allow_em)
        self.assertTrue(warn_em)
        self.assertIn("emergency", note_em)


class TestWeatherCityTotalExposureCap(unittest.TestCase):
    def test_max_city_total_exposure_blocks_and_caps_cleanly(self) -> None:
        WeatherBotConfig, WeatherDB, evaluate_side_entry = _load_weather_modules()
        cfg = WeatherBotConfig(
            initial_balance_usd=200.0,
            kelly_fraction=0.10,
            min_position_usd=5.0,
            max_position_usd=6.0,
            max_event_exposure_usd=6.0,
            max_city_total_exposure_usd=12.0,
            max_total_exposure_usd=120.0,
            min_cash_reserve_usd=80.0,
            min_vwap_price=0.25,
            max_vwap_price=0.82,
        )
        book = {
            "bids": [{"price": "0.48", "size": "200"}],
            "asks": [{"price": "0.50", "size": "200"}],
        }

        # 1. Existing city exposure $12 (2x $6 across +0d/+1d) -> BLOCKED on +2d with city_total_exposure_cap
        blocked = evaluate_side_entry(
            book=book,
            p_side=0.70,
            current_equity_usd=200.0,
            cash_usd=188.0,
            current_event_exposure_usd=0.0,
            current_total_exposure_usd=12.0,
            cfg=cfg,
            horizon_days=2,
            current_city_exposure_usd=12.0,
        )
        self.assertFalse(blocked.eligible)
        self.assertEqual(blocked.action, "SKIP_FILTER")
        self.assertIn("city_total_exposure_cap", blocked.reason)

        # 2. Existing city exposure $6.50 -> caps new position at $5.50 (<= $12 total, >= $5 min)
        capped = evaluate_side_entry(
            book=book,
            p_side=0.70,
            current_equity_usd=200.0,
            cash_usd=193.5,
            current_event_exposure_usd=0.0,
            current_total_exposure_usd=6.5,
            cfg=cfg,
            horizon_days=1,
            current_city_exposure_usd=6.5,
        )
        self.assertTrue(capped.eligible)
        self.assertLessEqual(capped.size_usd, 5.5)
        self.assertGreaterEqual(capped.size_usd, 5.0)
        self.assertGreaterEqual(capped.shares, 5.0)

        # 3. Different city with $0 exposure -> capped cleanly in [$5.00, $6.00]
        other_city = evaluate_side_entry(
            book=book,
            p_side=0.70,
            current_equity_usd=200.0,
            cash_usd=188.0,
            current_event_exposure_usd=0.0,
            current_total_exposure_usd=12.0,
            cfg=cfg,
            horizon_days=1,
            current_city_exposure_usd=0.0,
        )
        self.assertTrue(other_city.eligible)
        self.assertGreaterEqual(other_city.size_usd, 5.0)
        self.assertLessEqual(other_city.size_usd, 6.0)

    def test_live_weather_config_5_to_6_corridor_and_clob_min_shares(self) -> None:
        WeatherBotConfig, _, evaluate_side_entry = _load_weather_modules()
        cfg_path = REPO_ROOT / "live" / "config.weather.live.json"
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["execution_mode"], "LIVE_DRY_RUN")
        self.assertEqual(raw["initial_balance_usd"], 200.0)
        self.assertEqual(raw["sizing_mode"], "percent")
        self.assertAlmostEqual(raw["min_position_pct"], 0.025)
        self.assertAlmostEqual(raw["max_position_pct"], 0.03)
        self.assertAlmostEqual(raw["max_event_exposure_pct"], 0.03)
        self.assertAlmostEqual(raw["max_city_total_exposure_pct"], 0.06)
        self.assertAlmostEqual(raw["max_total_exposure_pct"], 0.60)
        self.assertAlmostEqual(raw["min_cash_reserve_pct"], 0.40)
        self.assertEqual(raw["min_order_usd"], 5.0)
        self.assertIsNone(raw["hard_max_order_usd"])
        self.assertEqual(raw["horizons_days"], [1, 2])
        self.assertAlmostEqual(raw["sigma_floor_0d_c"], 0.8)
        self.assertAlmostEqual(raw["sigma_floor_0d_f"], 1.4)
        self.assertAlmostEqual(raw["nowcast_far_weight"], 0.15)
        self.assertEqual(raw["nowcast_min_local_hour"], 11)
        self.assertAlmostEqual(raw["max_net_edge_0d_metar"], 0.25)
        self.assertAlmostEqual(raw["min_no_vwap_price"], 0.50)
        self.assertAlmostEqual(raw["max_no_vwap_price"], 0.70)
        self.assertEqual(raw["max_positions_per_region_day"], 1)
        self.assertEqual(raw["forecast_cache_ttl_seconds"], 10800)
        self.assertAlmostEqual(raw["mtm_drawdown_stop_pct"], 0.18)
        self.assertEqual(raw["min_vwap_price"], 0.25)
        self.assertEqual(raw["max_vwap_price"], 0.82)
        self.assertEqual(raw["kill_switch"]["max_daily_loss_pct"], 0.15)
        self.assertEqual(raw["kill_switch"]["max_drawdown_pct"], 0.20)

        # Verify live_poly_copy config guardrails ($200 bank, 3% auto-compounding, no USD ceiling, 5 active whales)
        copy_cfg_path = REPO_ROOT / "live" / "config.copy.live.json"
        copy_raw = json.loads(copy_cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(copy_raw["execution_mode"], "LIVE_DRY_RUN")
        self.assertEqual(copy_raw["initial_balance_usd"], 200.0)
        self.assertEqual(copy_raw["sizing_mode"], "percent")
        self.assertAlmostEqual(copy_raw["trade_size_pct"], 0.03)
        self.assertAlmostEqual(copy_raw["max_usd_per_market_pct"], 0.03)
        self.assertEqual(copy_raw["max_buys_per_market"], 1)
        self.assertEqual(copy_raw["max_open_positions_per_whale"], 4)
        self.assertEqual(copy_raw["min_order_usd"], 5.0)
        self.assertIsNone(copy_raw["hard_max_order_usd"])
        self.assertAlmostEqual(copy_raw["max_total_open_pct"], 0.60)
        self.assertAlmostEqual(copy_raw["min_cash_reserve_pct"], 0.40)
        self.assertEqual(copy_raw["max_days_to_resolution"], 2)
        self.assertEqual(copy_raw["max_whale_price"], 0.82)
        self.assertEqual(copy_raw["daily_loss_limit_pct"], 15.0)
        self.assertEqual(copy_raw["max_drawdown_pct"], 20.0)
        active_labels = {
            w["label"].split(" · ")[0]
            for w in copy_raw["tracked_wallets"]
            if w.get("is_active")
        }
        self.assertEqual(active_labels, {"Richidd", "LuckyLoo", "Limousin", "cornboy", "CORGII"})
        gets = next(w for w in copy_raw["tracked_wallets"] if "GetsOnBase" in w["label"])
        self.assertFalse(gets["is_active"])

        # Worst-case upper bound price 0.82 with $5-$6 stake at $200 MUST still satisfy Polymarket CLOB >= 5 shares
        cfg = WeatherBotConfig(
            initial_balance_usd=raw["initial_balance_usd"],
            kelly_fraction=raw["kelly_fraction"],
            sizing_mode=raw["sizing_mode"],
            min_position_pct=raw["min_position_pct"],
            max_position_pct=raw["max_position_pct"],
            max_event_exposure_pct=raw["max_event_exposure_pct"],
            max_city_total_exposure_pct=raw["max_city_total_exposure_pct"],
            max_total_exposure_pct=raw["max_total_exposure_pct"],
            min_cash_reserve_pct=raw["min_cash_reserve_pct"],
            min_order_usd=raw["min_order_usd"],
            hard_max_order_usd=raw["hard_max_order_usd"],
            min_vwap_price=raw["min_vwap_price"],
            max_vwap_price=raw["max_vwap_price"],
            taker_fee_rate=raw["taker_fee_rate"],
        )
        high_price_book = {
            "bids": [{"price": "0.78", "size": "200"}],
            "asks": [{"price": "0.82", "size": "200"}],
        }
        ev = evaluate_side_entry(
            book=high_price_book,
            p_side=0.95,
            current_equity_usd=200.0,
            cash_usd=200.0,
            current_event_exposure_usd=0.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
            horizon_days=1,
            current_city_exposure_usd=0.0,
        )
        self.assertTrue(ev.eligible)
        self.assertGreaterEqual(ev.size_usd, 5.0)
        self.assertLessEqual(ev.size_usd, 6.0)
        # Even at vwap=0.82 (eff=0.83025), $5/$6 yields >= 6.02 shares >= 5 CLOB minimum
        self.assertGreaterEqual(ev.shares, 5.0)

    def test_weather_db_city_exposure_summary_sums_open_dates(self) -> None:
        _, WeatherDB, _ = _load_weather_modules()

        async def _run() -> dict[str, float]:
            with tempfile.TemporaryDirectory() as td:
                db = WeatherDB(Path(td) / "live_weather.db")
                await db.connect()
                await db.init_bot_state("live_poly_weather", 200.0)
                await db.open_position_and_log_buy(
                    bot_id="live_poly_weather",
                    event_slug="london-2026-12-14",
                    condition_id="cid1",
                    city="London",
                    station_icao="EGLL",
                    target_date="2026-12-14",
                    horizon_days=0,
                    bucket_label="10-11°C",
                    side="NO",
                    token_id="tok1",
                    shares=11.85,
                    entry_vwap=0.50,
                    effective_price=0.50625,
                    model_prob=0.70,
                    edge_at_entry=0.19,
                    cost_usd=6.0,
                    fee_usd=0.075,
                    ensemble_mean=9.0,
                    ensemble_std=1.3,
                    note="exec=dry_run",
                    execution_status="dry_run",
                )
                await db.open_position_and_log_buy(
                    bot_id="live_poly_weather",
                    event_slug="london-2026-12-15",
                    condition_id="cid2",
                    city="London",
                    station_icao="EGLL",
                    target_date="2026-12-15",
                    horizon_days=1,
                    bucket_label="10-11°C",
                    side="NO",
                    token_id="tok2",
                    shares=11.85,
                    entry_vwap=0.50,
                    effective_price=0.50625,
                    model_prob=0.70,
                    edge_at_entry=0.19,
                    cost_usd=6.0,
                    fee_usd=0.075,
                    ensemble_mean=9.0,
                    ensemble_std=1.2,
                    note="exec=dry_run",
                    execution_status="dry_run",
                )
                summary = await db.get_city_exposure_summary("live_poly_weather")
                # Also verify execution_status='dry_run' persisted
                async with db.conn.execute("SELECT execution_status FROM positions") as cur:
                    statuses = [r[0] for r in await cur.fetchall()]
                await db.close()
                self.assertEqual(statuses, ["dry_run", "dry_run"])
                return summary

        city_map = asyncio.run(_run())
        self.assertAlmostEqual(city_map.get("london", 0.0), 12.0)


class TestClobPercentGuardrails(unittest.TestCase):
    def test_clob_executor_scales_with_percent_guardrail_without_usd_cap(self) -> None:
        import sqlite3
        from shared.clob_executor import load_wallet_guardrails

        async def _ok_geo(_px: str | None) -> dict[str, Any]:
            return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"}

        # Verify load_wallet_guardrails reads % columns from users.db
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "users.db"
            conn = sqlite3.connect(str(db_p))
            conn.execute(
                """
                CREATE TABLE wallet_configs (
                    user_id INTEGER PRIMARY KEY,
                    max_trade_pct REAL NOT NULL,
                    daily_stop_loss_pct REAL NOT NULL,
                    max_utilization_pct REAL NOT NULL
                )
                """
            )
            conn.execute("INSERT INTO wallet_configs VALUES (1, 3.0, 15.0, 60.0)")
            conn.commit()
            conn.close()

            g = load_wallet_guardrails(vault_db_path=db_p)
            self.assertEqual(g.source, "vault_db")
            self.assertAlmostEqual(g.max_trade_pct, 3.0)
            self.assertAlmostEqual(g.daily_stop_loss_pct, 15.0)
            self.assertAlmostEqual(g.max_utilization_pct, 60.0)

        ex = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="LIVE_DRY_RUN",
                proxy_url="http://user:pass@31.58.78.4:31280",
                min_shares=5.0,
                min_order_usd=5.0,
                max_order_usd=None,
                max_order_pct=3.0,
                min_order_max_equity_pct=0.05,
            ),
            geoblock_fetcher=_ok_geo,
        )

        # $6 at $200, $12 at $400, $30 at $1000, $60 at $2000, $150 at $5000 all ALLOWED
        for eq, stake in [(200.0, 6.0), (400.0, 12.0), (1000.0, 30.0), (2000.0, 60.0), (5000.0, 150.0)]:
            res = asyncio.run(
                ex.place_order(
                    token_id="tok_scale",
                    side="BUY",
                    price=0.50,
                    size_usd=stake,
                    effective_equity_usd=eq,
                )
            )
            self.assertTrue(res.ok, f"eq={eq} stake={stake} failed: {res.reason} {res.error}")
            self.assertTrue(res.dry_run)

        # Exceeding 3% at $200 ($8 > $6) rejected by % guardrail
        over = asyncio.run(
            ex.place_order(
                token_id="tok_over",
                side="BUY",
                price=0.50,
                size_usd=8.0,
                effective_equity_usd=200.0,
            )
        )
        self.assertFalse(over.ok)
        self.assertEqual(over.reason, "SKIP_MAX_ORDER_PCT_GUARD")

        # min_order_usd ($5) > 5% of $80 ($4) -> rejected by equity floor guard
        low_eq = asyncio.run(
            ex.place_order(
                token_id="tok_low_eq",
                side="BUY",
                price=0.50,
                size_usd=5.0,
                effective_equity_usd=80.0,
            )
        )
        self.assertFalse(low_eq.ok)
        self.assertEqual(low_eq.reason, "SKIP_MIN_ORDER_EQUITY_GUARD")


if __name__ == "__main__":
    unittest.main()
