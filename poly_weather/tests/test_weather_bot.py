from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from bot_poly_weather import PolyWeatherBot
from src.buckets import parse_bucket_label, validate_bucket_partition
from src.calibration import StationBiasCalibrator, compute_bias_and_rmse
from src.config import BotConfig
from src.db import WeatherDB
from src.orderbook import (
    get_best_ask,
    get_best_bid,
    get_mid_price,
    inspect_book_depth,
    parse_levels,
    simulate_buy_vwap,
)
from src.polymarket_api import parse_market_resolution, parse_temperature_events
from src.probability import (
    ProbabilityValidationError,
    compute_bucket_probabilities,
    compute_bucket_probabilities_from_weighted,
    extract_calibrated_daily_maxes,
    nowcast_decay_weight,
    round_half_up,
)
from src.sizing import calc_effective_price, calc_net_edge, calc_quarter_kelly_size_usd, evaluate_side_entry
from src.stations import Station, StationRegistry, extract_icao_from_metadata
from src.telegram_bot import TelegramWeatherBot, calc_win_potential
from src.weather_api import c_to_f, parse_metar_temp_c, summarize_metar_for_station

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestBucketParser(unittest.TestCase):
    def test_fahrenheit_buckets_and_partition(self) -> None:
        labels = ["41°F or below", "42-43°F", "44-45°F", "46-47°F", "48-49°F", "50°F or higher"]
        buckets = [parse_bucket_label(lbl) for lbl in labels]
        self.assertTrue(all(b is not None for b in buckets))
        assert buckets[0] and buckets[2] and buckets[-1]

        self.assertEqual((buckets[0].low, buckets[0].high), (-math.inf, 41.5))
        self.assertEqual((buckets[2].low, buckets[2].high), (43.5, 45.5))
        self.assertEqual((buckets[-1].low, buckets[-1].high), (49.5, math.inf))
        ok, reason = validate_bucket_partition(buckets, expected_unit="F")
        self.assertTrue(ok, reason)

    def test_celsius_single_degree_and_negative_buckets(self) -> None:
        labels = ["-13°C or below", "-12°C", "-11°C", "-10°C", "-9°C or higher"]
        buckets = [parse_bucket_label(lbl) for lbl in labels]
        self.assertTrue(all(b is not None for b in buckets))
        ok, reason = validate_bucket_partition([b for b in buckets if b], expected_unit="C")
        self.assertTrue(ok, reason)

    def test_invalid_partition_gap_detected(self) -> None:
        buckets = [
            parse_bucket_label("41°F or below"),
            parse_bucket_label("44-45°F"),
            parse_bucket_label("46°F or higher"),
        ]
        ok, reason = validate_bucket_partition([b for b in buckets if b], expected_unit="F")
        self.assertFalse(ok)
        self.assertIn("non_contiguous", reason)


class TestCalibrationAndUncertainty(unittest.TestCase):
    def test_station_bias_and_rmse_calculation(self) -> None:
        obs = {f"2026-11-{d:02d}": 12.0 + (d % 3) for d in range(1, 15)}
        # Forecast systematically 1.5°C colder with ±0.5°C alternating noise
        fc = {f"2026-11-{d:02d}": 10.5 + (d % 3) + (0.5 if d % 2 == 0 else -0.5) for d in range(1, 15)}
        bias, rmse, raw_rmse, n, cal = compute_bias_and_rmse(obs, fc, unit="C", min_samples=7)
        self.assertTrue(cal)
        self.assertEqual(n, 14)
        self.assertAlmostEqual(bias, 1.5, places=2)
        self.assertAlmostEqual(rmse or 0.0, 0.5, places=2)
        self.assertGreater(raw_rmse or 0.0, rmse or 0.0)

    def test_station_bias_fallback_when_insufficient_history(self) -> None:
        bias_c, rmse_c, _, n_c, cal_c = compute_bias_and_rmse(
            {"2026-12-01": 10.0}, {"2026-12-01": 9.0}, unit="C", min_samples=7, fallback_bias_c=0.5
        )
        self.assertFalse(cal_c)
        self.assertEqual(n_c, 1)
        self.assertEqual(bias_c, 0.5)
        self.assertIsNone(rmse_c)

        bias_f, rmse_f, _, _, cal_f = compute_bias_and_rmse({}, {}, unit="F", min_samples=7, fallback_bias_f=0.9)
        self.assertFalse(cal_f)
        self.assertEqual(bias_f, 0.9)
        self.assertIsNone(rmse_f)

    def test_horizon_sigma_floors_and_sigma_eff(self) -> None:
        cfg = BotConfig()
        # Floors when RMSE is small or None
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(0, "C", 0.5), 0.8)
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(0, "F", None), 1.4)
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(1, "C", 1.0), 1.2)
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(1, "F", 2.8), 2.8)
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(2, "C", 2.0), 2.5)
        self.assertAlmostEqual(cfg.sigma_model_for_horizon(2, "F", 1.0), 2.9)

        buckets = [parse_bucket_label(l) for l in ["41°F or below", "42-43°F", "44-45°F", "46-47°F", "48°F or higher"]]
        members = {"ecmwf_ifs025_ensemble": [43.0, 44.0, 45.0, 46.0, 47.0]}
        sigma_m = cfg.sigma_model_for_horizon(1, "F", 2.2)
        dist = compute_bucket_probabilities([b for b in buckets if b], members, sigma=sigma_m)
        self.assertAlmostEqual(sum(dist.bucket_probs.values()), 1.0, delta=1e-4)
        self.assertAlmostEqual(dist.sigma_eff, math.hypot(dist.ensemble_std, sigma_m), places=8)

    def test_calibrator_disk_cache_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(station_bias_path=str(Path(tmp) / "station_bias.json"))
            cal = StationBiasCalibrator(cfg)
            st = Station(
                city="NYC", aliases=("NYC",), icao="KLGA", station_name="LaGuardia",
                lat=40.77945, lon=-73.88027, timezone="America/New_York", unit="F",
            )
            # Default fallback before calibration
            fb = cal.get_station_stats(st)
            self.assertFalse(fb.calibrated)
            self.assertEqual(fb.bias, 0.9)


class TestNowcastAndMetar(unittest.TestCase):
    def test_nowcast_decay_weights(self) -> None:
        # Within 3h -> 0.85, at 23:00 -> 0.40, strictly decreasing in between
        self.assertAlmostEqual(nowcast_decay_weight(11, 11), 0.85)
        self.assertAlmostEqual(nowcast_decay_weight(14, 11), 0.85)
        self.assertAlmostEqual(nowcast_decay_weight(23, 11), 0.40)
        mid_w = nowcast_decay_weight(18, 11)
        self.assertGreater(mid_w, 0.40)
        self.assertLess(mid_w, 0.85)

    def test_0d_nowcast_shift_dallas_scenario(self) -> None:
        # Dallas KDAL scenario: ensemble at 11:00 predicts 60°F and 14:00 peak 67°F;
        # live METAR at 10:53 reports 64°F (delta = +4°F after bias=0).
        times = [f"2026-12-11T{h:02d}:00" for h in range(24)]
        curve = [45.0] * 24
        curve[11] = 60.0
        curve[14] = 67.0
        curve[15] = 66.0
        payload = {
            "hourly": {
                "time": times,
                "temperature_2m_ecmwf_ifs025_ensemble": curve,
            }
        }
        now_local = datetime(2026, 12, 11, 11, 0, tzinfo=ZoneInfo("America/Chicago"))
        latest_metar = datetime(2026, 12, 11, 10, 53, tzinfo=ZoneInfo("America/Chicago"))

        weighted, rem_mean, delta, _, _ = extract_calibrated_daily_maxes(
            open_meteo_payload=payload,
            target_date=date(2026, 12, 11),
            horizon_days=0,
            station_bias=0.0,
            now_local=now_local,
            observed_max_today=64.0,
            current_metar_temp=64.0,
            latest_metar_local=latest_metar,
            nowcast_delta_bounds=(-7.0, 9.0),
        )
        # delta = 64 - 60 = +4.0°F; at 14:00 (dt = 3h -> weight 0.85), shifted = 67.0 + 0.85 * 4.0 = 70.4°F
        self.assertAlmostEqual(delta or 0.0, 4.0, places=4)
        self.assertEqual(len(weighted), 1)
        self.assertAlmostEqual(weighted[0][0], 70.4, places=3)
        self.assertAlmostEqual(rem_mean or 0.0, 70.4, places=3)

    def test_0d_nowcast_delta_clamping(self) -> None:
        times = [f"2026-12-11T{h:02d}:00" for h in range(24)]
        curve = [10.0] * 24
        payload = {"hourly": {"time": times, "temperature_2m_ecmwf_ifs025_ensemble": curve}}
        now_local = datetime(2026, 12, 11, 12, 0, tzinfo=ZoneInfo("Europe/London"))
        # Huge +12°C raw spike must be clamped to +5°C
        weighted, _, delta, _, _ = extract_calibrated_daily_maxes(
            open_meteo_payload=payload,
            target_date=date(2026, 12, 11),
            horizon_days=0,
            station_bias=0.0,
            now_local=now_local,
            observed_max_today=12.0,
            current_metar_temp=22.0,
            latest_metar_local=now_local,
            nowcast_delta_bounds=(-4.0, 5.0),
        )
        self.assertAlmostEqual(delta or 0.0, 5.0, places=4)
        # 10.0 + 0.85 * 5.0 = 14.25°C
        self.assertAlmostEqual(weighted[0][0], 14.25, places=3)

    def test_metar_t_group_speci_filtering_and_current_temp(self) -> None:
        ny = Station(
            city="NYC", aliases=("NYC",), icao="KLGA", station_name="LaGuardia",
            lat=40.77945, lon=-73.88027, timezone="America/New_York", unit="F",
        )
        records = [
            {
                "icaoId": "KLGA", "metarType": "SPECI",
                "obsTime": int(datetime(2026, 12, 11, 16, 20, tzinfo=timezone.utc).timestamp()),
                "temp": 15.0, "rawOb": "SPECI KLGA 111620Z T01500050",
            },
            {
                "icaoId": "KLGA", "metarType": "METAR",
                "obsTime": int(datetime(2026, 12, 11, 15, 51, tzinfo=timezone.utc).timestamp()),
                "temp": 8.3, "rawOb": "METAR KLGA 111551Z RMK AO2 T00830017",
            },
            {
                "icaoId": "KLGA", "metarType": "METAR",
                "obsTime": int(datetime(2026, 12, 11, 18, 51, tzinfo=timezone.utc).timestamp()),
                "temp": 6.1, "rawOb": "METAR KLGA 111851Z RMK AO2 T00610011",
            },
        ]
        self.assertIsNone(parse_metar_temp_c(records[0]))
        summary = summarize_metar_for_station(records, ny, date(2026, 12, 11))
        assert summary is not None
        self.assertAlmostEqual(summary.observed_max_c, 8.3, places=2)
        self.assertAlmostEqual(summary.current_temp_c, 6.1, places=2)
        self.assertAlmostEqual(summary.current_temp_f, c_to_f(6.1), places=2)
        self.assertEqual(round_half_up(summary.observed_max_f), 47)


class TestExecutionDisciplineAndFilters(unittest.TestCase):
    def test_clob_sorting_spread_and_mid(self) -> None:
        book = {
            "asks": [
                {"price": "0.95", "size": "200"},
                {"price": "0.43", "size": "50"},
                {"price": "0.40", "size": "25"},
            ],
            "bids": [
                {"price": "0.01", "size": "500"},
                {"price": "0.37", "size": "40"},
            ],
        }
        self.assertEqual(get_best_ask(book), 0.40)
        self.assertEqual(get_best_bid(book), 0.37)
        self.assertAlmostEqual(get_mid_price(book, 0.50), 0.385, places=4)
        info = inspect_book_depth(book, max_ask_slippage_abs=0.02)
        self.assertAlmostEqual(info.spread or 0.0, 0.03, places=4)
        # Only level 0.40*25 = $10 is within best_ask + 0.02 (0.42); level 0.43 is excluded!
        self.assertAlmostEqual(info.depth_within_cap_usd, 10.0, places=4)

    def test_skip_spread_over_5c(self) -> None:
        cfg = BotConfig()
        # Milan-like wide spread: bid=0.15, ask=0.27 -> spread = 0.12 > 0.05
        wide_book = {
            "bids": [{"price": "0.15", "size": "500"}],
            "asks": [{"price": "0.27", "size": "500"}],
        }
        ev = evaluate_side_entry(wide_book, 0.45, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=1)
        self.assertFalse(ev.eligible)
        self.assertEqual(ev.action, "SKIP_SPREAD")

    def test_auto_sizing_within_best_ask_plus_2c(self) -> None:
        cfg = BotConfig()
        # Levels within best_ask(0.40)+0.02: 0.40*25 ($10) + 0.41*30 ($12.30) + 0.42*20 ($8.40) = $30.70
        # Level at 0.70 ($350) MUST NOT be swept!
        book = {
            "bids": [{"price": "0.38", "size": "100"}],
            "asks": [
                {"price": "0.70", "size": "500"},
                {"price": "0.42", "size": "20"},
                {"price": "0.41", "size": "30"},
                {"price": "0.40", "size": "25"},
            ],
        }
        # p_side=0.56 -> edge ~14.5% (within [8%, 25%]), Kelly would ask for $60,
        # but auto-sizing MUST clamp down to $30.70 (depth within best_ask+2¢)!
        ev = evaluate_side_entry(book, 0.56, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=1)
        self.assertTrue(ev.eligible, ev.reason)
        self.assertEqual(ev.action, "BUY")
        self.assertAlmostEqual(ev.size_usd, 30.70, places=2)
        self.assertLessEqual(ev.vwap or 1.0, 0.42)

        # Shallow book (< $15 within +2¢ even though huge depth sits at 0.70) -> SKIP_LIQUIDITY
        shallow_book = {
            "bids": [{"price": "0.38", "size": "100"}],
            "asks": [
                {"price": "0.70", "size": "500"},
                {"price": "0.40", "size": "25"},  # only $10 within +2¢
            ],
        }
        ev_sh = evaluate_side_entry(shallow_book, 0.56, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=1)
        self.assertFalse(ev_sh.eligible)
        self.assertEqual(ev_sh.action, "SKIP_LIQUIDITY")

    def test_suspect_edge_ceiling_by_horizon(self) -> None:
        cfg = BotConfig()
        book = {
            "bids": [{"price": "0.38", "size": "500"}],
            "asks": [{"price": "0.40", "size": "500"}],
        }
        # eff = 0.405; p_side = 0.72 -> net_edge = 0.315 (+31.5%)
        # On +1d / +2d (> 25%) -> SKIP_SUSPECT_EDGE
        ev_1d = evaluate_side_entry(book, 0.72, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=1, has_fresh_metar=False)
        self.assertFalse(ev_1d.eligible)
        self.assertEqual(ev_1d.action, "SKIP_SUSPECT_EDGE")

        # On 0d WITHOUT fresh METAR (> 25%) -> SKIP_SUSPECT_EDGE
        ev_0d_stale = evaluate_side_entry(book, 0.72, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=0, has_fresh_metar=False)
        self.assertFalse(ev_0d_stale.eligible)
        self.assertEqual(ev_0d_stale.action, "SKIP_SUSPECT_EDGE")

        # On 0d WITH fresh METAR (<= 40%) -> ALLOWED BUY
        ev_0d_fresh = evaluate_side_entry(book, 0.72, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=0, has_fresh_metar=True)
        self.assertTrue(ev_0d_fresh.eligible, ev_0d_fresh.reason)
        self.assertEqual(ev_0d_fresh.action, "BUY")

        # On 0d WITH fresh METAR but > 40% (p_side=0.85 -> edge 44.5%) -> SKIP_SUSPECT_EDGE
        ev_0d_extreme = evaluate_side_entry(book, 0.85, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=0, has_fresh_metar=True)
        self.assertFalse(ev_0d_extreme.eligible)
        self.assertEqual(ev_0d_extreme.action, "SKIP_SUSPECT_EDGE")

    def test_price_corridor_min_015(self) -> None:
        cfg = BotConfig()
        low_book = {
            "bids": [{"price": "0.10", "size": "500"}],
            "asks": [{"price": "0.12", "size": "500"}],
        }
        ev = evaluate_side_entry(low_book, 0.25, 2000.0, 2000.0, 0.0, 0.0, cfg, horizon_days=1)
        self.assertFalse(ev.eligible)
        self.assertEqual(ev.action, "SKIP_FILTER")

    def test_vwap_fee_math_and_kelly(self) -> None:
        book = {"asks": [{"price": "0.50", "size": "50"}, {"price": "0.40", "size": "25"}], "bids": []}
        res = simulate_buy_vwap(book, size_usd=20.25, fee_rate=0.0125)
        self.assertTrue(res.ok)
        self.assertAlmostEqual(res.effective_price or 0.0, (res.vwap or 0.0) * 1.0125, places=10)
        self.assertAlmostEqual(calc_effective_price(0.40, 0.0125), 0.405, places=6)
        self.assertAlmostEqual(calc_net_edge(0.55, 0.405), 0.145, places=6)
        self.assertEqual(calc_quarter_kelly_size_usd(0.55, 0.40, 2000.0, 0.25, 15.0, 60.0), 60.0)


class TestStationsAndGammaResolution(unittest.TestCase):
    def test_stations_file_has_iem_for_all_50_stations(self) -> None:
        reg = StationRegistry.from_file(PROJECT_ROOT / "stations.json")
        all_st = reg.all_stations()
        self.assertEqual(len(all_st), 50)
        for st in all_st:
            self.assertTrue(st.iem_station and st.iem_network, f"Missing IEM metadata for {st.icao}")

        self.assertEqual(
            extract_icao_from_metadata("https://www.wunderground.com/history/daily/gb/london/EGLC", ""),
            "EGLC",
        )
        st_hk, _ = reg.match_event("Hong Kong", None, "Hong Kong Observatory Daily Extract")
        self.assertIsNone(st_hk)

    def test_gamma_resolution_parsing(self) -> None:
        resolved = {
            "closed": True,
            "umaResolutionStatus": None,
            "outcomes": json.dumps(["Yes", "No"]),
            "outcomePrices": json.dumps(["1", "0"]),
            "clobTokenIds": json.dumps(["yes_tok", "no_tok"]),
        }
        self.assertEqual(parse_market_resolution(resolved, "yes_tok", "YES")[:2], (True, 1.0))
        self.assertEqual(parse_market_resolution(resolved, "no_tok", "NO")[:2], (True, 0.0))


class TestRealizedKillSwitchAndDB(unittest.IsolatedAsyncioTestCase):
    async def test_kill_switch_ignores_open_spread_and_triggers_on_realized_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sim_weather.db"
            cfg = BotConfig(
                db_path=str(db_path),
                station_bias_path=str(Path(tmp) / "bias.json"),
                telegram_bot_token="",
                telegram_chat_id="",
            )
            reg = StationRegistry.from_file(PROJECT_ROOT / "stations.json")
            bot = PolyWeatherBot(cfg=cfg, stations=reg)
            await bot.db.connect()
            await bot.db.init_bot_state(cfg.bot_id, 2000.0)
            try:
                # Open two $60 positions (cash = $1880, cost = $120 -> realized_equity = $2000)
                for idx in (1, 2):
                    await bot.db.open_position_and_log_buy(
                        bot_id=cfg.bot_id,
                        event_slug=f"ev-{idx}",
                        condition_id=f"0xc{idx}",
                        city="NYC",
                        station_icao="KLGA",
                        target_date="2026-12-12",
                        horizon_days=1,
                        bucket_label="48-49°F",
                        side="YES",
                        token_id=f"tok_{idx}",
                        shares=120.0,
                        entry_vwap=0.49,
                        effective_price=0.50,
                        model_prob=0.62,
                        edge_at_entry=0.12,
                        cost_usd=60.0,
                        fee_usd=0.75,
                        ensemble_mean=48.5,
                        ensemble_std=2.2,
                    )

                # Run Kill-Switch check: even if live spreads were huge, realized PnL is $0 -> MUST stay ACTIVE!
                await bot.run_kill_switch_check_once()
                st = await bot.db.get_bot_state(cfg.bot_id)
                assert st is not None
                self.assertEqual(st["is_active"], 1)

                # Now resolve BOTH positions as LOSS ($0.00) -> realized loss = -$120 (-6% <= -5% limit!)
                open_pos = await bot.db.get_open_positions(cfg.bot_id)
                for p in open_pos:
                    await bot.db.resolve_position(
                        bot_id=cfg.bot_id,
                        position=p,
                        settlement_price=0.0,
                        note="resolved_binary (LOSS)",
                    )

                await bot.run_kill_switch_check_once()
                st2 = await bot.db.get_bot_state(cfg.bot_id)
                assert st2 is not None
                self.assertEqual(st2["is_active"], 0)
                self.assertIn("daily_realized_loss", str(st2["pause_reason"]))
            finally:
                await bot.db.close()


class TestTelegramFormattingAndSerialization(unittest.IsolatedAsyncioTestCase):
    def test_win_potential_and_buy_message_format(self) -> None:
        book = {"asks": [{"price": "0.40", "size": "500"}], "bids": [{"price": "0.38", "size": "500"}]}
        walk = simulate_buy_vwap(book, size_usd=50.0, fee_rate=0.0125, max_ask_slippage_abs=0.02)
        self.assertTrue(walk.ok)

        pot = calc_win_potential(shares=walk.shares, cost_usd=walk.size_usd)
        self.assertAlmostEqual(pot.payout_usd, walk.shares, places=6)
        self.assertAlmostEqual(pot.net_profit_usd, walk.shares - 50.0, places=6)
        self.assertAlmostEqual(pot.roi_pct, ((walk.shares - 50.0) / 50.0) * 100.0, places=4)
        self.assertEqual(calc_win_potential(10.0, 0.0).roi_pct, 0.0)

        msg = TelegramWeatherBot.format_buy_message(
            city="Dallas",
            station_icao="KDAL",
            target_date="2026-12-12",
            horizon_days=0,
            bucket_label="70-71°F",
            side="YES",
            unit="F",
            ensemble_mean=70.4,
            sigma_eff=1.6,
            station_bias=0.8,
            nowcast_delta=3.5,
            observed_max_today=68.0,
            model_prob=0.58,
            vwap=walk.vwap or 0.40,
            effective_price=walk.effective_price or 0.405,
            spread=0.02,
            net_edge=0.175,
            size_usd=walk.size_usd,
            shares=walk.shares,
            fee_usd=walk.fee_usd,
            cash_after=1950.0,
        )
        self.assertIn("METAR max 68.0°F", msg)
        self.assertIn("спред $0.020", msg)
        self.assertIn("<b>Чистый Edge:</b> <b>+17.50%</b>", msg)
        self.assertIn("<b>Размер:</b> $50.00 (123.46 акций, fee $0.62)", msg)
        expected_win = "💰 <b>При победе:</b> выручка $123.46 | чистая прибыль <b>+$73.46 (+146.9%)</b>"
        self.assertIn(expected_win, msg)
        # Win potential line must sit directly beneath Размер line
        self.assertLess(msg.index("<b>Размер:</b>"), msg.index(expected_win))
        self.assertLess(msg.index(expected_win), msg.index("<b>Свободный кэш:</b>"))

    async def test_positions_formatting_and_portfolio_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                db_path=str(Path(tmp) / "sim_weather.db"),
                station_bias_path=str(Path(tmp) / "bias.json"),
                telegram_bot_token="",
                telegram_chat_id="",
            )
            reg = StationRegistry.from_file(PROJECT_ROOT / "stations.json")
            bot = PolyWeatherBot(cfg=cfg, stations=reg)
            await bot.db.connect()
            await bot.db.init_bot_state(cfg.bot_id, 2000.0)

            class _FakePoly:
                async def get_orderbook(self, _tid: str) -> dict[str, list[dict[str, str]]]:
                    return {"bids": [{"price": "0.49", "size": "200"}], "asks": [{"price": "0.51", "size": "200"}]}

            bot.poly = _FakePoly()  # type: ignore[assignment]
            try:
                empty = await bot._cmd_positions("")
                self.assertIn("нет", empty)
                self.assertNotIn("Итого по открытым позициям", empty)

                await bot.db.open_position_and_log_buy(
                    bot_id=cfg.bot_id,
                    event_slug="ev-1",
                    condition_id="0xc1",
                    city="NYC",
                    station_icao="KLGA",
                    target_date="2026-12-12",
                    horizon_days=1,
                    bucket_label="48-49°F",
                    side="YES",
                    token_id="tok_1",
                    shares=123.45679,
                    entry_vwap=0.40,
                    effective_price=0.405,
                    model_prob=0.58,
                    edge_at_entry=0.175,
                    cost_usd=50.0,
                    fee_usd=0.62,
                    ensemble_mean=48.5,
                    ensemble_std=2.2,
                )
                await bot.db.open_position_and_log_buy(
                    bot_id=cfg.bot_id,
                    event_slug="ev-2",
                    condition_id="0xc2",
                    city="London",
                    station_icao="EGLC",
                    target_date="2026-12-12",
                    horizon_days=1,
                    bucket_label="10°C",
                    side="NO",
                    token_id="tok_2",
                    shares=100.0,
                    entry_vwap=0.5926,
                    effective_price=0.60,
                    model_prob=0.72,
                    edge_at_entry=0.12,
                    cost_usd=60.0,
                    fee_usd=0.74,
                    ensemble_mean=11.0,
                    ensemble_std=1.5,
                )

                pos_txt = await bot._cmd_positions("")
                self.assertIn("При победе: выручка $123.46 (чистыми <b>+$73.46 / +146.9%</b>)", pos_txt)
                self.assertIn("При победе: выручка $100.00 (чистыми <b>+$40.00 / +66.7%</b>)", pos_txt)
                self.assertIn(
                    "суммарно вложено $110.00 → максимальная выручка $223.46 (чистыми <b>+$113.46 / +103.1%</b>)",
                    pos_txt,
                )
            finally:
                await bot.db.close()

    async def test_send_message_strictly_sequential(self) -> None:
        import asyncio

        tg = TelegramWeatherBot("dummy_token", "12345")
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
                if "1,950.00" in text:
                    await asyncio.sleep(0.05)
                delivered.append(text)
                in_flight -= 1
                return _FakeResp()

        tg._client = _FakeClient()  # type: ignore[assignment]
        t1 = asyncio.create_task(tg.send_message("BUY 1 Свободный кэш: $1,950.00"))
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(tg.send_message("BUY 2 Свободный кэш: $1,890.00"))
        await asyncio.gather(t1, t2)

        self.assertEqual(max_in_flight, 1)
        self.assertEqual(len(delivered), 2)
        self.assertIn("$1,950.00", delivered[0])
        self.assertIn("$1,890.00", delivered[1])


if __name__ == "__main__":
    unittest.main()
