"""Integration tests for poly_trackers visibility (6 Paper bots, 1/1 Live), collector, AI facts & API."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
for _p in (str(DASHBOARD_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_analyst.facts import build_facts_from_snapshot  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402
from collector import hub_collector  # noqa: E402


def _seed_basic_bot_db(db_path: Path, bot_id: str, cash_usd: float = 2000.0, initial_balance: float = 2000.0) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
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
            CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT);
            CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT, condition_id TEXT, event_slug TEXT, question TEXT, market_question TEXT,
                asset TEXT, market_type TEXT, strike_low REAL, strike_high REAL, strike_label TEXT,
                sport TEXT, league TEXT, match_title TEXT, home_team TEXT, away_team TEXT, start_time_utc TEXT,
                odds_provider TEXT, sharp_book TEXT, sharp_decimal_odds REAL, overround REAL, fair_prob REAL,
                spot_at_entry REAL, forward_at_entry REAL, iv_at_entry REAL,
                outcome TEXT, side TEXT, token_id TEXT, shares REAL, avg_entry_price REAL, entry_vwap REAL,
                effective_price REAL, model_prob REAL, edge_at_entry REAL,
                cost_usd REAL, fee_usd REAL, exit_price REAL, payout_usd REAL, pnl_usd REAL,
                source_wallet TEXT, status TEXT, end_date TEXT, opened_at TEXT, closed_at TEXT
            );
            CREATE TABLE trades_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT, bot_id TEXT, action TEXT, condition_id TEXT, token_id TEXT,
                question TEXT, market_question TEXT, asset TEXT, strike_label TEXT,
                sport TEXT, sharp_book TEXT, match_title TEXT, strategy_kind TEXT,
                outcome TEXT, side TEXT, source_wallet TEXT,
                size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL,
                market_vwap REAL, sim_price REAL, whale_price REAL, slippage_pct REAL,
                iv_used REAL, net_edge REAL, cash_after REAL, note TEXT
            );
            """
        )
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO bots_state VALUES (?, ?, ?, ?, ?, 1, NULL, ?)",
            (bot_id, initial_balance, cash_usd, max(initial_balance, cash_usd), cash_usd, now_iso),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_trackers_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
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
                updated_at TEXT,
                daily_reset_date TEXT
            );
            CREATE TABLE bot_meta (bot_id TEXT, meta_key TEXT, meta_value TEXT, updated_at TEXT);
            CREATE TABLE tracker_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_slug TEXT NOT NULL, event_title TEXT NOT NULL, tracker_key TEXT NOT NULL,
                platform TEXT NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
                current_count INTEGER NOT NULL, hours_elapsed REAL NOT NULL, hours_remaining REAL NOT NULL,
                proj_mean REAL NOT NULL, proj_std REAL NOT NULL, dispersion_k REAL NOT NULL,
                pace_multiplier REAL NOT NULL, best_edge REAL, best_bucket_label TEXT, best_side TEXT,
                last_synced_at TEXT, bucket_evals_json TEXT NOT NULL, synced_at TEXT NOT NULL
            );
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT NOT NULL, condition_id TEXT NOT NULL, token_id TEXT NOT NULL,
                event_slug TEXT NOT NULL, event_title TEXT, tracker_key TEXT,
                bucket_label TEXT, bucket_lower INTEGER, bucket_upper INTEGER,
                question TEXT NOT NULL, outcome TEXT NOT NULL, side TEXT NOT NULL,
                entry_kind TEXT NOT NULL, status TEXT NOT NULL, entry_vwap REAL NOT NULL,
                fee_rate REAL, fee_exponent REAL, fee_usd REAL, shares REAL NOT NULL,
                cost_usd REAL NOT NULL, model_prob_at_entry REAL, edge_at_entry REAL,
                count_at_entry INTEGER, end_date TEXT, opened_at TEXT, closed_at TEXT,
                settlement_price REAL, payout_usd REAL, realized_pnl_usd REAL, close_reason TEXT
            );
            CREATE TABLE trades_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL, bot_id TEXT NOT NULL, action TEXT NOT NULL,
                condition_id TEXT, token_id TEXT, event_slug TEXT, bucket_label TEXT,
                question TEXT, outcome TEXT, side TEXT, price REAL, shares REAL,
                size_usd REAL, fee_usd REAL, model_prob REAL, net_edge REAL,
                pnl_usd REAL, cash_after REAL, note TEXT
            );
            CREATE TABLE skipped_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL, bot_id TEXT NOT NULL, event_slug TEXT,
                tracker_key TEXT, condition_id TEXT, bucket_label TEXT, question TEXT,
                side TEXT, reason TEXT NOT NULL, price REAL, model_prob REAL,
                net_edge REAL, details TEXT
            );
            """
        )
        now = datetime.now(timezone.utc)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        w_start_iso = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w_end_iso = (now + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1 closed TRACKER_TP (+$8.00 profit) + 1 open ($50.00 cost) -> cash = 2000 + 8 - 50 = 1958.00
        conn.execute(
            "INSERT INTO bots_state VALUES ('poly_trackers', 2000.0, 1958.0, 2008.0, 2000.0, 1, NULL, ?, ?)",
            (now_iso, now_iso[:10]),
        )
        conn.execute(
            """
            INSERT INTO positions (
                bot_id, condition_id, token_id, event_slug, event_title, tracker_key,
                bucket_label, bucket_lower, bucket_upper, question, outcome, side,
                entry_kind, status, entry_vwap, fee_rate, fee_exponent, fee_usd,
                shares, cost_usd, model_prob_at_entry, edge_at_entry, count_at_entry,
                end_date, opened_at
            ) VALUES (
                'poly_trackers', '0xelon_280', 'tok_elon_280_y',
                'elon-musk-of-tweets-december-15-december-22-2026',
                'Elon Musk # tweets Dec 15 - Dec 22', 'elonmusk',
                '280-299', 280, 299, 'Will Elon Musk post 280-299 tweets Dec 15-22?',
                'YES', 'YES', 'PROB', 'OPEN', 0.25, 0.01, 1.0, 0.37,
                198.5, 50.0, 0.34, 0.088, 194, ?, ?
            )
            """,
            (w_end_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO positions (
                bot_id, condition_id, token_id, event_slug, event_title, tracker_key,
                bucket_label, bucket_lower, bucket_upper, question, outcome, side,
                entry_kind, status, entry_vwap, fee_rate, fee_exponent, fee_usd,
                shares, cost_usd, model_prob_at_entry, edge_at_entry, count_at_entry,
                end_date, opened_at, closed_at, settlement_price, payout_usd, realized_pnl_usd, close_reason
            ) VALUES (
                'poly_trackers', '0xtrump_65', 'tok_trump_65_y',
                'donald-trump-of-truth-social-posts-december-15-december-22-2026',
                'Donald Trump # Truth Social posts Dec 15 - Dec 22', 'realDonaldTrump',
                '65-89', 65, 89, 'Will Donald Trump post 65-89 posts Dec 15-22?',
                'YES', 'YES', 'PROB', 'CLOSED', 0.40, 0.01, 1.0, 0.24,
                100.0, 40.0, 0.50, 0.10, 34, ?, ?, ?, 0.482, 48.0, 8.0, 'TRACKER_TP'
            )
            """,
            (w_end_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO trades_log (
                timestamp, bot_id, action, condition_id, token_id, event_slug, bucket_label,
                question, outcome, side, price, shares, size_usd, fee_usd,
                model_prob, net_edge, pnl_usd, cash_after, note
            ) VALUES
            (?, 'poly_trackers', 'BUY', '0xtrump_65', 'tok_trump_65_y',
             'donald-trump-of-truth-social-posts-december-15-december-22-2026', '65-89',
             'Will Donald Trump post 65-89 posts Dec 15-22?', 'YES', 'YES',
             0.40, 100.0, 40.0, 0.24, 0.50, 0.10, 0.0, 1960.0, 'TRACKER_BUY;kind=PROB'),
            (?, 'poly_trackers', 'TRACKER_TP', '0xtrump_65', 'tok_trump_65_y',
             'donald-trump-of-truth-social-posts-december-15-december-22-2026', '65-89',
             'Will Donald Trump post 65-89 posts Dec 15-22?', 'YES', 'YES',
             0.482, 100.0, 48.2, 0.2, 0.44, 0.04, 8.0, 2008.0, 'TRACKER_TP;net_bid=0.4800'),
            (?, 'poly_trackers', 'BUY', '0xelon_280', 'tok_elon_280_y',
             'elon-musk-of-tweets-december-15-december-22-2026', '280-299',
             'Will Elon Musk post 280-299 tweets Dec 15-22?', 'YES', 'YES',
             0.25, 198.5, 50.0, 0.37, 0.34, 0.088, 0.0, 1958.0, 'TRACKER_BUY;kind=PROB')
            """,
            (now_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO tracker_snapshots (
                event_slug, event_title, tracker_key, platform, window_start, window_end,
                current_count, hours_elapsed, hours_remaining, proj_mean, proj_std,
                dispersion_k, pace_multiplier, best_edge, best_bucket_label, best_side,
                last_synced_at, bucket_evals_json, synced_at
            ) VALUES
            ('elon-musk-of-tweets-december-15-december-22-2026', 'Elon Musk # tweets Dec 15 - Dec 22',
             'elonmusk', 'X', ?, ?, 194, 72.0, 96.0, 324.5, 42.1, 8.1, 1.04, 0.088, '280-299', 'YES',
             ?, '[{"label":"280-299","side":"YES","p_model":0.34,"best_ask":0.25,"vwap":0.25,"net_edge":0.088,"dead":false,"ok":true}]', ?),
            ('donald-trump-of-truth-social-posts-december-15-december-22-2026', 'Donald Trump # Truth Social posts Dec 15 - Dec 22',
             'realDonaldTrump', 'TRUTH_SOCIAL', ?, ?, 34, 72.0, 96.0, 74.2, 26.4, 1.5, 0.96, 0.041, '65-89', 'YES',
             ?, '[]', ?)
            """,
            (w_start_iso, w_end_iso, now_iso, now_iso, w_start_iso, w_end_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, bot_id, event_slug, tracker_key, condition_id, bucket_label,
                question, side, reason, price, model_prob, net_edge, details
            ) VALUES
            (?, 'poly_trackers', 'elon-sprint', 'elonmusk', '', '', '', '', 'SKIP_WINDOW_EDGE', NULL, NULL, NULL, 'elapsed_h=2.1'),
            (?, 'poly_trackers', 'elon-dec', 'elonmusk', '0x1', '300-319', 'Elon 300-319', 'YES', 'SKIP_EVENT_CAP', 0.20, 0.30, 0.095, 'event_open=2/2'),
            (?, 'poly_trackers', 'elon-dec', 'elonmusk', '0x2', '320-339', 'Elon 320-339', 'YES', 'SKIP_WINDOW_CLOSED', 0.32, 0.35, 0.02, 'recheck_3s_failed:SKIP_EDGE')
            """,
            (now_iso, now_iso, now_iso),
        )
        conn.execute("INSERT INTO bot_meta VALUES ('poly_trackers', 'accounting_ok', '1', ?)", (now_iso,))
        conn.execute(
            "INSERT INTO bot_meta VALUES ('poly_trackers', 'last_scan_summary_json', ?, ?)",
            (
                json.dumps(
                    {
                        "ts": now_iso,
                        "active_trackings": 9,
                        "events_evaluated": 2,
                        "events_stale": 0,
                        "events_window_edge": 1,
                        "entries_opened": 1,
                        "recheck_closed": 1,
                        "take_profits": 1,
                        "accounting_ok": True,
                        "http_429_count": 0,
                    }
                ),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_production_registry_visibility_6_paper_and_1_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "poly_weather")
    reg = BotRegistry()

    paper_bots = [b for b in reg.get_bots(env="paper") if not b.get("archived")]
    live_bots = [b for b in reg.get_bots(env="live") if not b.get("archived")]

    assert [b["id"] for b in paper_bots] == [
        "poly_copy",
        "poly_crypto",
        "poly_sport",
        "poly_arb",
        "poly_bonds",
        "poly_trackers",
        "poly_maker",
    ]
    assert [b["id"] for b in live_bots] == ["live_poly_copy"]

    tr = reg.get_bot("poly_trackers", env="paper")
    assert tr is not None
    assert tr["env"] == "paper"
    assert tr["container_name"] == "sim_poly_trackers"
    assert tr["db_path"] == "/root/sim_bots/data/sim_trackers.db"
    assert reg.get_bot("poly_trackers", env="live") is None
    assert reg.get_bot("poly_weather", env="paper") is None


def test_collector_api_and_ai_facts_6_paper_bots_and_1_live_with_poly_trackers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "poly_weather")

    copy_db = tmp_path / "sim_copy.db"
    weather_db = tmp_path / "sim_weather.db"
    crypto_db = tmp_path / "sim_crypto.db"
    sport_db = tmp_path / "sim_sport.db"
    arb_db = tmp_path / "sim_arb.db"
    bonds_db = tmp_path / "sim_bonds.db"
    trackers_db = tmp_path / "sim_trackers.db"
    live_copy_db = tmp_path / "live_copy.db"

    _seed_basic_bot_db(copy_db, "poly_copy", cash_usd=2150.0)
    _seed_basic_bot_db(weather_db, "poly_weather", cash_usd=1900.0)
    _seed_basic_bot_db(crypto_db, "poly_crypto", cash_usd=2100.0)
    _seed_basic_bot_db(sport_db, "poly_sport", cash_usd=2020.0)
    _seed_basic_bot_db(arb_db, "poly_arb", cash_usd=2000.0)
    _seed_basic_bot_db(bonds_db, "poly_bonds", cash_usd=2010.0)
    _seed_trackers_db(trackers_db)
    _seed_basic_bot_db(live_copy_db, "live_poly_copy", cash_usd=210.0, initial_balance=200.0)

    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "bots": [
                    {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "icon": "users", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy", "enabled": True},
                    {"id": "poly_weather", "env": "paper", "name": "Погода v2", "module_type": "poly_weather", "icon": "cloud-sun", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "enabled": True},
                    {"id": "poly_crypto", "env": "paper", "name": "Крипто-опционы", "module_type": "poly_crypto", "icon": "candlestick", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "enabled": True},
                    {"id": "poly_sport", "env": "paper", "name": "Спорт-Value", "module_type": "poly_sport", "icon": "trophy", "accent_color": "#f59e0b", "db_path": str(sport_db), "container_name": "sim_poly_sport", "enabled": True},
                    {"id": "poly_arb", "env": "paper", "name": "Арбитраж", "module_type": "poly_arb", "icon": "scale", "accent_color": "#14b8a6", "db_path": str(arb_db), "container_name": "sim_poly_arb", "enabled": True},
                    {"id": "poly_bonds", "env": "paper", "name": "Пост-фактум", "module_type": "poly_bonds", "icon": "shield-check", "accent_color": "#84cc16", "db_path": str(bonds_db), "container_name": "sim_poly_bonds", "enabled": True},
                    {"id": "poly_trackers", "env": "paper", "name": "Трекеры", "module_type": "poly_trackers", "icon": "activity", "accent_color": "#ec4899", "db_path": str(trackers_db), "container_name": "sim_poly_trackers", "enabled": True},
                    {"id": "live_poly_copy", "env": "live", "name": "Копитрейдер [Live]", "module_type": "poly_copy", "icon": "users", "accent_color": "#0ea5e9", "db_path": str(live_copy_db), "container_name": "live_poly_copy", "enabled": True},
                ]
            }
        ),
        encoding="utf-8",
    )

    reg = BotRegistry(path=reg_path, hidden_bots="poly_weather")
    paper_snap = hub_collector.collect_snapshot(
        reg.get_bots(env="paper"),
        no_network=True,
        hidden_bots="poly_weather",
    )
    live_snap = hub_collector.collect_snapshot(
        reg.get_bots(env="live"),
        no_network=True,
        hidden_bots="poly_weather",
    )

    # Paper: 6 / 6 visible (Weather hidden) and exact cent sum matches summary equity
    assert paper_snap["summary"]["active_bots"] == 6
    assert paper_snap["summary"]["total_bots"] == 6
    assert [b["id"] for b in paper_snap["bots"]] == [
        "poly_copy",
        "poly_crypto",
        "poly_sport",
        "poly_arb",
        "poly_bonds",
        "poly_trackers",
    ]
    sum_cards = round(sum(b["metrics"]["mtm_equity_usd"] for b in paper_snap["bots"]), 2)
    assert paper_snap["summary"]["mtm_equity_usd"] == sum_cards
    assert paper_snap["summary"]["initial_balance_usd"] == 12000.0  # 6 * $2,000

    tr_card = next(b for b in paper_snap["bots"] if b["id"] == "poly_trackers")
    assert tr_card["metrics"]["cash_usd"] == 1958.0
    assert tr_card["metrics"]["open_cost_usd"] == 50.0
    assert tr_card["metrics"]["realized_equity_usd"] == 2008.0
    assert tr_card["metrics"]["realized_pnl_usd"] == 8.0
    assert tr_card["details"]["accounting_ok"] is True
    assert len(tr_card["details"]["tracker_snapshots"]) == 2
    assert tr_card["details"]["total_skips"] == 3
    assert len(tr_card["closed_positions"]) == 1
    assert tr_card["closed_positions"][0]["close_status"] == "sold_profit"
    assert tr_card["closed_positions"][0]["payout_usd"] == 48.0

    # Live: strictly 1 / 1, ZERO poly_trackers
    assert live_snap["summary"]["active_bots"] == 1
    assert live_snap["summary"]["total_bots"] == 1
    assert [b["id"] for b in live_snap["bots"]] == ["live_poly_copy"]

    # AI Analyst facts include trackers_analytics in Paper and exclude it in Live
    facts_paper = build_facts_from_snapshot(paper_snap, hidden_bots="poly_weather")
    assert "trackers_analytics" in facts_paper
    assert len(facts_paper["trackers_analytics"]["live_trackers"]) == 2
    facts_live = build_facts_from_snapshot(live_snap, hidden_bots="poly_weather")
    assert "trackers_analytics" not in facts_live

    # FastAPI end-to-end check: Paper 6/6, Live 1/1, /api/bots/poly_trackers isolated to Paper
    def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
        parsed = json.loads(stdin_payload or "{}")
        env_lbl = parsed.get("env", "paper")
        snap = live_snap if env_lbl == "live" else paper_snap
        return 0, json.dumps(snap, ensure_ascii=False), "", 5

    auth_store = AuthStore(tmp_path / "users.db", disable_demo=False)
    mgr = TelemetryManager(reg, ssh_runner=fake_runner)
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth_store,
        enable_background_refresh=False,
        prod_mode=False,
        require_auth_all=False,
    )
    with TestClient(app) as client:
        rp = client.get("/api/snapshot?env=paper").json()
        assert rp["summary"]["active_bots"] == 6
        assert rp["summary"]["total_bots"] == 6
        assert [b["id"] for b in rp["bots"]] == [
            "poly_copy",
            "poly_crypto",
            "poly_sport",
            "poly_arb",
            "poly_bonds",
            "poly_trackers",
        ]

        rl = client.get("/api/snapshot?env=live").json()
        assert rl["summary"]["active_bots"] == 1
        assert rl["summary"]["total_bots"] == 1
        assert [b["id"] for b in rl["bots"]] == ["live_poly_copy"]

        assert client.get("/api/bots/poly_trackers?env=paper").status_code == 200
        assert client.get("/api/bots/poly_trackers?env=live").status_code == 404
