"""Unit tests for Live Contour: shared/clob_executor.py, dust-SELL guard, and weather city exposure cap."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bot_poly_copy import evaluate_sell_slippage, plan_sell_execution
from shared.clob_executor import (
    HARD_MAX_ORDER_PCT,
    ClobExecutor,
    ClobExecutorConfig,
    LiveCredentials,
    WalletSafetyGuardrails,
    load_live_credentials,
    load_wallet_guardrails,
    mask_proxy_url,
    resolve_effective_max_order_pct,
    resolve_exchange_order_version,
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
            dash_key = Fernet.generate_key()
            dash_f = Fernet(dash_key)
            dash_key_path = root / ".vault_key"
            dash_key_path.write_bytes(dash_key)

            live_key = Fernet.generate_key()
            live_f = Fernet(live_key)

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
                    dash_f.encrypt(b"http://u:dash_proxy_secret@10.0.0.1:3128").decode("ascii"),
                    dash_f.encrypt(b"ak_dash_should_be_ignored").decode("ascii"),
                    dash_f.encrypt(b"as_dash_should_be_ignored").decode("ascii"),
                    dash_f.encrypt(b"ap_dash_should_be_ignored").decode("ascii"),
                ),
            )
            conn.commit()
            conn.close()

            sec_dir = root / "secrets"
            sec_dir.mkdir()
            live_key_path = sec_dir / ".live_vault_key"
            live_key_path.write_bytes(live_key)
            (sec_dir / "wallet_private_key.enc").write_text(
                live_f.encrypt(("0x" + "12" * 32).encode("utf-8")).decode("ascii"),
                encoding="utf-8",
            )
            (sec_dir / "clob_credentials.json.enc").write_text(
                live_f.encrypt(
                    json.dumps(
                        {
                            "wallet_address": "0x1111111111111111111111111111111111111111",
                            "funder_address": "0x2222222222222222222222222222222222222222",
                            "signature_type": 3,
                            "api_key": "ak_live_secret",
                            "api_secret": "as_live_secret",
                            "api_passphrase": "ap_live_secret",
                        }
                    ).encode("utf-8")
                ).decode("ascii"),
                encoding="utf-8",
            )
            proxy_env = root / ".proxy.env"
            proxy_env.write_text("POLY_PROXY_URL=http://u:topsecret@10.0.0.1:3128\n", encoding="utf-8")

            creds = load_live_credentials(
                vault_db_path=db_path,
                vault_key_path=dash_key_path,
                live_vault_key_path=live_key_path,
                secrets_dir=sec_dir,
                proxy_env_path=proxy_env,
            )
            self.assertTrue(creds.has_private_key)
            self.assertTrue(creds.has_l2_credentials)
            self.assertEqual(creds.api_key, "ak_live_secret")
            self.assertEqual(creds.funder_address, "0x2222222222222222222222222222222222222222")
            self.assertEqual(creds.signature_type, 3)
            self.assertEqual(creds.proxy_url, "http://u:topsecret@10.0.0.1:3128")
            self.assertNotIn("topsecret", repr(creds))
            self.assertNotIn("ak_live_secret", repr(creds))
            self.assertNotIn("121212", repr(creds))

            # Dashboard key MUST NOT decrypt live secrets (P0-3 isolation)
            wrong_key_creds = load_live_credentials(
                vault_db_path=db_path,
                live_vault_key_path=dash_key_path,
                secrets_dir=sec_dir,
                proxy_env_path=root / "missing.env",
            )
            self.assertFalse(wrong_key_creds.has_private_key)
            self.assertFalse(wrong_key_creds.has_l2_credentials)
            self.assertEqual(wrong_key_creds.proxy_url, "")

    def test_plaintext_private_key_fallbacks_are_strictly_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sec_dir = root / "secrets"
            sec_dir.mkdir()
            # Plaintext wallet_private_key file and clob_credentials.json must be ignored (P2-8)
            (sec_dir / "wallet_private_key").write_text("0x" + "ab" * 32, encoding="utf-8")
            (sec_dir / "clob_credentials.json").write_text(
                json.dumps(
                    {
                        "private_key": "0x" + "cd" * 32,
                        "api_key": "plain_k",
                        "api_secret": "plain_s",
                        "api_passphrase": "plain_p",
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"LIVE_WALLET_PRIVATE_KEY": "0x" + "ef" * 32}, clear=False):
                creds = load_live_credentials(
                    vault_db_path=root / "missing.db",
                    live_vault_key_path=sec_dir / ".live_vault_key",
                    secrets_dir=sec_dir,
                    proxy_env_path=root / "missing.env",
                )
            self.assertFalse(creds.has_private_key)
            self.assertEqual(creds.private_key, "")
            self.assertFalse(creds.has_l2_credentials)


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

        # Verify live_poly_copy 2026-12-29 risk armor guardrails (2.0% stake, 2.5% max_order_pct,
        # max 3 open/whale, 24h whale_event_cap, whale_daily_stop -4.5%/3L/20h, -7% daily / -14% max_dd)
        copy_cfg_path = REPO_ROOT / "live" / "config.copy.live.json"
        copy_raw = json.loads(copy_cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(copy_raw["execution_mode"], "LIVE_DRY_RUN")
        self.assertEqual(copy_raw["live_order_type"], "FOK")
        self.assertAlmostEqual(copy_raw["initial_balance_usd"], 396.06)
        self.assertEqual(copy_raw["sizing_mode"], "percent")
        self.assertAlmostEqual(copy_raw["trade_size_pct"], 0.02)
        self.assertAlmostEqual(copy_raw["max_usd_per_market_pct"], 0.02)
        self.assertAlmostEqual(copy_raw["max_order_pct"], 2.5)
        self.assertEqual(copy_raw["max_buys_per_market"], 1)
        self.assertEqual(copy_raw["max_open_positions_per_whale"], 3)
        self.assertEqual(copy_raw["min_order_usd"], 5.0)
        self.assertIsNone(copy_raw["hard_max_order_usd"])
        self.assertAlmostEqual(copy_raw["max_total_open_pct"], 0.75)
        self.assertAlmostEqual(copy_raw["min_cash_reserve_pct"], 0.25)
        self.assertAlmostEqual(copy_raw["max_total_open_pct"] + copy_raw["min_cash_reserve_pct"], 1.0)
        self.assertEqual(copy_raw["max_days_to_resolution"], 7)
        self.assertEqual(copy_raw["min_whale_price"], 0.40)
        self.assertEqual(copy_raw["max_whale_price"], 0.65)
        self.assertEqual(copy_raw["min_whale_trade_usd"], 200.0)
        # Cross-whale event cap preserved at 7%, per-whale event cap 1 per 24h
        ev_pct = copy_raw["max_event_exposure_pct"]
        self.assertGreaterEqual(ev_pct, 0.06)
        self.assertLessEqual(ev_pct, 0.07)
        self.assertEqual(copy_raw["max_positions_per_whale_per_event"], 1)
        self.assertEqual(copy_raw["whale_event_cooldown_hours"], 24)
        self.assertAlmostEqual(copy_raw["whale_daily_loss_limit_pct"], 4.5)
        self.assertEqual(copy_raw["whale_consecutive_loss_limit"], 3)
        self.assertEqual(copy_raw["whale_cooldown_hours"], 20)
        self.assertEqual(copy_raw["daily_loss_limit_pct"], 7.0)
        self.assertEqual(copy_raw["max_drawdown_pct"], 14.0)
        active_labels = {
            w["label"].split(" · ")[0]
            for w in copy_raw["tracked_wallets"]
            if w.get("is_active")
        }
        self.assertEqual(active_labels, {"Limousin"})
        for w in copy_raw["tracked_wallets"]:
            if w.get("is_active"):
                self.assertIs(w.get("ignore_whale_sells"), True, w["label"])
        for off_name in ("GetsOnBase", "LuckyLoo", "cornboy", "Richidd", "CORGII", "Liquidifier"):
            off_w = next(w for w in copy_raw["tracked_wallets"] if off_name in w["label"])
            self.assertFalse(off_w["is_active"], off_name)
        # Liquidifier address/metadata must mirror the Paper (sim_poly_copy) root config.json
        paper_raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
        liq_paper = next(w for w in paper_raw["tracked_wallets"] if w["label"].startswith("Liquidifier"))
        liq_live = next(w for w in copy_raw["tracked_wallets"] if w["label"].startswith("Liquidifier"))
        self.assertEqual(liq_live["address"].lower(), liq_paper["address"].lower())
        self.assertEqual(liq_live["address"].lower(), "0x48185887c8dc95de60ee89722f1d0ee7894cbf0b")
        self.assertEqual(liq_live["label"], liq_paper["label"])
        self.assertEqual(liq_live["category"], liq_paper["category"])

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

    def test_docker_compose_live_dry_run_flags_are_strictly_independent(self) -> None:
        compose_text = (REPO_ROOT / "live" / "docker-compose.live.yml").read_text(encoding="utf-8")
        self.assertIn("${COPY_LIVE_DRY_RUN:-true}", compose_text)
        self.assertIn("${COPY_EXECUTION_MODE:-LIVE_DRY_RUN}", compose_text)
        self.assertIn("${WEATHER_LIVE_DRY_RUN:-true}", compose_text)
        self.assertIn("${WEATHER_EXECUTION_MODE:-LIVE_DRY_RUN}", compose_text)
        # Shared LIVE_DRY_RUN / LIVE_EXECUTION_MODE variables MUST NOT be used
        self.assertNotIn("${LIVE_DRY_RUN", compose_text)
        self.assertNotIn("${LIVE_EXECUTION_MODE", compose_text)

    def test_micro_live_fok_unfilled_partial_fak_and_balance_parsing(self) -> None:
        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"}

        # 1) Micro-USDC balance parser handles 0, small (<$0.01), and normal ($396.06) cleanly
        bal_client = MagicMock()
        bal_client.get_balance_allowance.return_value = {"balance": "396059660"}
        self.assertAlmostEqual(ClobExecutor._get_clob_balance_sync(bal_client), 396.06)
        bal_client.get_balance_allowance.return_value = {"balance": "5000"}
        self.assertAlmostEqual(ClobExecutor._get_clob_balance_sync(bal_client), 0.01)
        bal_client.get_balance_allowance.return_value = {"balance": "0"}
        self.assertAlmostEqual(ClobExecutor._get_clob_balance_sync(bal_client), 0.0)

        # 2) FOK order killed with 0 matched shares MUST NOT fabricate a fill and MUST NOT trip Kill-Switch
        mock_unfilled = MagicMock()
        mock_unfilled.create_order.return_value = {"signed": True}
        mock_unfilled.post_order.return_value = {"orderID": "ord_fok_0", "status": "CANCELED", "success": True}
        mock_unfilled.get_order.return_value = {
            "status": "CANCELED",
            "size_matched": "0",
            "original_size": "23.76",
            "price": "0.50",
        }
        ex_u = ClobExecutor(
            ClobExecutorConfig(execution_mode="MICRO_LIVE", proxy_url="http://127.0.0.1:8888"),
            clob_client=mock_unfilled,
            geoblock_fetcher=ok_geo,
        )
        res_u = asyncio.run(
            ex_u.place_order("tok_fok", "BUY", 0.50, 11.88, "FOK", effective_equity_usd=396.06)
        )
        self.assertFalse(res_u.ok)
        self.assertEqual(res_u.reason, "SKIP_FOK_UNFILLED")
        self.assertEqual(res_u.shares, 0.0)
        self.assertEqual(ex_u.consecutive_errors, 0)
        self.assertFalse(res_u.kill_switch_triggered)

        # 3) Partial FAK SELL returns exact filled_shares with status=PARTIAL
        mock_partial = MagicMock()
        mock_partial.create_order.return_value = {"signed": True}
        mock_partial.post_order.return_value = {"orderID": "ord_fak_p", "status": "CANCELED", "success": True}
        mock_partial.get_order.return_value = {
            "status": "CANCELED",
            "size_matched": "12.5",
            "original_size": "20.0",
            "associate_trades_avg_price": "0.62",
        }
        ex_p = ClobExecutor(
            ClobExecutorConfig(execution_mode="MICRO_LIVE", proxy_url="http://127.0.0.1:8888"),
            clob_client=mock_partial,
            geoblock_fetcher=ok_geo,
        )
        res_p = asyncio.run(
            ex_p.place_order("tok_sell", "SELL", 0.61, 12.2, "FAK", shares=20.0)
        )
        self.assertTrue(res_p.ok)
        self.assertEqual(res_p.status, "PARTIAL")
        self.assertAlmostEqual(res_p.shares, 12.5)
        self.assertAlmostEqual(res_p.fill_price, 0.62)
        self.assertAlmostEqual(res_p.filled_usd, 7.75)

    def test_copy_bot_micro_live_syncs_real_usdc_balance_and_sizes_3pct(self) -> None:
        from bot_poly_copy import PolyCopyBot, compute_copy_sizing
        from src.config import BotConfig

        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"}

        async def fake_rpc_bal(_addr: str) -> float:
            return 396.06

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                cfg = BotConfig(
                    bot_id="live_poly_copy",
                    execution_mode="MICRO_LIVE",
                    db_path=str(Path(td) / "live_copy.db"),
                    sibling_sport_db_path="",
                    initial_balance_usd=200.0,
                    sizing_mode="percent",
                    trade_size_pct=0.03,
                    max_usd_per_market_pct=0.03,
                    max_buys_per_market=1,
                    max_open_positions_per_whale=4,
                    min_order_usd=5.0,
                    max_total_open_pct=0.60,
                    min_cash_reserve_pct=0.40,
                    daily_loss_limit_pct=15.0,
                    max_drawdown_pct=20.0,
                    proxy_url="http://127.0.0.1:8888",
                )
                ex = ClobExecutor(
                    ClobExecutorConfig(execution_mode="MICRO_LIVE", proxy_url="http://127.0.0.1:8888"),
                    credentials=LiveCredentials(wallet_address="0x5515e4eaedfc468649111dc530bd47f16ade944e"),
                    geoblock_fetcher=ok_geo,
                    rpc_balance_fetcher=fake_rpc_bal,
                )
                bot = PolyCopyBot(cfg, executor=ex)
                await bot.db.connect()
                try:
                    today = bot._today_local_str()
                    await bot.db.ensure_bot_state(cfg.bot_id, cfg.initial_balance_usd, today)
                    live_usdc = await bot._get_live_usdc_balance(force=True)
                    self.assertAlmostEqual(live_usdc, 396.06)
                    synced = await bot.db.sync_clean_initial_balance(cfg.bot_id, live_usdc, today)
                    self.assertTrue(synced)
                    st = await bot.db.get_bot_state(cfg.bot_id)
                    assert st is not None
                    self.assertAlmostEqual(st.initial_balance_usd, 396.06)
                    self.assertAlmostEqual(st.cash_usd, 396.06)

                    eff_eq = await bot._compute_effective_equity_usd()
                    self.assertAlmostEqual(eff_eq, 396.06)
                    plan = compute_copy_sizing(eff_eq, cfg)
                    self.assertTrue(plan.ok)
                    self.assertAlmostEqual(plan.order_usd, 11.88, places=2)
                    self.assertAlmostEqual(plan.max_total_open_usd, 237.64, places=2)
                    self.assertAlmostEqual(plan.min_cash_reserve_usd, 158.42, places=2)
                finally:
                    await bot.db.close()

        asyncio.run(_run())


class TestSetupLiveWalletCli(unittest.TestCase):
    def test_abi_encoders_and_vault_roundtrip_interop_with_clob_executor(self) -> None:
        import importlib.util

        script_path = REPO_ROOT / "live" / "scripts" / "setup_live_wallet.py"
        spec = importlib.util.spec_from_file_location("setup_live_wallet", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 1) Exact ABI calldata selectors and lengths (4-byte selector + 32-byte words)
        addr = "0x5515e4eaedfc468649111dc530bd47f16ade944e"
        spender = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
        app_data = mod.encode_approve(spender)
        self.assertTrue(app_data.startswith("0x095ea7b3"))
        self.assertEqual(len(app_data), 2 + 8 + 64 + 64)
        self.assertTrue(app_data.endswith("f" * 64))

        ctf_data = mod.encode_set_approval_for_all(spender, True)
        self.assertTrue(ctf_data.startswith("0xa22cb465"))
        self.assertEqual(len(ctf_data), 2 + 8 + 64 + 64)
        self.assertTrue(ctf_data.endswith("0" * 63 + "1"))

        self.assertEqual(len(mod.encode_balance_of(addr)), 2 + 8 + 64)
        self.assertEqual(len(mod.encode_allowance(addr, spender)), 2 + 8 + 128)
        self.assertEqual(len(mod.encode_is_approved_for_all(addr, spender)), 2 + 8 + 128)
        wrap_data = mod.encode_wrap(mod.USDC_E_CONTRACT, addr, 1_000_000)
        self.assertTrue(wrap_data.startswith("0x62355638"))
        self.assertEqual(len(wrap_data), 2 + 8 + 192)
        self.assertEqual(len(mod.POLYMARKET_SPENDERS), 4)

        # Verify ClobExecutor V2 balance+allowances parser
        parsed = ClobExecutor._parse_balance_allowance_response(
            {
                "balance": "396059660",
                "allowances": {
                    "0xE111180000d2663C0091e4f400237545B87B996B": "115792089237316195423570985008687907853269984665640564039457584007913129639935",
                    "0xe2222d279d744050d28e00520010520000310F59": "115792089237316195423570985008687907853269984665640564039457584007913129639935",
                    "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa": "115792089237316195423570985008687907853269984665640564039457584007913129639935",
                    "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296": "115792089237316195423570985008687907853269984665640564039457584007913129639935",
                },
            }
        )
        assert parsed is not None
        self.assertAlmostEqual(parsed["balance_usd"], 396.06)
        self.assertEqual(parsed["nonzero_allowances"], 4)
        self.assertEqual(parsed["total_allowances"], 4)

        # 2) Private key validation rejects bad length/chars, accepts 64 hex with/without 0x
        self.assertEqual(mod.normalize_private_key("ab" * 32), "0x" + "ab" * 32)
        self.assertEqual(mod.normalize_private_key("0x" + "CD" * 32), "0x" + "cd" * 32)
        with self.assertRaises(ValueError):
            mod.normalize_private_key("not_a_key")

        # 3) Vault write + ClobExecutor load_live_credentials interoperability (zero plaintext on disk, isolated .live_vault_key)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vdb = root / "users.db"
            sdir = root / "secrets"
            vkey = sdir / ".live_vault_key"
            fernet, created = mod.load_or_create_fernet(vkey)
            self.assertTrue(created)

            conn = sqlite3.connect(str(vdb))
            conn.execute(
                """
                CREATE TABLE wallet_configs (
                    user_id INTEGER PRIMARY KEY,
                    wallet_address TEXT,
                    connection_mode TEXT,
                    proxy_url_enc TEXT,
                    last_geoblock_status TEXT,
                    last_geoblock_ip TEXT,
                    last_geoblock_country TEXT,
                    last_geoblock_region TEXT,
                    last_geoblock_checked_at TEXT,
                    clob_api_key_enc TEXT,
                    clob_api_secret_enc TEXT,
                    clob_api_passphrase_enc TEXT,
                    updated_at TEXT
                )
                """
            )
            conn.execute("INSERT INTO wallet_configs (user_id, wallet_address) VALUES (1, ?)", (addr,))
            conn.commit()
            conn.close()

            test_pk = "0x" + "34" * 32
            mod.write_secret_file_0600(
                sdir / "wallet_private_key.enc",
                fernet.encrypt(test_pk.encode("utf-8")).decode("ascii"),
            )
            mod.save_clob_creds_to_vault(
                fernet=fernet,
                secrets_dir=sdir,
                vault_db_path=vdb,
                wallet_address=addr,
                api_key="test_api_key_1234",
                api_secret="test_api_secret_5678",
                api_passphrase="test_api_pass_9012",
                proxy_url="http://u:supersecretpw@31.58.78.4:31280",
                geoblock={"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"},
            )

            # Plaintext secrets MUST NOT appear on disk in secrets/ files
            for fpath in sdir.iterdir():
                txt = fpath.read_text(encoding="utf-8")
                self.assertNotIn("34343434", txt)
                self.assertNotIn("test_api_secret_5678", txt)
                self.assertNotIn("test_api_pass_9012", txt)

            # Dashboard users.db MUST NOT receive live L2 secrets (P0-3)
            conn = sqlite3.connect(str(vdb))
            row = conn.execute(
                "SELECT clob_api_key_enc, clob_api_secret_enc, clob_api_passphrase_enc FROM wallet_configs WHERE user_id = 1"
            ).fetchone()
            conn.close()
            self.assertEqual(row, (None, None, None))

            proxy_env = root / ".proxy.env"
            proxy_env.write_text("POLY_PROXY_URL=http://u:supersecretpw@31.58.78.4:31280\n", encoding="utf-8")

            # ClobExecutor MUST cleanly decrypt everything from isolated live Vault
            loaded = load_live_credentials(
                vault_db_path=vdb,
                live_vault_key_path=vkey,
                secrets_dir=sdir,
                proxy_env_path=proxy_env,
            )
            self.assertEqual(loaded.wallet_address, addr)
            self.assertTrue(loaded.has_private_key)
            self.assertEqual(loaded.private_key, test_pk)
            self.assertTrue(loaded.has_l2_credentials)
            self.assertEqual(loaded.api_key, "test_api_key_1234")
            self.assertEqual(loaded.api_secret, "test_api_secret_5678")
            self.assertEqual(loaded.api_passphrase, "test_api_pass_9012")
            self.assertIn("31.58.78.4", loaded.proxy_url)

    def test_deposit_wallet_fok_exception_does_not_trip_kill_switch_and_encoders(self) -> None:
        import importlib.util

        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"}

        # 1) PolyApiException for FOK miss MUST map to SKIP_FOK_UNFILLED with 0 consecutive errors
        mock_fok_exc = MagicMock()
        mock_fok_exc.create_order.return_value = {"signed": True}
        mock_fok_exc.post_order.side_effect = RuntimeError(
            "PolyApiException[status_code=400, error_message={'error': \"order couldn't be fully filled. FOK orders are fully filled or killed.\"}]"
        )
        ex = ClobExecutor(
            ClobExecutorConfig(execution_mode="MICRO_LIVE", proxy_url="http://127.0.0.1:8888"),
            credentials=LiveCredentials(
                wallet_address="0x5515e4eaedfc468649111dc530bd47f16ade944e",
                funder_address="0xc9018c2e95fd14c9f44d6009873d132e543328f3",
                signature_type=3,
            ),
            clob_client=mock_fok_exc,
            geoblock_fetcher=ok_geo,
        )
        for _ in range(6):
            res = asyncio.run(ex.place_order("tok_fok_exc", "BUY", 0.50, 11.88, "FOK", effective_equity_usd=396.06))
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "SKIP_FOK_UNFILLED")
            self.assertEqual(res.status, "UNFILLED")
            self.assertFalse(res.kill_switch_triggered)
        self.assertEqual(ex.consecutive_errors, 0)
        self.assertFalse(ex.kill_switch_triggered)
        self.assertIn("sig_type=3", repr(ex.credentials))
        self.assertIn("0xc9018c2e", repr(ex.credentials))

        # 2) setup_live_wallet Deposit Wallet ABI encoders & signature_type=3 Vault roundtrip
        script_path = REPO_ROOT / "live" / "scripts" / "setup_live_wallet.py"
        spec = importlib.util.spec_from_file_location("setup_live_wallet_dw", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        eoa = "0x5515e4eaedfc468649111dc530bd47f16ade944e"
        dep = "0xc9018c2e95fd14c9f44d6009873d132e543328f3"
        tx_data = mod.encode_transfer(eoa, 1_000_000)
        self.assertTrue(tx_data.startswith("0xa9059cbb"))
        self.assertEqual(len(tx_data), 2 + 8 + 128)
        pred_data = mod.encode_predict_deposit_wallet(eoa)
        self.assertTrue(pred_data.startswith("0x04f1d3c7"))
        self.assertEqual(len(pred_data), 2 + 8 + 64)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vdb = root / "users.db"
            sdir = root / "secrets"
            vkey = sdir / ".live_vault_key"
            fernet, _ = mod.load_or_create_fernet(vkey)
            mod.write_secret_file_0600(
                sdir / "wallet_private_key.enc",
                fernet.encrypt(("0x" + "56" * 32).encode("utf-8")).decode("ascii"),
            )
            mod.save_clob_creds_to_vault(
                fernet=fernet,
                secrets_dir=sdir,
                vault_db_path=vdb,
                wallet_address=eoa,
                api_key="dw_key_12345",
                api_secret="dw_secret_67890",
                api_passphrase="dw_pass_abcde",
                proxy_url="http://u:pw@31.58.78.4:31280",
                geoblock={"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"},
                funder_address=dep,
                signature_type=3,
            )
            loaded = load_live_credentials(
                vault_db_path=vdb,
                live_vault_key_path=vkey,
                secrets_dir=sdir,
                proxy_env_path=root / "none.env",
            )
            self.assertEqual(loaded.wallet_address, eoa)
            self.assertEqual(loaded.funder_address, dep)
            self.assertEqual(loaded.signature_type, 3)

    def test_v2_v3_exchange_order_version_and_delayed_sports_reconcile(self) -> None:
        # 1) /book version mapping: legacy CTF V1 ('v1' / None) -> Exchange V2 (2), PositionManager V2 ('v2') -> Exchange V3 (3)
        self.assertEqual(resolve_exchange_order_version("v2"), 3)
        self.assertEqual(resolve_exchange_order_version("v3"), 3)
        self.assertEqual(resolve_exchange_order_version("v1"), 2)
        self.assertEqual(resolve_exchange_order_version(""), 2)
        self.assertIsNone(resolve_exchange_order_version(None))
        self.assertEqual(resolve_exchange_order_version("v1", explicit_version=3), 3)

        # Auto-probe via get_order_book populates cache accurately
        cache: dict[str, int] = {}
        mock_ob_client = MagicMock()
        mock_ob_client.get_order_book.side_effect = lambda tid: (
            {"version": "v2", "neg_risk": False} if tid == "tok_v3" else {"neg_risk": True}
        )
        self.assertEqual(ClobExecutor._detect_token_order_version_sync(mock_ob_client, "tok_v3", version_cache=cache), 3)
        self.assertEqual(ClobExecutor._detect_token_order_version_sync(mock_ob_client, "tok_v2", version_cache=cache), 2)
        self.assertEqual(cache, {"tok_v3": 3, "tok_v2": 2})

        # 2) Live sports 'delayed' order MUST poll until MATCHED (not wrongly returned as UNFILLED!)
        async def ok_geo(_px: str | None) -> dict:
            return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "RIX"}

        mock_delayed = MagicMock()
        mock_delayed.create_order.return_value = {"signed": True}
        mock_delayed.post_order.return_value = {
            "orderID": "ord_sports_delay",
            "status": "delayed",
            "takingAmount": "",
            "makingAmount": "",
            "success": True,
        }
        mock_delayed.get_order.side_effect = [
            {"id": "ord_sports_delay", "status": "DELAYED", "size_matched": "0", "original_size": "20", "price": "0.50"},
            {"id": "ord_sports_delay", "status": "MATCHED", "size_matched": "20", "original_size": "20", "price": "0.50"},
        ]

        ex = ClobExecutor(
            ClobExecutorConfig(execution_mode="MICRO_LIVE", proxy_url="http://127.0.0.1:8888"),
            credentials=LiveCredentials(
                wallet_address="0x5515e4eaedfc468649111dc530bd47f16ade944e",
                funder_address="0xc9018c2e95fd14c9f44d6009873d132e543328f3",
                signature_type=3,
            ),
            clob_client=mock_delayed,
            geoblock_fetcher=ok_geo,
        )
        with patch("shared.clob_executor.asyncio.sleep", new=AsyncMock()):
            res = asyncio.run(
                ex.place_order(
                    "tok_v3",
                    "BUY",
                    0.50,
                    10.0,
                    "FOK",
                    book_version="v2",
                    effective_equity_usd=396.06,
                )
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.order_id, "ord_sports_delay")
        self.assertAlmostEqual(res.shares, 20.0)
        self.assertAlmostEqual(res.fill_price, 0.50)
        self.assertEqual(ex._token_order_version_cache.get("tok_v3"), 3)
        self.assertEqual(ex.consecutive_errors, 0)

    def test_fok_fak_uses_market_order_args_with_2_decimal_maker_precision(self) -> None:
        from types import SimpleNamespace

        class FakeOrderType:
            FOK = "FOK"
            FAK = "FAK"

        captured_args: list[dict] = []

        class FakeMarketOrderArgs:
            def __init__(self, *, token_id, amount, side, price, order_type):
                self.token_id = token_id
                self.amount = amount
                self.side = side
                self.price = price
                self.order_type = order_type
                captured_args.append(
                    {"token_id": token_id, "amount": amount, "side": side, "price": price, "order_type": order_type}
                )

        class FakeOpts:
            def __init__(self, *, version):
                self.version = version

        fake_mod = SimpleNamespace(
            MarketOrderArgs=FakeMarketOrderArgs,
            PartialCreateOrderOptions=FakeOpts,
        )
        fake_client = MagicMock()
        fake_client.create_market_order.return_value = {"signed_mkt": True}
        fake_client.post_order.return_value = {"orderID": "ord_mkt_1", "status": "MATCHED", "success": True}

        with patch.object(
            ClobExecutor,
            "_import_clob_sdk",
            return_value=(MagicMock(), MagicMock(), MagicMock(), FakeOrderType, MagicMock(), MagicMock(), MagicMock()),
        ), patch.dict(sys.modules, {"py_clob_client_v2": fake_mod}):
            # BUY FOK: amount MUST be USD floored to 2 decimals ($11.88, NOT shares)
            ClobExecutor._submit_order_sync(
                fake_client, "tok_buy", "BUY", 0.52, 22.8461, 11.8834, "FOK", order_version=3, version_cache={}
            )
            # SELL FAK: amount MUST be shares floored to 2 decimals (22.84, NOT USD)
            ClobExecutor._submit_order_sync(
                fake_client, "tok_sell", "SELL", 0.55, 22.8461, 12.5653, "FAK", order_version=2, version_cache={}
            )

        self.assertEqual(len(captured_args), 2)
        self.assertEqual(captured_args[0]["side"], "BUY")
        self.assertEqual(captured_args[0]["amount"], 11.88)
        self.assertEqual(captured_args[0]["order_type"], "FOK")
        self.assertEqual(captured_args[1]["side"], "SELL")
        self.assertEqual(captured_args[1]["amount"], 22.84)
        self.assertEqual(captured_args[1]["order_type"], "FAK")
        self.assertEqual(fake_client.create_market_order.call_count, 2)
        self.assertEqual(fake_client.create_order.call_count, 0)

    def test_live_copy_fast_poll_zero_delay_and_soft_429_backoff(self) -> None:
        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig
        from src.polymarket_api import PolymarketRateLimitError

        # 1) live/config.copy.live.json must enforce poll=5.0s, step=0.4s, reaction_delay=0.0s
        live_cfg_path = REPO_ROOT / "live" / "config.copy.live.json"
        live_cfg = json.loads(live_cfg_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(float(live_cfg["poll_interval_sec"]), 5.0)
        self.assertAlmostEqual(float(live_cfg["wallet_poll_delay_sec"]), 0.4)
        self.assertAlmostEqual(float(live_cfg["reaction_delay_sec"]), 0.0)
        self.assertAlmostEqual(float(live_cfg["min_whale_price"]), 0.40)
        self.assertAlmostEqual(float(live_cfg["max_whale_price"]), 0.65)
        active_wallets = [w for w in live_cfg["tracked_wallets"] if w.get("is_active")]
        self.assertEqual(len(active_wallets), 1)
        self.assertTrue(active_wallets[0]["label"].startswith("Limousin"))

        # Verify low lottery prices ($0.05 / $0.19) are rejected while $0.20..$0.82 pass
        with tempfile.TemporaryDirectory() as td_px:
            px_cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td_px) / "px.db"),
                execution_mode="PAPER",
                sizing_mode="percent",
                min_whale_trade_usd=200.0,
                min_whale_price=0.20,
                max_whale_price=0.82,
            )
            px_bot = PolyCopyBot(px_cfg)

            async def _check_px():
                await px_bot.db.connect()
                await px_bot.db.ensure_bot_state("live_poly_copy", 396.06, "2026-12-15")
                ok_low, reason_low = await px_bot._check_buy_filters("cond_xrp", 0.05, 500.0)
                ok_edge, reason_edge = await px_bot._check_buy_filters("cond_xrp", 0.199, 500.0)
                ok_min, _ = await px_bot._check_buy_filters("cond_btc", 0.20, 500.0)
                ok_mid, _ = await px_bot._check_buy_filters("cond_btc", 0.72, 500.0)
                ok_high, reason_high = await px_bot._check_buy_filters("cond_btc", 0.85, 500.0)
                await px_bot.db.close()
                return ok_low, reason_low, ok_edge, reason_edge, ok_min, ok_mid, ok_high, reason_high

            ok_low, reason_low, ok_edge, reason_edge, ok_min, ok_mid, ok_high, reason_high = asyncio.run(_check_px())
            self.assertFalse(ok_low)
            self.assertIn("SKIP_PRICE_LOW", reason_low)
            self.assertFalse(ok_edge)
            self.assertIn("SKIP_PRICE_LOW", reason_edge)
            self.assertTrue(ok_min)
            self.assertTrue(ok_mid)
            self.assertFalse(ok_high)
            self.assertIn("SKIP_PRICE_HIGH", reason_high)

        # 2) _sleep_cancelable(0.0) returns immediately without calling asyncio.wait_for
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=str(Path(td) / "test.db"),
                execution_mode="PAPER",
                poll_interval_sec=5.0,
                wallet_poll_delay_sec=0.4,
                reaction_delay_sec=0.0,
                max_consecutive_api_errors=5,
            )
            bot = PolyCopyBot(cfg)
            with patch("bot_poly_copy.asyncio.wait_for", new=AsyncMock()) as wait_mock:
                asyncio.run(bot._sleep_cancelable(0.0))
                wait_mock.assert_not_called()

            # 3) HTTP 429 triggers soft exponential backoff without incrementing critical Kill-Switch errors
            rl_exc = PolymarketRateLimitError("HTTP 429 rate-limited on data-api", retry_after_sec=5.0)
            b1 = asyncio.run(bot._record_rate_limit("activity:Richidd", rl_exc))
            b2 = asyncio.run(bot._record_rate_limit("activity:Richidd", rl_exc))
            b3 = asyncio.run(bot._record_rate_limit("activity:Richidd", rl_exc))
            self.assertEqual((b1, b2, b3), (5.0, 10.0, 20.0))
            self.assertEqual(bot._consecutive_api_errors, 0)
            # Even routed through _record_api_error, HTTP 429 must NOT increment critical Kill-Switch counter
            asyncio.run(bot._record_api_error("clob_buy:tok1", rl_exc))
            self.assertEqual(bot._consecutive_api_errors, 0)
            # Recovery resets both counters and backoff
            asyncio.run(bot._record_api_success())
            self.assertEqual(bot._consecutive_rate_limits, 0)
            self.assertEqual(bot._rate_limit_backoff_sec, 0.0)

    def test_max_order_pct_guard_35pct_conv1x_passes_with_4pct_guardrail_and_hot_reloads(self) -> None:
        """Audit 2026-12-18: trade_size_pct=3.5% with conv=1.0x must NOT trigger SKIP_MAX_ORDER_PCT_GUARD."""
        from bot_poly_copy import PolyCopyBot, compute_copy_sizing
        from src.config import BotConfig

        # 1) Reconcile helper checks: healthy 4.0% >= 3.5%, stale 3.0% < 3.5%, and hard safety ceiling 10.0%
        eff_ok, conflict_ok = resolve_effective_max_order_pct(4.0, 3.5)
        self.assertAlmostEqual(eff_ok or 0.0, 4.0)
        self.assertFalse(conflict_ok)

        eff_warn, conflict_warn = resolve_effective_max_order_pct(3.0, 3.5)
        self.assertAlmostEqual(eff_warn or 0.0, 3.5)
        self.assertTrue(conflict_warn)

        eff_ceil, conflict_ceil = resolve_effective_max_order_pct(3.0, 25.0)
        self.assertAlmostEqual(eff_ceil or 0.0, HARD_MAX_ORDER_PCT)
        self.assertTrue(conflict_ceil)

        # 2) Full sizing (3.5% * conv=1.0x on $391.23 equity = $13.69) passes ClobExecutor with max_trade_pct=4.0%
        with tempfile.TemporaryDirectory() as td:
            vdb = Path(td) / "users.db"
            conn = sqlite3.connect(str(vdb))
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
            conn.execute("INSERT INTO wallet_configs VALUES (1, 4.0, 15.0, 75.0)")
            conn.commit()
            conn.close()

            g = load_wallet_guardrails(vault_db_path=vdb)
            self.assertAlmostEqual(g.max_trade_pct, 4.0)
            self.assertAlmostEqual(g.max_utilization_pct, 75.0)
            self.assertEqual(g.source, "vault_db")

            # Also verify immutable=1 fallback when mode=ro fails on Docker :ro WAL mounts
            real_connect = sqlite3.connect
            def _ro_fails_connect(target, *a, **kw):
                if isinstance(target, str) and "mode=ro" in target and "immutable=1" not in target:
                    raise sqlite3.OperationalError("unable to open database file")
                return real_connect(target, *a, **kw)
            with patch("shared.clob_executor.sqlite3.connect", side_effect=_ro_fails_connect):
                g_ro = load_wallet_guardrails(vault_db_path=vdb)
            self.assertEqual(g_ro.source, "vault_db")
            self.assertAlmostEqual(g_ro.max_trade_pct, 4.0)
            self.assertAlmostEqual(g_ro.max_utilization_pct, 75.0)

            cfg = BotConfig(
                bot_id="live_poly_copy",
                execution_mode="LIVE_DRY_RUN",
                sizing_mode="percent",
                trade_size_pct=0.035,
                max_usd_per_market_pct=0.035,
                max_total_open_pct=0.75,
                min_cash_reserve_pct=0.25,
                min_order_usd=5.0,
            )
            plan = compute_copy_sizing(391.09, cfg, conviction_mult=1.0)
            self.assertTrue(plan.ok)
            # conv = 1.0x -> exact 3.5% stake = $13.69
            self.assertAlmostEqual(plan.order_usd, round(391.09 * 0.035, 2), places=2)

            async def fake_geoblock(_px: str | None) -> dict:
                return {"blocked": False, "ip": "31.58.78.4", "country": "LV", "region": "Riga"}

            ex = ClobExecutor(
                ClobExecutorConfig(
                    execution_mode="LIVE_DRY_RUN",
                    proxy_url="http://user:pass@31.58.78.4:31280",
                    require_proxy=True,
                    min_shares=5.0,
                    min_order_usd=5.0,
                    max_order_usd=None,
                    max_order_pct=g.max_trade_pct,
                ),
                clob_client=MagicMock(),
                geoblock_fetcher=fake_geoblock,
            )
            res = asyncio.run(
                ex.place_order(
                    token_id="99999999999999999999",
                    side="BUY",
                    price=0.50,
                    size_usd=plan.order_usd,
                    order_type="FOK",
                    market_label="Limousin conv=1.0x test",
                    effective_equity_usd=plan.effective_equity_usd,
                )
            )
            self.assertTrue(res.ok, f"Expected pass without SKIP_MAX_ORDER_PCT_GUARD, got {res}")
            self.assertNotEqual(res.reason, "SKIP_MAX_ORDER_PCT_GUARD")

            # Orders above 4.0% ($15.64) MUST still be rejected by the 4.0% safety guard
            res_over = asyncio.run(
                ex.place_order(
                    token_id="99999999999999999999",
                    side="BUY",
                    price=0.50,
                    size_usd=17.00,
                    order_type="FOK",
                    market_label="Oversized order test",
                    effective_equity_usd=plan.effective_equity_usd,
                )
            )
            self.assertFalse(res_over.ok)
            self.assertEqual(res_over.reason, "SKIP_MAX_ORDER_PCT_GUARD")

            # 3) Hot-reload test: stale 3.0% guardrail -> sync_guardrails warns & raises to 3.5%; then users.db -> 4.0%
            ex.cfg.max_order_pct = 3.0
            with self.assertLogs("poly_live.clob_executor", level="WARNING") as cm:
                eff_after, is_conflict = ex.sync_guardrails(
                    configured_trade_pct=3.5,
                    guardrails=WalletSafetyGuardrails(max_trade_pct=3.0, source="vault_db"),
                )
            self.assertTrue(is_conflict)
            self.assertAlmostEqual(eff_after or 0.0, 3.5)
            self.assertAlmostEqual(ex.cfg.max_order_pct or 0.0, 3.5)
            self.assertTrue(any("GUARDRAIL_SYNC_WARNING" in line for line in cm.output))

            # Hot-sync via PolyCopyBot._maybe_hot_sync_wallets_from_config reloads trade_size_pct + vault guardrails
            cfg_file = Path(td) / "live_cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "bot_id": "live_poly_copy",
                        "sizing_mode": "percent",
                        "trade_size_pct": 0.035,
                        "tracked_wallets": [
                            {"address": "0x32bb3f0f842da76d3c3bba7d6d76376334733c1a", "label": "Limousin", "is_active": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            bot_cfg = BotConfig(
                bot_id="live_poly_copy",
                config_path=str(cfg_file),
                db_path=str(Path(td) / "live.db"),
                execution_mode="LIVE_DRY_RUN",
                sizing_mode="percent",
                trade_size_pct=0.03,
            )
            bot = PolyCopyBot(bot_cfg, executor=ex)

            async def _run_hot_sync():
                await bot.db.connect()
                try:
                    with patch.dict("os.environ", {"POLY_VAULT_DB_PATH": str(vdb)}):
                        await bot._maybe_hot_sync_wallets_from_config()
                finally:
                    await bot.db.close()

            asyncio.run(_run_hot_sync())
            self.assertAlmostEqual(bot.cfg.trade_size_pct, 0.035)
            self.assertAlmostEqual(ex.cfg.max_order_pct or 0.0, 4.0)


class TestPortfolioSnapshotAndKillSwitchHardening(unittest.TestCase):
    """Tests for empty-bids MTM fix, realized-only peak HWM, and 3-tick MTM KS debounce."""

    def _make_bot(self, tmpdir: str, *, max_dd_pct: float = 20.0, daily_loss_pct: float = 15.0):
        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig

        cfg = BotConfig(
            bot_id="live_poly_copy",
            db_path=str(Path(tmpdir) / "live_test.db"),
            execution_mode="PAPER",
            sizing_mode="percent",
            initial_balance_usd=396.06,
            max_drawdown_pct=max_dd_pct,
            daily_loss_limit_pct=daily_loss_pct,
            timezone="Asia/Tomsk",
        )
        bot = PolyCopyBot(cfg)
        bot.tg.notify_kill_switch = AsyncMock()
        return bot

    async def _seed_position(
        self,
        bot,
        *,
        condition_id: str,
        market_question: str,
        token_id: str,
        outcome: str,
        shares: float,
        cost_usd: float,
        source_wallet: str = "0xwhale",
    ) -> None:
        avg_px = cost_usd / shares
        await bot.db.conn.execute(
            """
            INSERT INTO positions (
                bot_id, condition_id, market_question, token_id, outcome,
                shares, avg_entry_price, cost_usd, source_wallet, status,
                opened_at, buy_count, execution_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', '2026-12-19T15:00:00Z', 1, 'FILLED')
            """,
            (
                bot.cfg.bot_id,
                condition_id,
                market_question,
                token_id,
                outcome,
                shares,
                avg_px,
                cost_usd,
                source_wallet,
            ),
        )
        await bot.db.conn.commit()

    async def _set_cash(self, bot, cash_usd: float) -> None:
        await bot.db.conn.execute(
            "UPDATE bots_state SET cash_usd = ? WHERE bot_id = ?",
            (cash_usd, bot.cfg.bot_id),
        )
        await bot.db.conn.commit()

    def test_empty_bids_with_asks_zero_vs_api_error_fallback_and_midnight_reset(self) -> None:
        from src.polymarket_api import PolymarketAPIError

        with tempfile.TemporaryDirectory() as td:
            bot = self._make_bot(td)

            async def _run():
                await bot.db.connect()
                try:
                    await bot.db.ensure_bot_state("live_poly_copy", 396.06, "2026-12-19")
                    # Open 3 positions:
                    # 1) Active live market with real bid ($0.50)
                    await self._seed_position(
                        bot,
                        condition_id="0xcond_live",
                        market_question="Live match",
                        token_id="tok_live",
                        outcome="Yes",
                        shares=20.0,
                        cost_usd=10.0,
                    )
                    # 2) Dead losing market (reproduces #54 Travaglia / #45 Osasuna):
                    #    CLOB book returned validly with bids=[] and asks=[0.001], not resolved yet
                    await self._seed_position(
                        bot,
                        condition_id="0xcond_dead",
                        market_question="Dead losing match (#54/#45)",
                        token_id="tok_dead",
                        outcome="Under",
                        shares=18.1875,
                        cost_usd=11.64,
                    )
                    # 3) Token whose orderbook request fails with PolymarketAPIError (book is None)
                    await self._seed_position(
                        bot,
                        condition_id="0xcond_err",
                        market_question="API outage token",
                        token_id="tok_err",
                        outcome="No",
                        shares=20.0,
                        cost_usd=12.0,
                    )
                    # Adjust cash to match open buys: 396.06 - (10 + 11.64 + 12) = 362.42
                    await self._set_cash(bot, 362.42)
                    # Force midnight date rollover by setting daily_reset_date to yesterday
                    await bot.db.update_equity_watermarks(
                        "live_poly_copy",
                        peak_equity_usd=396.06,
                        daily_start_equity_usd=396.06,
                        daily_reset_date="2026-12-18",
                    )

                    async def fake_orderbook(tid: str):
                        if tid == "tok_live":
                            return {"bids": [{"price": "0.50", "size": "100"}], "asks": [{"price": "0.51", "size": "100"}]}
                        if tid == "tok_dead":
                            return {"bids": [], "asks": [{"price": "0.001", "size": "5000"}]}
                        raise PolymarketAPIError("503 temporary outage")

                    bot.api.get_orderbook = AsyncMock(side_effect=fake_orderbook)
                    bot.api.get_clob_market = AsyncMock(return_value={"closed": False, "tokens": []})
                    bot.api.get_market_by_condition = AsyncMock(return_value={"closed": False})

                    snap = await bot.compute_portfolio_snapshot(update_watermarks=True)
                    by_tid = {v.position.token_id: v for v in snap.valuations}

                    # Live token -> best_bid ($0.50 -> $10.00)
                    self.assertEqual(by_tid["tok_live"].price_source, "best_bid")
                    self.assertAlmostEqual(by_tid["tok_live"].mark_price, 0.50)
                    self.assertAlmostEqual(by_tid["tok_live"].mark_value_usd, 10.00)

                    # Dead token with empty bids & active asks -> $0.00 (empty_bids_zero), NEVER $11.64!
                    self.assertEqual(by_tid["tok_dead"].price_source, "empty_bids_zero")
                    self.assertAlmostEqual(by_tid["tok_dead"].mark_price, 0.0)
                    self.assertAlmostEqual(by_tid["tok_dead"].mark_value_usd, 0.0)

                    # API failure (book is None) -> safe fallback_api_error at avg_entry_price ($0.60 -> $12.00)
                    self.assertEqual(by_tid["tok_err"].price_source, "fallback_api_error")
                    self.assertAlmostEqual(by_tid["tok_err"].mark_price, 0.60)
                    self.assertAlmostEqual(by_tid["tok_err"].mark_value_usd, 12.00)

                    # Total honest MTM = cash ($362.42) + $10.00 + $0.00 + $12.00 = $384.42 (NOT $396.06!)
                    self.assertAlmostEqual(snap.equity_usd, 384.42, places=2)
                    # Midnight daily_start_equity_usd must store honest MTM ($384.42), zero phantom inflation
                    self.assertAlmostEqual(snap.state.daily_start_equity_usd, 384.42, places=2)

                    # Also verify _compute_effective_equity_usd does NOT inflate dead empty-bids token
                    bot._mtm_bid_cache.clear()
                    eff_eq = await bot._compute_effective_equity_usd(cache_ttl_sec=0.0)
                    self.assertAlmostEqual(eff_eq, 384.42, places=2)
                finally:
                    await bot.db.close()

            asyncio.run(_run())

    def test_peak_equity_tracks_only_realized_equity_and_ignores_1min_mtm_spike(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bot = self._make_bot(td)

            async def _run():
                await bot.db.connect()
                try:
                    today = bot._today_local_str()
                    await bot.db.ensure_bot_state("live_poly_copy", 396.06, today)
                    await self._seed_position(
                        bot,
                        condition_id="0xcond_epl",
                        market_question="Man City live match",
                        token_id="tok_epl",
                        outcome="Yes",
                        shares=100.0,
                        cost_usd=50.0,
                    )
                    # cash=$390.00 + open_cost=$50.00 -> realized_equity = $440.00
                    await self._set_cash(bot, 390.00)
                    await bot.db.update_equity_watermarks("live_poly_copy", 440.00, 440.00, today)

                    # 1-minute live match MTM spike: bid jumps from $0.50 to $0.90 -> MTM = $390 + $90 = $480!
                    bot.api.get_orderbook = AsyncMock(
                        return_value={"bids": [{"price": "0.90", "size": "200"}], "asks": [{"price": "0.91", "size": "200"}]}
                    )
                    snap_spike = await bot.compute_portfolio_snapshot(update_watermarks=True)
                    self.assertAlmostEqual(snap_spike.equity_usd, 480.00, places=2)
                    # CRITICAL: peak_equity_usd MUST remain at realized $440.00 (NOT $480.00!)
                    self.assertAlmostEqual(snap_spike.state.peak_equity_usd, 440.00, places=2)
                    st_db = await bot.db.get_bot_state("live_poly_copy")
                    self.assertAlmostEqual(st_db.peak_equity_usd, 440.00, places=2)

                    # Now simulate a realized profit (cash rises to $410 -> realized_equity = $460 > $440)
                    await self._set_cash(bot, 410.00)
                    bot.api.get_orderbook = AsyncMock(
                        return_value={"bids": [{"price": "0.50", "size": "200"}], "asks": [{"price": "0.51", "size": "200"}]}
                    )
                    snap_real = await bot.compute_portfolio_snapshot(update_watermarks=True)
                    self.assertAlmostEqual(snap_real.state.peak_equity_usd, 460.00, places=2)
                    st_db2 = await bot.db.get_bot_state("live_poly_copy")
                    self.assertAlmostEqual(st_db2.peak_equity_usd, 460.00, places=2)
                finally:
                    await bot.db.close()

            asyncio.run(_run())

    def test_mtm_kill_switch_requires_3_consecutive_ticks_and_resets_on_bounce(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bot = self._make_bot(td, max_dd_pct=20.0, daily_loss_pct=30.0)

            async def _run():
                await bot.db.connect()
                try:
                    today = bot._today_local_str()
                    await bot.db.ensure_bot_state("live_poly_copy", 396.06, today)
                    # Open position cost=$100 (200 shares @ $0.50), cash=$300 -> realized=$400 (< 20% dd from peak $440)
                    # -20% floor from peak $440.00 = $352.00
                    await self._seed_position(
                        bot,
                        condition_id="0xcond_dd",
                        market_question="Volatile match",
                        token_id="tok_dd",
                        outcome="Yes",
                        shares=200.0,
                        cost_usd=100.0,
                    )
                    await self._set_cash(bot, 300.00)
                    await bot.db.update_equity_watermarks("live_poly_copy", 440.00, 400.00, today)

                    async def tick_with_bid(bid_px: float) -> bool:
                        bot.api.get_orderbook = AsyncMock(
                            return_value={
                                "bids": [{"price": f"{bid_px:.2f}", "size": "500"}],
                                "asks": [{"price": f"{min(0.99, bid_px + 0.01):.2f}", "size": "500"}],
                            }
                        )
                        snap = await bot.compute_portfolio_snapshot(update_watermarks=True)
                        return await bot._evaluate_kill_switch_snapshot(snap)

                    # Tick 1 below floor: bid=$0.25 -> MTM=$350.00 (-20.45% >= 20%) -> WARNING only, NOT paused
                    with self.assertLogs("poly_copy", level="WARNING") as cm1:
                        tripped1 = await tick_with_bid(0.25)
                    self.assertFalse(tripped1)
                    self.assertEqual(bot._ks_dd_mtm_breach_ticks, 1)
                    self.assertTrue(any("тик 1/3" in m for m in cm1.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)

                    # Tick 2 below floor: bid=$0.24 -> MTM=$348.00 (-20.91%) -> WARNING 2/3, NOT paused
                    with self.assertLogs("poly_copy", level="WARNING") as cm2:
                        tripped2 = await tick_with_bid(0.24)
                    self.assertFalse(tripped2)
                    self.assertEqual(bot._ks_dd_mtm_breach_ticks, 2)
                    self.assertTrue(any("тик 2/3" in m for m in cm2.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)

                    # Bounce back above floor: bid=$0.30 -> MTM=$360.00 (-18.18%) -> resets counter to 0!
                    tripped_bounce = await tick_with_bid(0.30)
                    self.assertFalse(tripped_bounce)
                    self.assertEqual(bot._ks_dd_mtm_breach_ticks, 0)
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)

                    # Now 3 consecutive ticks below floor MUST trip Kill-Switch strictly on tick 3
                    self.assertFalse(await tick_with_bid(0.25))  # 1/3
                    self.assertFalse(await tick_with_bid(0.25))  # 2/3
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)
                    self.assertTrue(await tick_with_bid(0.25))   # 3/3 -> PAUSE!

                    st = await bot.db.get_bot_state("live_poly_copy")
                    self.assertFalse(st.is_active)
                    self.assertIn("Max drawdown breached", st.pause_reason or "")
                    self.assertIn("3/3 тиков", st.pause_reason or "")
                    self.assertEqual(bot._ks_dd_mtm_breach_ticks, 0)
                    self.assertEqual(bot.tg.notify_kill_switch.await_count, 1)

                    # Also verify a REALIZED ("Факт") drawdown breach trips immediately on tick 1
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    await self._set_cash(bot, 240.00)  # realized = 240 + 100 = $340 <= $352 (-22.7%)
                    tripped_fact = await tick_with_bid(0.50)  # open_val=$100 -> MTM=$340 = realized
                    self.assertTrue(tripped_fact)
                    st_fact = await bot.db.get_bot_state("live_poly_copy")
                    self.assertFalse(st_fact.is_active)
                    self.assertIn("Факт", st_fact.pause_reason or "")
                finally:
                    await bot.db.close()

            asyncio.run(_run())


class TestReconcilePositiveDriftDebounce(unittest.TestCase):
    """Tests for 2-tick debounce on explainable positive AutoRedeem drift vs instant Tick-1 KS on hazards."""

    def _make_micro_live_bot(self, tmpdir: str, initial_balance: float = 395.10):
        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig

        cfg = BotConfig(
            bot_id="live_poly_copy",
            db_path=str(Path(tmpdir) / "live_recon.db"),
            execution_mode="MICRO_LIVE",
            sizing_mode="percent",
            initial_balance_usd=initial_balance,
            reconcile_cash_drift_min_usd=1.0,
            reconcile_cash_drift_pct=0.01,
            reconcile_dust_shares=0.01,
            timezone="Asia/Tomsk",
        )
        mock_clob = MagicMock()
        mock_clob.get_open_orders.return_value = []
        ex = ClobExecutor(
            ClobExecutorConfig(
                execution_mode="MICRO_LIVE",
                proxy_url="http://127.0.0.1:8888",
            ),
            credentials=LiveCredentials(
                wallet_address="0x5515e4eaedfc468649111dc530bd47f16ade944e",
                funder_address="0xc9018c2e95fd14c9f44d6009873d132e543328f3",
                private_key="b" * 64,
                api_key="k",
                api_secret="s",
                api_passphrase="p",
                proxy_url="http://127.0.0.1:8888",
            ),
            clob_client=mock_clob,
        )
        ex.get_open_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]
        bot = PolyCopyBot(cfg, executor=ex)
        bot.tg.notify_kill_switch = AsyncMock()
        bot.tg.notify_resolve = AsyncMock()
        return bot

    def test_incident_80_positive_autoredeem_drift_debounced_then_recovers_or_trips_on_tick2(self) -> None:
        """Reproduces 2026-12-21 04:34:08 UTC #80 Lions vs. Vikings (+$25.98, 25.98 shares, ghosts=0):
        - Tick 1: logs WARNING RECONCILE_POSITIVE_DRIFT_PENDING_RESOLVE, does NOT pause;
        - When position resolves before Tick 2 -> resets counter to 0 and logs RECONCILE_OK;
        - When positive drift persists on Tick 2 -> triggers kill_switch: reconcile_drift."""
        with tempfile.TemporaryDirectory() as td:
            bot = self._make_micro_live_bot(td, initial_balance=395.10)

            async def _run():
                await bot.db.connect()
                try:
                    await bot.db.ensure_bot_state("live_poly_copy", 395.10, "2026-12-21")
                    # Open #80: cost=$13.5746 ($13.25 + $0.3246 fee), shares=25.980392 -> DB cash = $381.5254
                    await bot.db.commit_buy(
                        bot_id="live_poly_copy",
                        source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                        tx_hash="0xtx_pos80",
                        condition_id="0xcond_lions80",
                        market_question="Lions vs. Vikings: O/U 46.5",
                        token_id="tok_lions80",
                        outcome="Over",
                        wallet_price=0.51,
                        sim_price=0.51,
                        slippage_pct=0.0,
                        gross_usd=13.5746,
                        shares=25.980392,
                        fee_usd=0.3246,
                        note="exec=live",
                    )

                    bal_state = {"pusd": 407.5058}  # +$25.9804 AutoRedeem arrived on-chain!
                    pos_state: dict[str, list[dict[str, Any]]] = {"rows": []}
                    clob_resolved = {"flag": False}

                    bot._get_live_usdc_balance = AsyncMock(side_effect=lambda **_kw: bal_state["pusd"])  # type: ignore[method-assign]
                    bot.api.get_user_positions = AsyncMock(side_effect=lambda **_kw: (list(pos_state["rows"]), None))  # type: ignore[method-assign]
                    bot.api.get_user_activity = AsyncMock(return_value=([], None))  # type: ignore[method-assign]
                    bot.api.get_clob_market = AsyncMock(  # type: ignore[method-assign]
                        side_effect=lambda cid: (
                            {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_lions80", "outcome": "Over", "winner": True},
                                    {"token_id": "tok_lions80_u", "outcome": "Under", "winner": False},
                                ],
                            }
                            if clob_resolved["flag"] and cid == "0xcond_lions80"
                            else {"closed": False, "tokens": []}
                        )
                    )
                    bot.api.get_market_by_condition = AsyncMock(return_value=None)  # type: ignore[method-assign]

                    # Tick 1: CLOB & Data API lag behind AutoRedeem -> WARNING only, NO Kill-Switch!
                    with self.assertLogs("poly_copy", level="WARNING") as cm1:
                        r1 = await bot.reconcile_onchain_state()
                    self.assertFalse(r1["ok"])
                    self.assertTrue(r1["pending_positive_drift"])
                    self.assertEqual(r1["positive_drift_ticks"], 1)
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 1)
                    self.assertTrue(any("RECONCILE_POSITIVE_DRIFT_PENDING_RESOLVE" in ln for ln in cm1.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]
                    self.assertEqual(bot.tg.notify_kill_switch.await_count, 0)

                    # 70s later: CLOB winner catches up before Tick 2 -> resolves #80, resets counter, RECONCILE_OK!
                    clob_resolved["flag"] = True
                    with self.assertLogs("poly_copy", level="INFO") as cm2:
                        r2 = await bot.reconcile_onchain_state()
                    self.assertTrue(r2["ok"], r2)
                    self.assertFalse(r2["pending_positive_drift"])
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 0)
                    self.assertAlmostEqual(r2["cash_drift_usd"], 0.0, places=3)
                    self.assertTrue(any("RECONCILE_OK" in ln for ln in cm2.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Now open #81 and simulate a PERSISTENT unexplained lag across 2 consecutive ticks -> KS on Tick 2!
                    await bot.db.commit_buy(
                        bot_id="live_poly_copy",
                        source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                        tx_hash="0xtx_pos81",
                        condition_id="0xcond_stuck81",
                        market_question="Stuck AutoRedeem Market",
                        token_id="tok_stuck81",
                        outcome="Yes",
                        wallet_price=0.50,
                        sim_price=0.50,
                        slippage_pct=0.0,
                        gross_usd=12.50,
                        shares=25.0,
                        fee_usd=0.0,
                        note="exec=live",
                    )
                    # DB cash = 407.5058 - 12.50 = 395.0058; on-chain pUSD = +$25.00 = 420.0058; never resolves
                    bal_state["pusd"] = 420.0058
                    clob_resolved["flag"] = False

                    # Tick 1 -> debounced WARNING, stays active
                    r_p1 = await bot.reconcile_onchain_state()
                    self.assertTrue(r_p1["pending_positive_drift"])
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 1)
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Tick 2 -> STILL drifting -> CRITICAL + Kill-Switch!
                    with self.assertLogs("poly_copy", level="CRITICAL") as cm_ks:
                        r_p2 = await bot.reconcile_onchain_state()
                    self.assertFalse(r_p2["ok"])
                    self.assertFalse(r_p2["pending_positive_drift"])
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 0)
                    self.assertTrue(any("RECONCILE_DRIFT" in ln for ln in cm_ks.output))
                    st_ks = await bot.db.get_bot_state("live_poly_copy")
                    assert st_ks is not None
                    self.assertFalse(st_ks.is_active)
                    self.assertIn("reconcile_drift", st_ks.pause_reason or "")
                    self.assertEqual(bot.tg.notify_kill_switch.await_count, 1)
                finally:
                    await bot.db.close()

            asyncio.run(_run())

    def test_dangerous_drifts_always_trigger_instant_tick1_kill_switch(self) -> None:
        """Negative drift, unexplained surplus (missing=0 or drift > sum(missing_shares)),
        ghost positions, and accounting_ok=False MUST ALL trip Kill-Switch immediately on Tick 1."""
        with tempfile.TemporaryDirectory() as td:
            bot = self._make_micro_live_bot(td, initial_balance=400.00)

            async def _run():
                await bot.db.connect()
                try:
                    await bot.db.ensure_bot_state("live_poly_copy", 400.00, "2026-12-21")
                    await bot.db.commit_buy(
                        bot_id="live_poly_copy",
                        source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                        tx_hash="0xtx_haz1",
                        condition_id="0xcond_haz1",
                        market_question="Hazard Test Market",
                        token_id="tok_haz1",
                        outcome="Yes",
                        wallet_price=0.50,
                        sim_price=0.50,
                        slippage_pct=0.0,
                        gross_usd=10.00,
                        shares=20.0,
                        fee_usd=0.0,
                        note="exec=live",
                    )
                    # DB cash = $390.00; 1 open pos of 20.0 shares
                    bal_state = {"pusd": 390.00}
                    pos_state: dict[str, list[dict[str, Any]]] = {"rows": []}
                    bot._get_live_usdc_balance = AsyncMock(side_effect=lambda **_kw: bal_state["pusd"])  # type: ignore[method-assign]
                    bot.api.get_user_positions = AsyncMock(side_effect=lambda **_kw: (list(pos_state["rows"]), None))  # type: ignore[method-assign]
                    bot.api.get_user_activity = AsyncMock(return_value=([], None))  # type: ignore[method-assign]
                    bot.api.get_clob_market = AsyncMock(return_value={"closed": False, "tokens": []})  # type: ignore[method-assign]
                    bot.api.get_market_by_condition = AsyncMock(return_value=None)  # type: ignore[method-assign]

                    # Case 1: Negative cash drift (-$10.00 < -$4.00 limit) -> INSTANT Tick-1 Kill-Switch!
                    bal_state["pusd"] = 380.00
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_neg = await bot.reconcile_onchain_state()
                    self.assertFalse(r_neg["ok"])
                    self.assertFalse(r_neg["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Case 2: Positive drift > sum(missing_shares) + $0.50 (+$25.00 > 20.0 + 0.50) -> INSTANT Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 415.00  # +$25.00 drift for only 20.0 missing shares!
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_over = await bot.reconcile_onchain_state()
                    self.assertFalse(r_over["ok"])
                    self.assertFalse(r_over["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Case 3: Positive drift WITH ghost position present -> INSTANT Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 410.00  # +$20.00 matches missing shares, BUT ghost exists!
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_ghost_999",
                            "condition_id": "0xcond_ghost",
                            "title": "Ghost Position",
                            "outcome": "Yes",
                            "current_size": 10.0,
                            "current_value": 5.0,
                            "status": "OPEN",
                            "redeemable": False,
                        }
                    ]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_ghost = await bot.reconcile_onchain_state()
                    self.assertFalse(r_ghost["ok"])
                    self.assertFalse(r_ghost["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Case 4: Positive drift with missing_onchain == 0 (position still active on-chain) -> INSTANT Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 410.00  # +$20.00 unexplained surplus while tok_haz1 is still on-chain!
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_haz1",
                            "condition_id": "0xcond_haz1",
                            "title": "Hazard Test Market",
                            "outcome": "Yes",
                            "current_size": 20.0,
                            "current_value": 10.0,
                            "status": "OPEN",
                            "redeemable": False,
                        }
                    ]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_nomiss = await bot.reconcile_onchain_state()
                    self.assertFalse(r_nomiss["ok"])
                    self.assertFalse(r_nomiss["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Case 5: accounting_ok == False -> INSTANT Tick-1 KS even with explainable positive drift!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    pos_state["rows"] = []
                    bal_state["pusd"] = 410.00
                    # Corrupt DB cash without trades_log so accounting invariant breaks
                    await bot.db.conn.execute(
                        "UPDATE bots_state SET cash_usd = 392.00 WHERE bot_id = 'live_poly_copy'"
                    )
                    await bot.db.conn.commit()
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_acct = await bot.reconcile_onchain_state()
                    self.assertFalse(r_acct["ok"])
                    self.assertFalse(r_acct["pending_positive_drift"])
                    self.assertFalse(r_acct["accounting"]["accounting_ok"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]
                finally:
                    await bot.db.close()

            asyncio.run(_run())

    def test_whale_event_cap_blocks_same_whale_allows_other_whale_within_event_cap(self) -> None:
        """Audit 2026-12-24 Step 1: max 1 open position per single whale on normalized event_slug,
        while preserving 7% event_cap for a different whale independently entering the same match."""
        from datetime import datetime, timedelta, timezone

        from bot_poly_copy import PolyCopyBot
        from src.config import BotConfig, WalletConfig, load_config

        # 1) Verify live/config.copy.live.json enforces risk armor & max_positions_per_whale_per_event=1 (24h)
        live_cfg_path = REPO_ROOT / "live" / "config.copy.live.json"
        live_cfg = load_config(live_cfg_path)
        self.assertEqual(live_cfg.max_positions_per_whale_per_event, 1)
        self.assertAlmostEqual(live_cfg.whale_event_cooldown_hours, 24.0)
        self.assertAlmostEqual(live_cfg.max_event_exposure_pct, 0.07)
        self.assertAlmostEqual(live_cfg.trade_size_pct, 0.02)
        self.assertAlmostEqual(live_cfg.max_order_pct or 0.0, 2.5)
        self.assertEqual(live_cfg.max_open_positions_per_whale, 3)
        self.assertAlmostEqual(live_cfg.min_whale_price, 0.40)
        self.assertAlmostEqual(live_cfg.max_whale_price, 0.65)
        active_labels = sorted(w.label for w in live_cfg.tracked_wallets if w.is_active)
        self.assertEqual(active_labels, ["Limousin · Спорт"])
        inactive_labels = {w.label for w in live_cfg.tracked_wallets if not w.is_active}
        for name in ("Liquidifier", "CORGII", "Richidd", "LuckyLoo", "cornboy"):
            self.assertTrue(any(name in lbl for lbl in inactive_labels), f"{name} must remain inactive")

        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "live_whale_ev.db")
            w_lim = WalletConfig(
                address="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                label="Limousin · Спорт",
                is_active=True,
                ignore_whale_sells=True,
            )
            w_liq = WalletConfig(
                address="0x48185887c8dc95de60ee89722f1d0ee7894cbf0b",
                label="Liquidifier · Микс",
                is_active=True,
                ignore_whale_sells=True,
            )
            cfg = BotConfig(
                bot_id="live_poly_copy",
                db_path=db_path,
                sibling_sport_db_path="",
                initial_balance_usd=470.0,
                sizing_mode="percent",
                trade_size_pct=0.035,
                max_usd_per_market_pct=0.035,
                max_total_open_pct=0.75,
                min_cash_reserve_pct=0.25,
                max_buys_per_market=1,
                max_open_positions_per_whale=5,
                max_event_exposure_pct=0.07,
                max_positions_per_whale_per_event=1,
                min_whale_trade_usd=200.0,
                min_whale_price=0.40,
                max_whale_price=0.65,
                max_days_to_resolution=7.0,
                reaction_delay_sec=0.0,
                execution_mode="PAPER",
                tracked_wallets=[w_lim, w_liq],
            )
            bot = PolyCopyBot(cfg)

            async def _run() -> None:
                await bot.db.connect()
                try:
                    from src.db import TrackedWallet

                    await bot.db.ensure_bot_state("live_poly_copy", 470.0, "2026-12-24")
                    tw_lim = TrackedWallet(
                        address=w_lim.address.lower(),
                        label=w_lim.label,
                        is_active=True,
                        last_processed_ts=0,
                    )
                    tw_liq = TrackedWallet(
                        address=w_liq.address.lower(),
                        label=w_liq.label,
                        is_active=True,
                        last_processed_ts=0,
                    )

                    end_soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    fake_book = {
                        "bids": [{"price": "0.49", "size": "500"}],
                        "asks": [{"price": "0.50", "size": "500"}],
                    }
                    bot.api.get_orderbook = AsyncMock(return_value=fake_book)  # type: ignore[method-assign]
                    bot.api.get_market_end_date = AsyncMock(return_value=end_soon)  # type: ignore[method-assign]
                    bot.api.get_market_fee_schedule = AsyncMock(return_value=(0.01, 1.0))  # type: ignore[method-assign]

                    # Bet 1: Limousin buys Raptors ML on nba-tor-was-2026-12-22 -> ALLOWED
                    await bot._handle_whale_buy(
                        tw_lim,
                        {
                            "transaction_hash": "0xtx_lim_1",
                            "condition_id": "0xcond_rap_ml",
                            "token_id": "tok_rap_ml",
                            "outcome": "Raptors",
                            "title": "Raptors vs. Wizards",
                            "price": 0.50,
                            "usdc_size": 1000.0,
                            "event_slug": "nba-tor-was-2026-12-22",
                            "endDate": end_soon,
                        },
                    )
                    await asyncio.gather(*list(bot._bg_tasks))
                    open_after_1 = await bot.db.get_open_positions("live_poly_copy")
                    self.assertEqual(len(open_after_1), 1)
                    self.assertEqual(open_after_1[0].source_wallet, w_lim.address.lower())

                    # Bet 2: Same whale (Limousin) bets Spread -2.5 on SAME match (even via -more-markets suffix) -> SKIP_WHALE_EVENT_CAP!
                    await bot._handle_whale_buy(
                        tw_lim,
                        {
                            "transaction_hash": "0xtx_lim_2",
                            "condition_id": "0xcond_rap_spread",
                            "token_id": "tok_rap_spread",
                            "outcome": "Raptors",
                            "title": "Spread: Raptors (-2.5)",
                            "price": 0.50,
                            "usdc_size": 1000.0,
                            "event_slug": "nba-tor-was-2026-12-22-more-markets",
                            "endDate": end_soon,
                        },
                    )
                    await asyncio.gather(*list(bot._bg_tasks))
                    open_after_2 = await bot.db.get_open_positions("live_poly_copy")
                    self.assertEqual(len(open_after_2), 1)

                    cur = await bot.db.conn.execute(
                        "SELECT action, note FROM trades_log WHERE tx_hash = '0xtx_lim_2'"
                    )
                    row2 = await cur.fetchone()
                    self.assertIsNotNone(row2)
                    self.assertEqual(row2["action"], "SKIP_WHALE_EVENT_CAP")
                    self.assertIn("nba-tor-was-2026-12-22", row2["note"])

                    # Bet 3: Same whale on -total-corners suffix of the same match -> also SKIP_WHALE_EVENT_CAP!
                    await bot._handle_whale_buy(
                        tw_lim,
                        {
                            "transaction_hash": "0xtx_lim_3",
                            "condition_id": "0xcond_rap_corners",
                            "token_id": "tok_rap_corners",
                            "outcome": "Over",
                            "title": "Raptors vs Wizards Corners",
                            "price": 0.50,
                            "usdc_size": 1000.0,
                            "event_slug": "nba-tor-was-2026-12-22-total-corners",
                            "endDate": end_soon,
                        },
                    )
                    await asyncio.gather(*list(bot._bg_tasks))
                    cur = await bot.db.conn.execute(
                        "SELECT action FROM trades_log WHERE tx_hash = '0xtx_lim_3'"
                    )
                    row3 = await cur.fetchone()
                    self.assertEqual(row3["action"], "SKIP_WHALE_EVENT_CAP")

                    # Bet 4: DIFFERENT whale (Liquidifier) on the SAME event_slug within event_cap=7% (3.5% + 3.5%) -> ALLOWED!
                    await bot._handle_whale_buy(
                        tw_liq,
                        {
                            "transaction_hash": "0xtx_liq_1",
                            "condition_id": "0xcond_rap_ou",
                            "token_id": "tok_rap_ou",
                            "outcome": "Under",
                            "title": "Raptors vs. Wizards: O/U 225.5",
                            "price": 0.50,
                            "usdc_size": 1000.0,
                            "event_slug": "nba-tor-was-2026-12-22",
                            "endDate": end_soon,
                        },
                    )
                    await asyncio.gather(*list(bot._bg_tasks))
                    open_after_4 = await bot.db.get_open_positions("live_poly_copy")
                    self.assertEqual(len(open_after_4), 2)
                    self.assertEqual(
                        {p.source_wallet for p in open_after_4},
                        {w_lim.address.lower(), w_liq.address.lower()},
                    )

                    # Atomic DB check also enforces SKIP_WHALE_EVENT_CAP directly
                    c_ok, _, r_act, _ = await bot.db.commit_buy_atomic(
                        bot_id="live_poly_copy",
                        source_wallet=w_lim.address,
                        tx_hash="0xtx_lim_atomic",
                        condition_id="0xcond_rap_extra",
                        market_question="Extra market",
                        token_id="tok_rap_extra",
                        outcome="Yes",
                        wallet_price=0.50,
                        sim_price=0.50,
                        slippage_pct=0.0,
                        gross_usd=10.0,
                        shares=20.0,
                        fee_usd=0.1,
                        max_buys_per_market=1,
                        max_usd_per_market=20.0,
                        max_total_open_usd=350.0,
                        min_cash_reserve_usd=100.0,
                        event_slug="nba-tor-was-2026-12-22-more-markets",
                        max_event_exposure_usd=100.0,
                        max_positions_per_whale_per_event=1,
                    )
                    self.assertFalse(c_ok)
                    self.assertEqual(r_act, "SKIP_WHALE_EVENT_CAP")

                    # Once Limousin's position is CLOSED, Limousin may open a fresh position on the same event_slug
                    await bot.db.conn.execute(
                        "UPDATE positions SET status = 'CLOSED' WHERE id = ?",
                        (open_after_1[0].id,),
                    )
                    await bot.db.conn.commit()
                    cnt_after_close = await bot.db.get_whale_event_open_count(
                        "live_poly_copy", w_lim.address, event_slug="nba-tor-was-2026-12-22"
                    )
                    self.assertEqual(cnt_after_close, 0)
                finally:
                    await bot.db.close()

            asyncio.run(_run())

    def test_incident_2026_12_26_redeemable_drift_debounced_then_recovers_or_ks_on_tick2(self) -> None:
        """Reproduces 2026-12-26 06:25 UTC Nuggets vs. Warriors (+$32.02, 32.02 shares, pUSD+red vs DB):
        1) OPEN position (32.02 shares) with redeemable=$32.02 (missing_onchain=0 via condition_id match):
           - Tick 1: WARNING without pause;
           - Close position & clear redeemable -> RECONCILE_OK;
           - Persist across Tick 2 -> Kill-Switch.
        2) Exact live race: position resolves via data_api_redeem (DB_cash=$450.72 == pUSD=$450.72), while
           stale Data API /v2/positions STILL reports redeemable=$32.02 (missing_onchain=0, onchain=db):
           - Tick 1: WARNING without pause;
           - Stale redeemable clears -> RECONCILE_OK;
           - Stale redeemable persists on Tick 2 -> Kill-Switch.
        3) Instant Tick-1 Kill-Switch MUST remain enforced for unknown redeemable, drift > shares+$0.50,
           negative drift, ghost positions, and accounting_ok=False."""
        import time

        with tempfile.TemporaryDirectory() as td:
            bot = self._make_micro_live_bot(td, initial_balance=467.32)

            async def _run() -> None:
                await bot.db.connect()
                try:
                    await bot.db.ensure_bot_state("live_poly_copy", 467.32, "2026-12-26")
                    # Open Nuggets vs. Warriors: cost=$16.60, shares=32.02 -> DB cash = $450.72
                    await bot.db.commit_buy(
                        bot_id="live_poly_copy",
                        source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                        tx_hash="0xtx_nug_117",
                        condition_id="0xcond_nug_war_2365",
                        market_question="Nuggets vs. Warriors: O/U 236.5",
                        token_id="tok_nug_under",
                        outcome="Under",
                        wallet_price=0.5184,
                        sim_price=0.5184,
                        slippage_pct=0.0,
                        gross_usd=16.60,
                        shares=32.02,
                        fee_usd=0.0,
                        note="exec=live",
                    )

                    bal_state = {"pusd": 450.72}
                    pos_state: dict[str, list[dict[str, Any]]] = {
                        "rows": [
                            # Token still shown active (missing_onchain == 0) while redeemable row reports $32.02
                            {
                                "token_id": "tok_nug_under",
                                "condition_id": "0xcond_nug_war_2365",
                                "title": "Nuggets vs. Warriors: O/U 236.5",
                                "outcome": "Under",
                                "current_size": 32.02,
                                "current_value": 16.60,
                                "status": "OPEN",
                                "redeemable": False,
                            },
                            {
                                "token_id": "",
                                "condition_id": "0xcond_nug_war_2365",
                                "title": "Nuggets vs. Warriors: O/U 236.5",
                                "outcome": "Under",
                                "current_size": 32.02,
                                "current_value": 32.02,
                                "status": "REDEEMABLE",
                                "redeemable": True,
                            },
                        ]
                    }
                    clob_resolved = {"flag": False}

                    bot._get_live_usdc_balance = AsyncMock(side_effect=lambda **_kw: bal_state["pusd"])  # type: ignore[method-assign]
                    bot.api.get_user_positions = AsyncMock(side_effect=lambda **_kw: (list(pos_state["rows"]), None))  # type: ignore[method-assign]
                    bot.api.get_user_activity = AsyncMock(return_value=([], None))  # type: ignore[method-assign]
                    bot.api.get_clob_market = AsyncMock(  # type: ignore[method-assign]
                        side_effect=lambda cid: (
                            {
                                "closed": True,
                                "tokens": [
                                    {"token_id": "tok_nug_under", "outcome": "Under", "winner": True},
                                    {"token_id": "tok_nug_over", "outcome": "Over", "winner": False},
                                ],
                            }
                            if clob_resolved["flag"] and cid == "0xcond_nug_war_2365"
                            else {"closed": False, "tokens": []}
                        )
                    )
                    bot.api.get_market_by_condition = AsyncMock(return_value=None)  # type: ignore[method-assign]

                    # Part 1a: Tick 1 with OPEN 32.02sh position & redeemable=$32.02 (missing_onchain=0) -> WARNING, NO PAUSE!
                    with self.assertLogs("poly_copy", level="WARNING") as cm1:
                        r1 = await bot.reconcile_onchain_state()
                    self.assertFalse(r1["ok"])
                    self.assertTrue(r1["pending_positive_drift"])
                    self.assertEqual(r1["missing_onchain_count"], 0)
                    self.assertEqual(r1["redeemable_open_matched_count"], 1)
                    self.assertAlmostEqual(r1["redeemable_usd"], 32.02, places=2)
                    self.assertEqual(r1["positive_drift_ticks"], 1)
                    self.assertTrue(any("RECONCILE_POSITIVE_DRIFT_PENDING_RESOLVE" in ln for ln in cm1.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]
                    self.assertEqual(bot.tg.notify_kill_switch.await_count, 0)

                    # Part 1b: Position closes via clob_winner & on-chain settles -> RECONCILE_OK, counter reset!
                    clob_resolved["flag"] = True
                    bal_state["pusd"] = 482.74  # 450.72 + 32.02
                    pos_state["rows"] = []
                    with self.assertLogs("poly_copy", level="INFO") as cm_ok:
                        r_ok = await bot.reconcile_onchain_state()
                    self.assertTrue(r_ok["ok"], r_ok)
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 0)
                    self.assertTrue(any("RECONCILE_OK" in ln for ln in cm_ok.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Part 1c: Persistent redeemable=$32.02 on OPEN position across 2 ticks -> Tick 2 Kill-Switch!
                    clob_resolved["flag"] = False
                    await bot.db.commit_buy(
                        bot_id="live_poly_copy",
                        source_wallet="0x32bb3f0f842da76d3c3bba7d6d76376334733c1a",
                        tx_hash="0xtx_nug_stuck",
                        condition_id="0xcond_nug_stuck",
                        market_question="Nuggets vs. Warriors Stuck",
                        token_id="tok_nug_stuck",
                        outcome="Under",
                        wallet_price=0.5184,
                        sim_price=0.5184,
                        slippage_pct=0.0,
                        gross_usd=16.60,
                        shares=32.02,
                        fee_usd=0.0,
                        note="exec=live",
                    )
                    # DB cash = 482.74 - 16.60 = 466.14
                    bal_state["pusd"] = 466.14
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_nug_stuck",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 16.60,
                            "status": "OPEN",
                            "redeemable": False,
                        },
                        {
                            "token_id": "",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        },
                    ]
                    r_st1 = await bot.reconcile_onchain_state()
                    self.assertTrue(r_st1["pending_positive_drift"])
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    with self.assertLogs("poly_copy", level="CRITICAL") as cm_ks2:
                        r_st2 = await bot.reconcile_onchain_state()
                    self.assertFalse(r_st2["ok"])
                    self.assertFalse(r_st2["pending_positive_drift"])
                    self.assertTrue(any("RECONCILE_DRIFT" in ln for ln in cm_ks2.output))
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Part 2: EXACT 2026-12-26 06:25 UTC live race — data_api_redeem closes position inside
                    # reconcile_onchain_state (pUSD == DB_cash), while stale /v2/positions STILL returns redeemable=$32.02!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 498.16  # 466.14 + 32.02 already paid on-chain by AutoRedeem!
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_nug_stuck",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        }
                    ]
                    bot.api.get_user_activity = AsyncMock(  # type: ignore[method-assign]
                        return_value=(
                            [
                                {
                                    "type": "REDEEM",
                                    "token_id": "tok_nug_stuck",
                                    "condition_id": "0xcond_nug_stuck",
                                    "usdc_size": 32.02,
                                    "transaction_hash": "0xbb45ccfb098fc618",
                                    "timestamp": int(time.time()),
                                }
                            ],
                            None,
                        )
                    )
                    # Tick 1: resolves tok_nug_stuck (DB_cash=$498.16 == pUSD=$498.16), stale red=$32.02 -> WARNING, NO PAUSE!
                    with self.assertLogs("poly_copy", level="WARNING") as cm_stale1:
                        r_stale1 = await bot.reconcile_onchain_state()
                    self.assertEqual(r_stale1["redeem_resolved_count"], 1)
                    self.assertEqual(r_stale1["stale_redeemable_closed_count"], 1)
                    self.assertTrue(r_stale1["pending_positive_drift"])
                    self.assertAlmostEqual(r_stale1["cash_drift_usd"], 32.02, places=2)
                    self.assertTrue(any("RECONCILE_POSITIVE_DRIFT_PENDING_RESOLVE" in ln for ln in cm_stale1.output))
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Data API cache clears stale redeemable -> RECONCILE_OK!
                    pos_state["rows"] = []
                    r_stale_ok = await bot.reconcile_onchain_state()
                    self.assertTrue(r_stale_ok["ok"], r_stale_ok)
                    self.assertEqual(bot._reconcile_pos_drift_ticks, 0)

                    # Part 2b: Stale redeemable persisting across 2 consecutive ticks -> Tick 2 Kill-Switch!
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_nug_stuck",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        }
                    ]
                    r_sp1 = await bot.reconcile_onchain_state()
                    self.assertTrue(r_sp1["pending_positive_drift"])
                    self.assertTrue((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_sp2 = await bot.reconcile_onchain_state()
                    self.assertFalse(r_sp2["ok"])
                    self.assertFalse(r_sp2["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # Part 3: Hazards MUST STILL trigger INSTANT Tick-1 Kill-Switch!
                    # 3a: Unknown redeemable ($32.02 with 0 matching OPEN or recently CLOSED DB positions) -> Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bot.api.get_user_activity = AsyncMock(return_value=([], None))  # type: ignore[method-assign]
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_foreign_unknown",
                            "condition_id": "0xcond_foreign_unknown",
                            "title": "Unknown Market",
                            "outcome": "Yes",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        }
                    ]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_unk = await bot.reconcile_onchain_state()
                    self.assertFalse(r_unk["ok"])
                    self.assertFalse(r_unk["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # 3b: Negative drift (-$10) even while stale redeemable exists -> Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    pos_state["rows"] = []
                    bal_state["pusd"] = 488.16  # -$10.00 vs DB=$498.16
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_neg = await bot.reconcile_onchain_state()
                    self.assertFalse(r_neg["ok"])
                    self.assertFalse(r_neg["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # 3c: Stale redeemable ($32.02) PLUS unexplained pUSD surplus (+$10 => +$42.02 > 32.02+0.50) -> Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 508.16  # +$10 unexplained pUSD!
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_nug_stuck",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        }
                    ]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_excess = await bot.reconcile_onchain_state()
                    self.assertFalse(r_excess["ok"])
                    self.assertFalse(r_excess["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # 3d: Ghost position alongside explainable redeemable -> Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    bal_state["pusd"] = 498.16
                    pos_state["rows"] = [
                        {
                            "token_id": "tok_nug_stuck",
                            "condition_id": "0xcond_nug_stuck",
                            "title": "Nuggets vs. Warriors Stuck",
                            "outcome": "Under",
                            "current_size": 32.02,
                            "current_value": 32.02,
                            "status": "REDEEMABLE",
                            "redeemable": True,
                        },
                        {
                            "token_id": "tok_ghost_red",
                            "condition_id": "0xcond_ghost_red",
                            "title": "Ghost With Redeemable",
                            "outcome": "Yes",
                            "current_size": 10.0,
                            "current_value": 5.0,
                            "status": "OPEN",
                            "redeemable": False,
                        },
                    ]
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_gred = await bot.reconcile_onchain_state()
                    self.assertFalse(r_gred["ok"])
                    self.assertFalse(r_gred["pending_positive_drift"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]

                    # 3e: accounting_ok=False alongside explainable redeemable -> Tick-1 KS!
                    await bot.db.set_bot_active("live_poly_copy", True, None)
                    pos_state["rows"] = [pos_state["rows"][0]]
                    await bot.db.conn.execute(
                        "UPDATE bots_state SET cash_usd = 500.16 WHERE bot_id = 'live_poly_copy'"
                    )
                    await bot.db.conn.commit()
                    with self.assertLogs("poly_copy", level="CRITICAL"):
                        r_accred = await bot.reconcile_onchain_state()
                    self.assertFalse(r_accred["ok"])
                    self.assertFalse(r_accred["pending_positive_drift"])
                    self.assertFalse(r_accred["accounting"]["accounting_ok"])
                    self.assertFalse((await bot.db.get_bot_state("live_poly_copy")).is_active)  # type: ignore[union-attr]
                finally:
                    await bot.db.close()

            asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
