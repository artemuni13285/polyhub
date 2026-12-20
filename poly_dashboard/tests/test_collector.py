from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

# Import hub_collector from poly_dashboard/collector
COLLECTOR_DIR = Path(__file__).resolve().parent.parent / "collector"
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

import hub_collector  # noqa: E402


def _create_poly_copy_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY,
            initial_balance_usd REAL NOT NULL DEFAULT 2000.0,
            cash_usd REAL NOT NULL,
            peak_equity_usd REAL NOT NULL,
            daily_start_equity_usd REAL NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            pause_reason TEXT,
            updated_at TEXT NOT NULL,
            daily_reset_date TEXT
        );
        CREATE TABLE tracked_wallets (
            address TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1,
            last_processed_ts INTEGER NOT NULL DEFAULT 0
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
            closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            action TEXT NOT NULL,
            source_wallet TEXT,
            tx_hash TEXT UNIQUE,
            market_question TEXT,
            token_id TEXT,
            outcome TEXT,
            wallet_price REAL,
            sim_price REAL,
            slippage_pct REAL,
            size_usd REAL,
            shares REAL,
            fee_usd REAL,
            pnl_usd REAL,
            note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_copy', 2000.0, 1880.0, 2100.0, 2000.0, 1, NULL, '2026-12-12T03:00:00Z', '2026-12-12');
        INSERT INTO tracked_wallets VALUES ('0x054964a95e2cb3fc2105a62a1edf3da44979c052', 'COMEONDUDE', 1, 1797057238);
        INSERT INTO tracked_wallets VALUES ('0xe2b1fc269d0c2e27da11fadd1d9596fe28227d2a', 'New.Jeans', 1, 1797057238);
        INSERT INTO positions (bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at)
        VALUES ('poly_copy', '0xcond1', 'Spurs vs. Celtics', 'tok_copy_1', 'Celtics', 263.3333, 0.45, 120.0, '0x054964a95e2cb3fc2105a62a1edf3da44979c052', 'OPEN', '2026-12-11T22:26:51Z');
        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_copy', '2026-12-11T22:26:51Z', 'BUY', '0x054964a95e2cb3fc2105a62a1edf3da44979c052', '0xtx1', 'Spurs vs. Celtics', 'tok_copy_1', 'Celtics', 0.45, 0.45, 0.0, 120.0, 263.3333, 1.5, 0.0, 'levels=1');
        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_copy', '2026-12-12T01:00:00Z', 'SKIP_SLIPPAGE', '0xe2b1fc269d0c2e27da11fadd1d9596fe28227d2a', '0xtx2', 'Lakers vs. Heat', 'tok_copy_2', 'Heat', 0.50, 0.56, 12.0, 0.0, 0.0, 0.0, 0.0, 'slippage > 4%');
        """
    )
    conn.commit()
    conn.close()


def _create_poly_weather_db(path: Path, bias_path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bot_meta (bot_id TEXT NOT NULL, meta_key TEXT NOT NULL, meta_value TEXT NOT NULL, PRIMARY KEY (bot_id, meta_key));
        CREATE TABLE bots_state (bot_id TEXT PRIMARY KEY, initial_balance_usd REAL NOT NULL, cash_usd REAL NOT NULL, peak_equity_usd REAL NOT NULL, daily_start_equity_usd REAL NOT NULL, is_active INTEGER NOT NULL DEFAULT 1, pause_reason TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, event_slug TEXT NOT NULL, condition_id TEXT NOT NULL, city TEXT NOT NULL, station_icao TEXT NOT NULL, target_date TEXT NOT NULL, horizon_days INTEGER NOT NULL, bucket_label TEXT NOT NULL, side TEXT NOT NULL, token_id TEXT NOT NULL, shares REAL NOT NULL, entry_vwap REAL NOT NULL, effective_price REAL NOT NULL, model_prob REAL NOT NULL, edge_at_entry REAL NOT NULL, cost_usd REAL NOT NULL, status TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT);
        CREATE TABLE trades_log (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, timestamp TEXT NOT NULL, action TEXT NOT NULL, city TEXT NOT NULL, target_date TEXT NOT NULL, horizon_days INTEGER NOT NULL, bucket_label TEXT NOT NULL, side TEXT NOT NULL, token_id TEXT NOT NULL, model_prob REAL, market_vwap REAL, net_edge REAL, ensemble_mean REAL, ensemble_std REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT);

        INSERT INTO bot_meta VALUES ('poly_weather', 'last_scan_at', '2026-12-12T07:04:24+00:00');
        INSERT INTO bots_state VALUES ('poly_weather', 2000.0, 1940.0, 2000.0, 2000.0, 1, NULL, '2026-12-12T07:04:24+00:00');
        INSERT INTO positions (bot_id, event_slug, condition_id, city, station_icao, target_date, horizon_days, bucket_label, side, token_id, shares, entry_vwap, effective_price, model_prob, edge_at_entry, cost_usd, status, opened_at)
        VALUES ('poly_weather', 'taipei-dec12', '0xcw1', 'Taipei', 'RCSS', '2026-12-12', 0, '24°C', 'NO', 'tok_w_1', 100.0, 0.59, 0.60, 0.78, 0.18, 60.0, 'OPEN', '2026-12-11T18:34:14+00:00');
        INSERT INTO trades_log (bot_id, timestamp, action, city, target_date, horizon_days, bucket_label, side, token_id, model_prob, market_vwap, net_edge, ensemble_mean, ensemble_std, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_weather', '2026-12-11T18:34:14+00:00', 'BUY', 'Taipei', '2026-12-12', 0, '24°C', 'NO', 'tok_w_1', 0.78, 0.59, 0.18, 22.1, 0.9, 60.0, 100.0, 0.75, NULL, 'filled');
        INSERT INTO trades_log (bot_id, timestamp, action, city, target_date, horizon_days, bucket_label, side, token_id, model_prob, market_vwap, net_edge, ensemble_mean, ensemble_std, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_weather', '2026-12-12T07:04:24+00:00', 'SKIP_SPREAD', 'Denver', '2026-12-12', 1, '34-35°F', 'NO', 'tok_w_2', 0.69, 0.47, 0.21, 35.0, 1.2, 0.0, 0.0, 0.0, NULL, 'wide spread');
        """
    )
    conn.commit()
    conn.close()

    bias_path.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-11T17:33:33+00:00",
                "lookback_days": 21,
                "calibrated_count": 2,
                "total_count": 2,
                "stations": {
                    "RCSS": {
                        "icao": "RCSS",
                        "city": "Taipei",
                        "unit": "C",
                        "bias": -0.25,
                        "rmse": 0.65,
                        "raw_rmse": 0.85,
                        "samples": 21,
                        "calibrated": True,
                        "source": "iem+openmeteo_hist",
                    },
                    "KDEN": {
                        "icao": "KDEN",
                        "city": "Denver",
                        "unit": "F",
                        "bias": 0.81,
                        "rmse": 1.4,
                        "raw_rmse": 1.9,
                        "samples": 21,
                        "calibrated": True,
                        "source": "iem+openmeteo_hist",
                    },
                },
            }
        ),
        encoding="utf-8",
    )


def _create_poly_news_db(path: Path, feeds_path: Path, cfg_path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bot_meta (bot_id TEXT NOT NULL, meta_key TEXT NOT NULL, meta_value TEXT NOT NULL, PRIMARY KEY (bot_id, meta_key));
        CREATE TABLE bots_state (bot_id TEXT PRIMARY KEY, initial_balance_usd REAL NOT NULL, cash_usd REAL NOT NULL, peak_equity_usd REAL NOT NULL, daily_start_equity_usd REAL NOT NULL, daily_realized_pnl_usd REAL NOT NULL DEFAULT 0.0, llm_calls_today INTEGER NOT NULL DEFAULT 0, llm_tokens_in_today INTEGER NOT NULL DEFAULT 0, llm_tokens_out_today INTEGER NOT NULL DEFAULT 0, llm_cost_today_usd REAL NOT NULL DEFAULT 0.0, articles_scanned_today INTEGER NOT NULL DEFAULT 0, day_key TEXT NOT NULL DEFAULT '', is_active INTEGER NOT NULL DEFAULT 1, pause_reason TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE market_cooldowns (bot_id TEXT NOT NULL, condition_id TEXT NOT NULL, last_checked_at TEXT NOT NULL, PRIMARY KEY (bot_id, condition_id));
        CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, condition_id TEXT NOT NULL, event_slug TEXT NOT NULL, question TEXT NOT NULL, side TEXT NOT NULL, token_id TEXT NOT NULL, event_type TEXT NOT NULL, news_title TEXT NOT NULL, news_url TEXT NOT NULL, news_source TEXT NOT NULL, adjusted_prob REAL NOT NULL, entry_vwap REAL NOT NULL, effective_price REAL NOT NULL, edge_at_entry REAL NOT NULL, shares REAL NOT NULL, cost_usd REAL NOT NULL, fee_usd REAL NOT NULL DEFAULT 0.0, status TEXT NOT NULL, exit_price REAL, pnl_usd REAL, opened_at TEXT NOT NULL, closed_at TEXT);
        CREATE TABLE seen_articles (article_hash TEXT PRIMARY KEY, title_hash TEXT NOT NULL, url TEXT NOT NULL, guid TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL, published_at TEXT, seen_at TEXT NOT NULL);
        CREATE TABLE signals_log (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, timestamp TEXT NOT NULL, action TEXT NOT NULL, condition_id TEXT NOT NULL, question TEXT NOT NULL, side TEXT, event_type TEXT, news_source TEXT, news_title TEXT, news_url TEXT, stage1_prob REAL, stage1_confidence REAL, adjusted_prob REAL, market_vwap REAL, effective_price REAL, net_edge REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, summary_ru TEXT, rule_check TEXT, skeptic_note_ru TEXT, risk_flags_json TEXT, grounding_urls_json TEXT, model_name TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, est_cost_usd REAL DEFAULT 0.0, latency_ms INTEGER DEFAULT 0, note TEXT);

        INSERT INTO bots_state VALUES ('poly_news', 2000.0, 2000.0, 2000.0, 2000.0, 0.0, 12, 14500, 2100, 0.042, 85, '2026-12-12', 1, NULL, '2026-12-12T06:50:00+00:00');
        INSERT INTO seen_articles VALUES ('h1', 't1', 'https://example.com/1', 'g1', 'CNBC Top News', 'Sample news', '2026-12-12T06:00:00Z', '2026-12-12T06:05:00Z');
        INSERT INTO signals_log (bot_id, timestamp, action, condition_id, question, side, event_type, news_source, news_title, news_url, stage1_prob, stage1_confidence, adjusted_prob, market_vwap, net_edge, summary_ru, skeptic_note_ru, risk_flags_json, grounding_urls_json, model_name, tokens_in, tokens_out, est_cost_usd, latency_ms, note)
        VALUES ('poly_news', '2026-12-12T06:40:00+00:00', 'SKIP_SKEPTIC', '0xcn1', 'GPT Astra released?', 'YES', 'CONFIRMED_RESOLUTION', 'CNBC Top News', 'Rumor about GPT Astra', 'https://example.com/1', 0.95, 0.9, 0.15, 0.72, NULL, 'Слух о релизе.', 'Официального подтверждения нет.', '["NO_OFFICIAL_CONFIRMATION"]', '["https://openai.com/news"]', 'gemini-3-flash-preview', 2000, 400, 0.0355, 2900, 'skeptic_rejected');
        """
    )
    conn.commit()
    conn.close()

    feeds_path.write_text(
        json.dumps([{"id": "cnbc_top", "name": "CNBC Top News", "category": "finance", "tier": 2, "enabled": True, "url": "https://cnbc.com/rss"}]),
        encoding="utf-8",
    )
    cfg_path.write_text(
        json.dumps({"vertex": {"max_llm_calls_per_day": 200, "stage1_model": "gemini-3-flash-preview"}}),
        encoding="utf-8",
    )


def test_collect_snapshot_and_win_potential(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_bots.db"
    weather_db = tmp_path / "sim_weather.db"
    bias_json = tmp_path / "station_bias.json"
    news_db = tmp_path / "sim_news.db"
    feeds_json = tmp_path / "feeds.json"
    news_cfg = tmp_path / "news_config.json"

    _create_poly_copy_db(copy_db)
    _create_poly_weather_db(weather_db, bias_json)
    _create_poly_news_db(news_db, feeds_json, news_cfg)

    bots_cfg = [
        {"id": "poly_copy", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy"},
        {"id": "poly_weather", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "extra_files": {"station_bias_path": str(bias_json)}},
        {"id": "poly_news", "name": "Снайпер новостей", "module_type": "poly_news", "accent_color": "#a855f7", "db_path": str(news_db), "container_name": "sim_poly_news", "extra_files": {"feeds_path": str(feeds_json), "config_path": str(news_cfg)}},
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True)
    assert snap["errors"] == []
    assert snap["summary"]["initial_balance_usd"] == 6000.0
    assert snap["summary"]["realized_equity_usd"] == 6000.0
    assert snap["summary"]["cash_usd"] == 5820.0
    assert snap["summary"]["open_cost_usd"] == 180.0
    assert snap["summary"]["open_positions_count"] == 2
    assert snap["summary"]["win_potential"]["payout_usd"] == pytest.approx(363.33, abs=0.02)
    assert snap["summary"]["win_potential"]["net_profit_usd"] == pytest.approx(183.33, abs=0.02)

    bots_by_id = {b["id"]: b for b in snap["bots"]}
    # Copy wallets
    assert len(bots_by_id["poly_copy"]["details"]["wallets"]) == 2
    # Weather bias stations + skip summary
    assert bots_by_id["poly_weather"]["details"]["station_bias"]["calibrated_count"] == 2
    assert bots_by_id["poly_weather"]["details"]["skip_summary"][0]["action"] == "SKIP_SPREAD"
    # News vertex AI & parsed grounding/risk flags
    news_details = bots_by_id["poly_news"]["details"]
    assert news_details["vertex_ai"]["today"]["calls"] == 12
    assert news_details["signals_log"][0]["risk_flags"] == ["NO_OFFICIAL_CONFIRMATION"]
    assert news_details["signals_log"][0]["grounding_urls"] == ["https://openai.com/news"]
    assert news_details["rss_feeds"][0]["articles_count"] == 1


def test_pause_and_resume_toggle(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_bots.db"
    _create_poly_copy_db(copy_db)
    bots_cfg = [{"id": "poly_copy", "name": "Копитрейдер", "module_type": "poly_copy", "db_path": str(copy_db)}]

    res_pause = hub_collector.execute_bot_toggle(bots_cfg, "poly_copy", "pause")
    assert res_pause["ok"] is True
    assert res_pause["is_active"] is False
    assert res_pause["pause_reason"] == "manual_dashboard"

    res_resume = hub_collector.execute_bot_toggle(bots_cfg, "poly_copy", "resume")
    assert res_resume["ok"] is True
    assert res_resume["is_active"] is True
    assert res_resume["pause_reason"] is None

    with pytest.raises(ValueError):
        hub_collector.execute_bot_toggle(bots_cfg, "unknown_bot", "pause")

    # P1-8 regression: rowcount == 0 on missing bot_id MUST fail and NOT update other rows!
    conn = sqlite3.connect(copy_db)
    conn.execute("UPDATE bots_state SET is_active = 0, pause_reason = 'kill_switch' WHERE bot_id = 'poly_copy'")
    conn.commit()
    conn.close()
    wrong_id_cfg = [{"id": "live_poly_copy", "name": "Mismatch", "module_type": "poly_copy", "db_path": str(copy_db)}]
    with pytest.raises(LookupError, match="bot_state_not_found:live_poly_copy"):
        hub_collector.execute_bot_toggle(wrong_id_cfg, "live_poly_copy", "resume")
    conn = sqlite3.connect(copy_db)
    row = conn.execute("SELECT is_active, pause_reason FROM bots_state WHERE bot_id = 'poly_copy'").fetchone()
    conn.close()
    assert row == (0, "kill_switch")


def test_weather_settlement_timezones_tomsk_and_phases() -> None:
    # Fixed reference: 2026-12-12 08:40:00 UTC = 2026-12-12 15:40:00 Asia/Tomsk (UTC+7)
    now_utc = datetime(2026, 12, 12, 8, 40, 0, tzinfo=timezone.utc)

    # 1. San Francisco (America/Los_Angeles, UTC-8) for Dec 11 -> already ended at 07:59:59Z (14:59:59 Tomsk)
    sf_dec11 = hub_collector.calc_weather_settlement("2026-12-11", "America/Los_Angeles", now_utc=now_utc)
    assert sf_dec11["phase"] == "awaiting_oracle"
    assert sf_dec11["market_end_utc"] == "2026-12-12T07:59:59Z"
    assert sf_dec11["resolve_start_utc"] == "2026-12-12T09:59:59Z"
    assert sf_dec11["resolve_end_utc"] == "2026-12-12T12:59:59Z"
    assert sf_dec11["market_end_tomsk"] == "2026-12-12T14:59:59+07:00"
    assert sf_dec11["resolve_start_tomsk"] == "2026-12-12T16:59:59+07:00"
    assert sf_dec11["resolve_end_tomsk"] == "2026-12-12T19:59:59+07:00"
    assert sf_dec11["local_timezone"] == "America/Los_Angeles"
    assert sf_dec11["is_within_24h"] is True

    # 2. Chicago (America/Chicago, UTC-6) for Dec 12 -> ends 2026-12-13T05:59:59Z (12:59:59 Tomsk)
    chi_dec12 = hub_collector.calc_weather_settlement("2026-12-12", "America/Chicago", now_utc=now_utc)
    assert chi_dec12["phase"] == "in_progress"
    assert chi_dec12["market_end_utc"] == "2026-12-13T05:59:59Z"
    assert chi_dec12["market_end_tomsk"] == "2026-12-13T12:59:59+07:00"
    assert chi_dec12["resolve_start_tomsk"] == "2026-12-13T14:59:59+07:00"
    assert chi_dec12["resolve_end_tomsk"] == "2026-12-13T17:59:59+07:00"
    assert chi_dec12["is_within_24h"] is True

    # 3. Seoul & Busan (Asia/Seoul, UTC+9) for Dec 12 -> ends 2026-12-12T14:59:59Z (21:59:59 Tomsk)
    seoul_dec12 = hub_collector.calc_weather_settlement("2026-12-12", "Asia/Seoul", now_utc=now_utc)
    assert seoul_dec12["phase"] == "in_progress"
    assert seoul_dec12["market_end_utc"] == "2026-12-12T14:59:59Z"
    assert seoul_dec12["market_end_tomsk"] == "2026-12-12T21:59:59+07:00"
    assert seoul_dec12["resolve_start_tomsk"] == "2026-12-12T23:59:59+07:00"
    assert seoul_dec12["resolve_end_tomsk"] == "2026-12-13T02:59:59+07:00"

    # 4. London (Europe/London, UTC+0) for Dec 12 -> ends 2026-12-12T23:59:59Z (2026-12-13 06:59:59 Tomsk)
    lon_dec12 = hub_collector.calc_weather_settlement("2026-12-12", "Europe/London", now_utc=now_utc)
    assert lon_dec12["phase"] == "in_progress"
    assert lon_dec12["market_end_utc"] == "2026-12-12T23:59:59Z"
    assert lon_dec12["market_end_tomsk"] == "2026-12-13T06:59:59+07:00"
    assert lon_dec12["resolve_start_tomsk"] == "2026-12-13T08:59:59+07:00"
    assert lon_dec12["resolve_end_tomsk"] == "2026-12-13T11:59:59+07:00"

    # 5. Unknown when timezone is missing
    unk = hub_collector.calc_weather_settlement("2026-12-12", None, now_utc=now_utc)
    assert unk["phase"] == "unknown"


def test_outcome_hint_classification() -> None:
    win_pot = hub_collector.calc_win_potential(shares=187.65, cost_usd=53.20)
    # mid >= 0.85 -> likely_win
    w = hub_collector.calc_outcome_hint(0.92, "clob_mid", 53.20, win_pot, 119.44, 172.64)
    assert w["outcome_hint"] == "likely_win"
    assert w["expected_pnl_usd"] == pytest.approx(134.45, abs=0.01)
    assert w["expected_payout_usd"] == pytest.approx(187.65, abs=0.01)

    # mid <= 0.15 -> likely_loss
    l = hub_collector.calc_outcome_hint(0.11, "clob_mid", 55.46, win_pot, -45.0, 10.46)
    assert l["outcome_hint"] == "likely_loss"
    assert l["expected_pnl_usd"] == pytest.approx(-55.46, abs=0.01)
    assert l["expected_payout_usd"] == 0.0

    # 0.15 < mid < 0.85 -> in_play
    m = hub_collector.calc_outcome_hint(0.55, "clob_mid", 60.0, win_pot, -6.41, 53.59)
    assert m["outcome_hint"] == "in_play"
    assert m["expected_pnl_usd"] == pytest.approx(-6.41, abs=0.01)

    # Unavailable mid (entry_fallback) must always stay in_play even if entry price >= 0.85
    fb = hub_collector.calc_outcome_hint(None, "entry_fallback", 60.0, win_pot, 0.0, 60.0)
    assert fb["outcome_hint"] == "in_play"


def test_weather_snapshot_loads_stations_json_for_settlement(tmp_path: Path) -> None:
    weather_db = tmp_path / "sim_weather.db"
    bias_json = tmp_path / "station_bias.json"
    stations_json = tmp_path / "stations.json"
    _create_poly_weather_db(weather_db, bias_json)
    stations_json.write_text(
        json.dumps(
            {
                "stations": [
                    {"city": "Taipei", "icao": "RCSS", "timezone": "Asia/Taipei"},
                    {"city": "Busan", "icao": "RKPK", "timezone": "Asia/Seoul"},
                ]
            }
        ),
        encoding="utf-8",
    )
    now_utc = datetime(2026, 12, 12, 8, 40, 0, tzinfo=timezone.utc)
    bots_cfg = [
        {
            "id": "poly_weather",
            "name": "Погода v2",
            "module_type": "poly_weather",
            "accent_color": "#10b981",
            "db_path": str(weather_db),
            "container_name": "sim_poly_weather",
            "extra_files": {
                "station_bias_path": str(bias_json),
                "stations_path": str(stations_json),
            },
        }
    ]
    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True, now_utc=now_utc)
    pos = snap["open_positions"][0]
    assert pos["settlement"]["phase"] == "in_progress"
    assert pos["settlement"]["local_timezone"] == "Asia/Taipei"
    assert pos["settlement"]["market_end_tomsk"] == "2026-12-12T22:59:59+07:00"
    assert pos["outcome_hint"] == "in_play"
    assert snap["bots"][0]["next_settlement"]["label"] == "Taipei"


def _create_poly_crypto_db(path: Path, cfg_path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY,
            initial_balance_usd REAL,
            cash_usd REAL,
            peak_equity_usd REAL,
            daily_start_equity_usd REAL,
            is_active INTEGER,
            pause_reason TEXT,
            updated_at TEXT
        );
        CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT, PRIMARY KEY (bot_id, meta_key));
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT, event_slug TEXT, condition_id TEXT, question TEXT,
            asset TEXT, market_type TEXT, strike_low REAL, strike_high REAL, strike_label TEXT,
            end_date TEXT, spot_at_entry REAL, forward_at_entry REAL, iv_at_entry REAL,
            side TEXT, token_id TEXT, shares REAL, entry_vwap REAL, effective_price REAL,
            model_prob REAL, edge_at_entry REAL, cost_usd REAL, fee_usd REAL,
            exit_price REAL, payout_usd REAL, pnl_usd REAL, status TEXT, opened_at TEXT, closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT, timestamp TEXT, action TEXT, condition_id TEXT, question TEXT,
            asset TEXT, market_type TEXT, strike_label TEXT, end_date TEXT, side TEXT, token_id TEXT,
            spot_price REAL, iv_used REAL, model_prob REAL, market_vwap REAL, net_edge REAL,
            size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_crypto', 2000.0, 1955.0, 2000.0, 2000.0, 1, NULL, '2026-12-13T10:30:00Z');
        INSERT INTO bot_meta VALUES ('poly_crypto', 'accounting_ok', '1');
        INSERT INTO bot_meta VALUES ('poly_crypto', 'last_scan_at', '2026-12-13T10:30:00Z');
        INSERT INTO bot_meta VALUES ('poly_crypto', 'last_scan_summary_json', '{"assets":{"BTC":{"deribit_spot":48200.0,"binance_spot":48210.0,"divergence_pct":0.02,"atm_iv_7d":0.64,"options_count":1030,"feed_ok":true},"ETH":{"deribit_spot":1500.0,"atm_iv_7d":0.68,"options_count":756,"feed_ok":true},"SOL":{"deribit_spot":58.0,"atm_iv_7d":0.79,"options_count":556,"feed_ok":true}}}');
        INSERT INTO positions (bot_id, event_slug, condition_id, question, asset, market_type, strike_low, strike_high, strike_label, end_date, spot_at_entry, forward_at_entry, iv_at_entry, side, token_id, shares, entry_vwap, effective_price, model_prob, edge_at_entry, cost_usd, fee_usd, status, opened_at)
        VALUES ('poly_crypto', 'btc-dec18', '0xcrypto1', 'Will BTC be above $50,000 on Dec 18?', 'BTC', 'EXPIRY_ABOVE', 50000.0, NULL, '> $50,000', '2026-12-18T17:00:00Z', 47900.0, 47950.0, 0.64, 'YES', 'tok_c_1', 90.0, 0.4938, 0.50, 0.59, 0.09, 45.0, 0.56, 'OPEN', '2026-12-13T10:25:00Z');
        INSERT INTO trades_log (bot_id, timestamp, action, condition_id, question, asset, market_type, strike_label, end_date, side, token_id, spot_price, iv_used, model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_crypto', '2026-12-13T10:25:00Z', 'BUY', '0xcrypto1', 'Will BTC be above $50,000 on Dec 18?', 'BTC', 'EXPIRY_ABOVE', '> $50,000', '2026-12-18T17:00:00Z', 'YES', 'tok_c_1', 47900.0, 0.64, 0.59, 0.4938, 0.09, 45.0, 90.0, 0.56, NULL, 'spot=47900;iv=64.0%');
        INSERT INTO trades_log (bot_id, timestamp, action, condition_id, question, asset, market_type, strike_label, end_date, side, token_id, spot_price, iv_used, model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_crypto', '2026-12-13T10:26:00Z', 'SKIP_ASSET_CAP', '0xcrypto2', 'Will SOL reach $65?', 'SOL', 'ONE_TOUCH_UP', '↑ $65', '2026-12-18T17:00:00Z', 'YES', 'tok_c_2', 58.0, 0.79, 0.35, 0.25, 0.09, 0.0, 0.0, 0.0, NULL, 'SOL_exposure=$200/$200');
        """
    )
    conn.commit()
    conn.close()
    cfg_path.write_text(
        json.dumps({"max_exposure_per_asset_usd": {"BTC": 320.0, "ETH": 320.0, "SOL": 200.0}}),
        encoding="utf-8",
    )


def test_collect_poly_crypto_and_archive_poly_news(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_bots.db"
    weather_db = tmp_path / "sim_weather.db"
    crypto_db = tmp_path / "sim_crypto.db"
    news_db = tmp_path / "sim_news.db"
    bias_json = tmp_path / "station_bias.json"
    crypto_cfg = tmp_path / "crypto_config.json"
    feeds_json = tmp_path / "feeds.json"
    news_cfg = tmp_path / "news_config.json"

    _create_poly_copy_db(copy_db)
    _create_poly_weather_db(weather_db, bias_json)
    _create_poly_crypto_db(crypto_db, crypto_cfg)
    _create_poly_news_db(news_db, feeds_json, news_cfg)

    bots_cfg = [
        {"id": "poly_copy", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy"},
        {"id": "poly_weather", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "extra_files": {"station_bias_path": str(bias_json)}},
        {"id": "poly_crypto", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "extra_files": {"config_path": str(crypto_cfg)}},
        {"id": "poly_news", "name": "Снайпер новостей", "module_type": "poly_news", "accent_color": "#a855f7", "db_path": str(news_db), "container_name": "sim_poly_news", "archived": True, "extra_files": {"feeds_path": str(feeds_json), "config_path": str(news_cfg)}},
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True)
    # Exactly 3 active bots, pure $6,000 paper deposit, poly_news hidden in archived_bots
    assert snap["summary"]["total_bots"] == 3
    assert snap["summary"]["initial_balance_usd"] == 6000.0
    assert [b["id"] for b in snap["bots"]] == ["poly_copy", "poly_weather", "poly_crypto"]
    assert [b["id"] for b in snap["archived_bots"]] == ["poly_news"]
    assert snap["archived_bots"][0]["archived"] is True
    assert all(e["bot_id"] != "poly_news" for e in snap["events"])
    assert all(p["bot_id"] != "poly_news" for p in snap["open_positions"])

    crypto_bot = next(b for b in snap["bots"] if b["id"] == "poly_crypto")
    assert crypto_bot["details"]["accounting_ok"] is True
    assert crypto_bot["open_positions"][0]["asset"] == "BTC"
    assert crypto_bot["open_positions"][0]["current_spot"] == 48200.0
    assert crypto_bot["open_positions"][0]["iv_at_entry"] == 0.64
    btc_exp = next(x for x in crypto_bot["details"]["asset_exposure"] if x["asset"] == "BTC")
    assert btc_exp["cost_usd"] == 45.0
    assert btc_exp["cap_usd"] == 320.0
    assert crypto_bot["details"]["skip_summary"][0]["action"] == "SKIP_ASSET_CAP"


def test_closed_positions_survive_500_skips_and_zero_cost_sell(tmp_path: Path) -> None:
    """500 SKIP_WHALE_CAP rows after RESOLVE and SELL with positions.cost_usd=0 must NOT break payouts, PnL, or cost."""
    db_path = tmp_path / "sim_copy_skips.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY,
            initial_balance_usd REAL NOT NULL DEFAULT 2000.0,
            cash_usd REAL NOT NULL,
            peak_equity_usd REAL NOT NULL,
            daily_start_equity_usd REAL NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            pause_reason TEXT,
            updated_at TEXT NOT NULL,
            daily_reset_date TEXT
        );
        CREATE TABLE tracked_wallets (
            address TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1,
            last_processed_ts INTEGER NOT NULL DEFAULT 0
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
            closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            action TEXT NOT NULL,
            source_wallet TEXT,
            tx_hash TEXT UNIQUE,
            market_question TEXT,
            token_id TEXT,
            outcome TEXT,
            wallet_price REAL,
            sim_price REAL,
            slippage_pct REAL,
            size_usd REAL,
            shares REAL,
            fee_usd REAL,
            pnl_usd REAL,
            note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_copy', 2000.0, 2157.95, 2200.0, 2000.0, 1, NULL, '2026-12-13T12:00:00Z', '2026-12-13');
        INSERT INTO tracked_wallets VALUES ('0xwhale1', 'COMEONDUDE', 1, 1797057238);

        -- 1. Resolved WIN position (cost_usd = 120.0, payout = 263.3333, pnl = +143.3333)
        INSERT INTO positions (id, bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at, closed_at)
        VALUES (1, 'poly_copy', '0xc1', 'Spurs vs. Celtics', 'tok_celtics', 'Celtics', 263.3333, 0.45, 120.0, '0xwhale1', 'CLOSED', '2026-12-11T22:26:51Z', '2026-12-13T04:57:43Z');

        -- 2. First SELL on tok_g2 with positions.cost_usd = 0.0 (sold_profit +32.3832)
        INSERT INTO positions (id, bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at, closed_at)
        VALUES (8, 'poly_copy', '0xc_g2', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.0, 0.42, 0.0, '0xwhale1', 'CLOSED', '2026-12-13T07:37:54Z', '2026-12-13T08:28:56Z');

        -- 3. Second SELL on the SAME tok_g2 with positions.cost_usd = 0.0 & 2 partial+final SELL rows (sold_loss -17.7661)
        INSERT INTO positions (id, bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at, closed_at)
        VALUES (9, 'poly_copy', '0xc_g2', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.0, 0.56, 0.0, '0xwhale1', 'CLOSED', '2026-12-13T08:42:45Z', '2026-12-13T09:07:58Z');

        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note) VALUES
        ('poly_copy', '2026-12-11T22:26:51Z', 'BUY', '0xwhale1', 'tx_b1', 'Spurs vs. Celtics', 'tok_celtics', 'Celtics', 0.45, 0.45, 0.0, 60.0, 131.6666, 0.75, 0.0, 'buy1'),
        ('poly_copy', '2026-12-11T22:27:00Z', 'BUY', '0xwhale1', 'tx_b2', 'Spurs vs. Celtics', 'tok_celtics', 'Celtics', 0.45, 0.45, 0.0, 60.0, 131.6667, 0.75, 0.0, 'buy2'),
        ('poly_copy', '2026-12-13T04:57:43Z', 'RESOLVE', '0xwhale1', 'tx_r1', 'Spurs vs. Celtics', 'tok_celtics', 'Celtics', 1.0, 1.0, 0.0, 263.3333, 263.3333, 0.0, 143.3333, 'WIN'),
        ('poly_copy', '2026-12-13T07:37:54Z', 'BUY', '0xwhale1', 'tx_b8', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.42, 0.42, 0.0, 60.0, 140.0, 0.75, 0.0, 'buy8'),
        ('poly_copy', '2026-12-13T08:28:56Z', 'SELL', '0xwhale1', 'tx_s8', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.66, 0.66, 0.0, 93.5526, 140.0, 1.1694, 32.3832, 'sell8'),
        ('poly_copy', '2026-12-13T08:42:45Z', 'BUY', '0xwhale1', 'tx_b9', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.56, 0.56, 0.0, 60.0, 105.0, 0.75, 0.0, 'buy9'),
        ('poly_copy', '2026-12-13T09:06:34Z', 'SELL', '0xwhale1', 'tx_s9a', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.44, 0.44, 0.0, 2.3366, 5.25, 0.0292, -0.6926, 'partial'),
        ('poly_copy', '2026-12-13T09:07:58Z', 'SELL', '0xwhale1', 'tx_s9b', 'G2 vs THE ONE (BO3)', 'tok_g2', 'G2', 0.40, 0.40, 0.0, 40.4319, 99.75, 0.5054, -17.0735, 'final');
        """
    )
    # Flood trades_log with 500 newer SKIP_WHALE_CAP rows AFTER all RESOLVE/SELL events
    skip_rows = [
        (
            "poly_copy",
            f"2026-12-13T10:{i // 60:02d}:{i % 60:02d}Z",
            "SKIP_WHALE_CAP",
            "0xwhale1",
            f"tx_skip_{i}",
            "Spam Market",
            f"tok_skip_{i}",
            "Yes",
            0.5,
            0.5,
            0.0,
            60.0,
            0.0,
            0.0,
            0.0,
            "cap_reached",
        )
        for i in range(500)
    ]
    conn.executemany(
        """
        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        skip_rows,
    )
    conn.commit()
    conn.close()

    bots_cfg = [
        {"id": "poly_copy", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(db_path), "container_name": "sim_poly_copy"},
    ]
    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True)
    bot = snap["bots"][0]
    closed_by_id = {p["id"]: p for p in bot["closed_positions"]}

    # 1. Resolved WIN preserved despite 500 newer SKIP_WHALE_CAP rows
    p1 = closed_by_id[1]
    assert p1["entry_cost_usd"] == 120.0
    assert p1["cost_usd"] == 120.0
    assert p1["payout_usd"] == pytest.approx(263.33, abs=0.01)
    assert p1["realized_pnl_usd"] == pytest.approx(143.33, abs=0.01)
    assert p1["close_status"] == "win"

    # 2. First SELL on tok_g2: cost recovered to $60, net payout = 93.5526 - 1.1694 = $92.38, sold_profit
    p8 = closed_by_id[8]
    assert p8["entry_cost_usd"] == 60.0
    assert p8["cost_usd"] == 60.0
    assert p8["payout_usd"] == pytest.approx(92.38, abs=0.01)
    assert p8["realized_pnl_usd"] == pytest.approx(32.38, abs=0.01)
    assert p8["close_status"] == "sold_profit"

    # 3. Second SELL on SAME tok_g2: cost recovered to $60, aggregated partial+final sells = $42.23, pnl = -$17.77, sold_loss
    p9 = closed_by_id[9]
    assert p9["entry_cost_usd"] == 60.0
    assert p9["cost_usd"] == 60.0
    assert p9["payout_usd"] == pytest.approx(42.23, abs=0.01)
    assert p9["realized_pnl_usd"] == pytest.approx(-17.77, abs=0.01)
    assert p9["close_status"] == "sold_loss"

    # 4. Executed trades_log rows (BUY/SELL/RESOLVE) are NEVER evicted by 500 SKIP_* rows
    actions_in_log = {row["action"] for row in bot["details"]["trades_log"]}
    assert {"BUY", "SELL", "RESOLVE", "SKIP_WHALE_CAP"}.issubset(actions_in_log)
    assert bot["details"]["total_skips"] == 500
    assert bot["details"]["skip_summary"][0]["action"] == "SKIP_WHALE_CAP"


def test_collect_poly_sport_four_active_bots_8000_deposit(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_bots.db"
    weather_db = tmp_path / "sim_weather.db"
    crypto_db = tmp_path / "sim_crypto.db"
    sport_db = tmp_path / "sim_sport.db"
    news_db = tmp_path / "sim_news.db"
    bias_json = tmp_path / "station_bias.json"
    crypto_cfg = tmp_path / "crypto_config.json"
    feeds_json = tmp_path / "feeds.json"
    news_cfg = tmp_path / "news_config.json"

    _create_poly_copy_db(copy_db)
    _create_poly_weather_db(weather_db, bias_json)
    _create_poly_crypto_db(crypto_db, crypto_cfg)
    _create_poly_news_db(news_db, feeds_json, news_cfg)

    conn = sqlite3.connect(sport_db)
    conn.executescript(
        """
        CREATE TABLE bots_state (bot_id TEXT PRIMARY KEY, initial_balance_usd REAL, cash_usd REAL, peak_equity_usd REAL, daily_start_equity_usd REAL, is_active INTEGER, pause_reason TEXT, updated_at TEXT);
        CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT, PRIMARY KEY (bot_id, meta_key));
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, condition_id TEXT, event_slug TEXT, question TEXT,
            sport TEXT, league TEXT, match_title TEXT, home_team TEXT, away_team TEXT, start_time_utc TEXT,
            outcome TEXT, token_id TEXT, odds_provider TEXT, sharp_book TEXT, sharp_decimal_odds REAL,
            overround REAL, fair_prob REAL, entry_vwap REAL, effective_price REAL, edge_at_entry REAL,
            shares REAL, cost_usd REAL, fee_usd REAL, exit_price REAL, payout_usd REAL, pnl_usd REAL,
            status TEXT, opened_at TEXT, closed_at TEXT
        );
        CREATE TABLE trades_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT, action TEXT, condition_id TEXT,
            question TEXT, sport TEXT, league TEXT, match_title TEXT, start_time_utc TEXT, outcome TEXT,
            token_id TEXT, sharp_book TEXT, sharp_decimal_odds REAL, overround REAL, fair_prob REAL,
            market_vwap REAL, net_edge REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_sport', 2000.0, 1955.0, 2000.0, 2000.0, 1, NULL, '2026-12-13T11:00:00Z');
        INSERT INTO bot_meta VALUES ('poly_sport', 'accounting_ok', '1');
        INSERT INTO bot_meta VALUES ('poly_sport', 'last_scan_summary_json', '{"mode":"active","provider_used":"pinnacle_guest","provider_status":"ok","poly_matches_parsed":25,"sharp_events_count":40,"matched_events_count":12}');
        INSERT INTO positions (bot_id, condition_id, event_slug, question, sport, league, match_title, home_team, away_team, start_time_utc, outcome, token_id, odds_provider, sharp_book, sharp_decimal_odds, overround, fair_prob, entry_vwap, effective_price, edge_at_entry, shares, cost_usd, fee_usd, status, opened_at)
        VALUES ('poly_sport', '0xs1', 'nba-bos-bkn', 'Celtics vs. Nets', 'nba', 'NBA', 'Celtics vs. Nets', 'Boston Celtics', 'Brooklyn Nets', '2026-12-14T20:00:00Z', 'Celtics', 'tok_s_1', 'pinnacle_guest', 'pinnacle', 1.50, 1.024, 0.65, 0.56, 0.567, 0.083, 79.365, 45.0, 0.56, 'OPEN', '2026-12-13T10:55:00Z');
        INSERT INTO trades_log (bot_id, timestamp, action, condition_id, question, sport, league, match_title, start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround, fair_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_sport', '2026-12-13T10:55:00Z', 'BUY', '0xs1', 'Celtics vs. Nets', 'nba', 'NBA', 'Celtics vs. Nets', '2026-12-14T20:00:00Z', 'Celtics', 'tok_s_1', 'pinnacle', 1.50, 1.024, 0.65, 0.56, 0.083, 45.0, 79.365, 0.56, NULL, 'book=pinnacle');
        INSERT INTO trades_log (bot_id, timestamp, action, condition_id, question, sport, league, match_title, start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround, fair_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note)
        VALUES ('poly_sport', '2026-12-13T10:56:00Z', 'SKIP_CROSS_BOT_OPPOSITE', '0xs2', 'Lakers vs. Heat', 'nba', 'NBA', 'Lakers vs. Heat', '2026-12-14T22:00:00Z', 'Lakers', 'tok_s_2', 'pinnacle', 1.80, 1.025, 0.54, 0.45, 0.08, 0.0, 0.0, 0.0, NULL, 'cross_bot_opposite (poly_copy)');
        """
    )
    conn.commit()
    conn.close()

    bots_cfg = [
        {"id": "poly_copy", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy"},
        {"id": "poly_weather", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "extra_files": {"station_bias_path": str(bias_json)}},
        {"id": "poly_crypto", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "extra_files": {"config_path": str(crypto_cfg)}},
        {"id": "poly_sport", "name": "Спорт-Value", "module_type": "poly_sport", "accent_color": "#f59e0b", "db_path": str(sport_db), "container_name": "sim_poly_sport"},
        {"id": "poly_news", "name": "Снайпер новостей", "module_type": "poly_news", "accent_color": "#a855f7", "db_path": str(news_db), "container_name": "sim_poly_news", "archived": True, "extra_files": {"feeds_path": str(feeds_json), "config_path": str(news_cfg)}},
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True)
    assert snap["summary"]["total_bots"] == 4
    assert snap["summary"]["initial_balance_usd"] == 8000.0
    assert [b["id"] for b in snap["bots"]] == ["poly_copy", "poly_weather", "poly_crypto", "poly_sport"]
    assert [b["id"] for b in snap["archived_bots"]] == ["poly_news"]

    sp = next(b for b in snap["bots"] if b["id"] == "poly_sport")
    assert sp["details"]["accounting_ok"] is True
    assert sp["open_positions"][0]["sport"] == "nba"
    assert sp["open_positions"][0]["sharp_decimal_odds"] == 1.5
    assert sp["details"]["skip_summary"][0]["action"] == "SKIP_CROSS_BOT_OPPOSITE"


def test_hub_collector_proxy_env_loading_and_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_pw = "EXAMPLE_TEST_PASS_999"
    env_file = tmp_path / ".proxy.env"
    env_file.write_text(
        f"# proxy config\nPOLY_PROXY_URL=http://testuser:{secret_pw}@198.51.100.10:31280\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("POLY_PROXY_URL", raising=False)
    monkeypatch.setenv("POLY_PROXY_ENV_PATH", str(env_file))

    loaded = hub_collector.load_proxy_url()
    assert loaded == f"http://testuser:{secret_pw}@198.51.100.10:31280"
    masked = hub_collector.mask_proxy_url(loaded)
    assert masked == "http://***@198.51.100.10:31280"
    assert secret_pw not in masked

    offline = hub_collector.fetch_geoblock(no_network=True)
    assert offline["via_proxy"] is True
    assert offline["proxy_masked"] == "http://***@198.51.100.10:31280"
    assert secret_pw not in json.dumps(offline)


def test_hub_collector_empty_bids_zero_vs_api_error_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid CLOB book with empty bids and active ask (e.g. ask=$0.001) MUST mark to $0.00 (`empty_bids_zero`)
    so dashboard MTM matches live_poly_copy/sim_poly_copy; API error (`book is None`) stays `entry_fallback`."""
    # Unit checks on price_from_orderbook
    assert hub_collector.price_from_orderbook(None) == (None, "entry_fallback")
    assert hub_collector.price_from_orderbook({"bids": [], "asks": []}) == (None, "entry_fallback")
    assert hub_collector.price_from_orderbook(
        {"bids": [], "asks": [{"price": "0.001", "size": "5000"}]}
    ) == (0.0, "empty_bids_zero")
    assert hub_collector.price_from_orderbook(
        {
            "bids": [{"price": "0.42", "size": "100"}, {"price": "0.45", "size": "50"}],
            "asks": [{"price": "0.47", "size": "100"}],
        }
    ) == (0.45, "clob_mid")

    # End-to-end collect_snapshot verification with 3 open positions: live bid, dead empty_bids_zero, and API error
    copy_db = tmp_path / "sim_copy_mtm.db"
    conn = sqlite3.connect(copy_db)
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
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT, action TEXT,
            source_wallet TEXT, tx_hash TEXT UNIQUE, market_question TEXT, token_id TEXT,
            outcome TEXT, wallet_price REAL, sim_price REAL, slippage_pct REAL,
            size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT
        );
        INSERT INTO bots_state VALUES ('poly_copy', 400.0, 355.0, 400.0, 400.0, 1, NULL, '2026-12-20T12:00:00Z', '2026-12-20');
        INSERT INTO tracked_wallets VALUES ('0xw1', 'Limousin', 1, 1797057238);
        INSERT INTO positions (bot_id, condition_id, market_question, token_id, outcome, shares, avg_entry_price, cost_usd, source_wallet, status, opened_at) VALUES
        ('poly_copy', '0xc_dead', 'Losing Match (unsettled)', 'tok_dead', 'Team A', 30.0, 0.50, 15.0, '0xw1', 'OPEN', '2026-12-20T10:00:00Z'),
        ('poly_copy', '0xc_live', 'Live Match', 'tok_live', 'Team B', 30.0, 0.50, 15.0, '0xw1', 'OPEN', '2026-12-20T10:00:00Z'),
        ('poly_copy', '0xc_err',  'API Error Match', 'tok_err', 'Team C', 30.0, 0.50, 15.0, '0xw1', 'OPEN', '2026-12-20T10:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(hub_collector, "collect_system_metrics", lambda no_network=False: {"containers": []})
    monkeypatch.setattr(
        hub_collector,
        "fetch_clob_orderbooks",
        lambda token_ids, no_network=False: {
            "tok_dead": {"bids": [], "asks": [{"price": "0.001", "size": "10000"}]},
            "tok_live": {"bids": [{"price": "0.60", "size": "500"}], "asks": [{"price": "0.62", "size": "500"}]},
            # tok_err intentionally omitted (simulates CLOB API failure)
        },
    )
    monkeypatch.setattr(hub_collector, "fetch_clob_midpoints", lambda token_ids, no_network=False: {})

    bots_cfg = [
        {
            "id": "poly_copy",
            "name": "Копитрейдер",
            "module_type": "poly_copy",
            "accent_color": "#38bdf8",
            "db_path": str(copy_db),
            "container_name": "sim_poly_copy",
        }
    ]
    snap = hub_collector.collect_snapshot(bots_cfg, no_network=False)
    by_tok = {p["token_id"]: p for p in snap["open_positions"]}

    # Dead losing token: marked strictly at $0.00, mtm_source = empty_bids_zero, outcome_hint = likely_loss!
    p_dead = by_tok["tok_dead"]
    assert p_dead["mtm_source"] == "empty_bids_zero"
    assert p_dead["mtm_price"] == 0.0
    assert p_dead["current_price"] == 0.0
    assert p_dead["mtm_value_usd"] == 0.0
    assert p_dead["unrealized_pnl_usd"] == -15.0
    assert p_dead["outcome_hint"] == "likely_loss"

    # Live token: marked at best_bid $0.60 -> $18.00 (+$3.00)
    p_live = by_tok["tok_live"]
    assert p_live["mtm_source"] == "clob_mid"
    assert p_live["mtm_price"] == 0.6
    assert p_live["mtm_value_usd"] == 18.0
    assert p_live["unrealized_pnl_usd"] == 3.0

    # API error token: safe fallback to entry_price ($15.00), current_price=None, outcome_hint=in_play
    p_err = by_tok["tok_err"]
    assert p_err["mtm_source"] == "entry_fallback"
    assert p_err["current_price"] is None
    assert p_err["mtm_value_usd"] == 15.0
    assert p_err["outcome_hint"] == "in_play"

    # Portfolio MTM = $355 cash + $0 (dead) + $18 (live) + $15 (fallback) = $388.00 (NEVER inflated to $403!)
    assert snap["summary"]["open_mtm_value_usd"] == 33.0
    assert snap["summary"]["mtm_equity_usd"] == 388.0
    assert snap["clob_midpoints_fetched"] == 2
