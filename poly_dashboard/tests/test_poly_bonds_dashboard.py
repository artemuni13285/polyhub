"""Integration tests for poly_bonds visibility (5 Paper bots, 1/1 Live), collector, AI facts & API."""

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


def _seed_bonds_db(db_path: Path) -> None:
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
            CREATE TABLE bond_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                condition_id TEXT NOT NULL, outcome TEXT NOT NULL, question TEXT NOT NULL,
                event_slug TEXT NOT NULL, end_date TEXT NOT NULL, uma_status TEXT NOT NULL,
                target_price REAL NOT NULL, fact_confirmed INTEGER NOT NULL,
                confirmed_outcome TEXT NOT NULL, dispute_risk TEXT NOT NULL,
                confidence REAL NOT NULL, source_url TEXT NOT NULL,
                expected_settlement_hours REAL, reason TEXT NOT NULL,
                model_name TEXT NOT NULL, tokens_in INTEGER, tokens_out INTEGER,
                used_grounding INTEGER NOT NULL, checked_at TEXT NOT NULL, ttl_until TEXT
            );
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT NOT NULL, condition_id TEXT NOT NULL, token_id TEXT NOT NULL,
                event_slug TEXT, market_slug TEXT, question TEXT NOT NULL,
                outcome TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL,
                entry_vwap REAL NOT NULL, best_ask_at_entry REAL, fee_rate REAL, fee_exponent REAL,
                fee_usd REAL, shares REAL NOT NULL, cost_usd REAL NOT NULL,
                expected_net_roi REAL, source_url TEXT, confidence REAL, dispute_risk TEXT,
                end_date TEXT, opened_at TEXT, closed_at TEXT,
                settlement_price REAL, payout_usd REAL, realized_pnl_usd REAL, close_reason TEXT
            );
            CREATE TABLE trades_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL, bot_id TEXT NOT NULL, action TEXT NOT NULL,
                condition_id TEXT, token_id TEXT, question TEXT, outcome TEXT, side TEXT,
                price REAL, shares REAL, size_usd REAL, fee_usd REAL, pnl_usd REAL,
                cash_after REAL, note TEXT
            );
            CREATE TABLE skipped_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL, bot_id TEXT NOT NULL, condition_id TEXT,
                event_slug TEXT, question TEXT, outcome TEXT, reason TEXT NOT NULL,
                price REAL, net_roi REAL, volume_usd REAL, details TEXT
            );
            """
        )
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Open 1 bond ($80 cost, 82.4742 shares @ 0.97) -> cash = 1920.00
        conn.execute(
            "INSERT INTO bots_state VALUES ('poly_bonds', 2000.0, 1920.0, 2000.0, 2000.0, 1, NULL, ?, ?)",
            (now_iso, now_iso[:10]),
        )
        conn.execute(
            """
            INSERT INTO positions (
                bot_id, condition_id, token_id, event_slug, market_slug, question,
                outcome, side, status, entry_vwap, best_ask_at_entry, fee_rate, fee_exponent,
                fee_usd, shares, cost_usd, expected_net_roi, source_url, confidence, dispute_risk,
                end_date, opened_at
            ) VALUES (
                'poly_bonds', '0xfomc', 'tok_fomc_y', 'fomc-dec', 'fomc-hold',
                'Did the Fed hold rates in December 2026?', 'YES', 'YES', 'OPEN',
                0.97, 0.97, 0.0, 1.0, 0.0, 82.4742, 80.0, 0.0309,
                'https://federalreserve.gov/fomc', 0.99, 'LOW', ?, ?
            )
            """,
            (end_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO trades_log (
                timestamp, bot_id, action, condition_id, token_id, question, outcome, side,
                price, shares, size_usd, fee_usd, pnl_usd, cash_after, note
            ) VALUES (
                ?, 'poly_bonds', 'BUY', '0xfomc', 'tok_fomc_y',
                'Did the Fed hold rates in December 2026?', 'YES', 'YES',
                0.97, 82.4742, 80.0, 0.0, 0.0, 1920.0, 'BOND_BUY;roi=3.09%;conf=0.99'
            )
            """,
            (now_iso,),
        )
        conn.execute(
            """
            INSERT INTO bond_verifications (
                condition_id, outcome, question, event_slug, end_date, uma_status,
                target_price, fact_confirmed, confirmed_outcome, dispute_risk,
                confidence, source_url, expected_settlement_hours, reason,
                model_name, tokens_in, tokens_out, used_grounding, checked_at, ttl_until
            ) VALUES
            ('0xfomc', 'YES', 'Did the Fed hold rates in December 2026?', 'fomc-dec', ?, 'proposed',
             0.97, 1, 'YES', 'LOW', 0.99, 'https://federalreserve.gov/fomc', 4.0,
             'Official FOMC press release confirmed rates held unchanged.', 'gemini-3-flash-preview',
             450, 90, 1, ?, '2026-12-20T12:00:00Z'),
            ('0xdisp', 'YES', 'Will Satoshi move BTC in 2026?', 'satoshi-btc', ?, 'disputed',
             0.985, 0, 'NONE', 'HIGH', 0.40, '', NULL,
             'Active UMA dispute on resolution interpretation.', 'gemini-3-flash-preview',
             420, 80, 1, ?, NULL)
            """,
            (end_iso, now_iso, end_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, bot_id, condition_id, event_slug, question, outcome, reason, price, net_roi, volume_usd, details
            ) VALUES
            (?, 'poly_bonds', '0xdisp', 'satoshi-btc', 'Will Satoshi move BTC?', 'YES', 'SKIP_DISPUTE_RISK', 0.985, 0.015, 22000000, 'uma_status=disputed'),
            (?, 'poly_bonds', '0xwin', 'fomc-dec', 'Fed decision', 'YES', 'SKIP_WINDOW_CLOSED', 0.994, 0.006, 200000, 'RECHECK_3S:SKIP_PRICE_WINDOW')
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO bot_meta VALUES ('poly_bonds', 'accounting_ok', '1', ?)",
            (now_iso,),
        )
        conn.execute(
            "INSERT INTO bot_meta VALUES ('poly_bonds', 'last_scan_summary_json', ?, ?)",
            (
                json.dumps(
                    {
                        "scanned_at": now_iso,
                        "status": "ok",
                        "markets_scanned": 300,
                        "prefilter_candidates": 18,
                        "book_passed_candidates": 6,
                        "verifications_approved": 1,
                        "vertex_verifications_today": 2,
                        "vertex_daily_limit": 150,
                        "vertex_model": "gemini-3-flash-preview",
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


def test_production_registry_visibility_5_paper_and_1_live(monkeypatch: pytest.MonkeyPatch) -> None:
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

    bonds = reg.get_bot("poly_bonds", env="paper")
    assert bonds is not None
    assert bonds["env"] == "paper"
    assert bonds["container_name"] == "sim_poly_bonds"
    assert bonds["db_path"] == "/root/sim_bots/data/sim_bonds.db"
    assert reg.get_bot("poly_bonds", env="live") is None
    assert reg.get_bot("poly_weather", env="paper") is None


def test_collector_api_and_ai_facts_5_paper_bots_and_1_live_with_poly_bonds(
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
    live_copy_db = tmp_path / "live_copy.db"

    _seed_basic_bot_db(copy_db, "poly_copy", cash_usd=2150.0)
    _seed_basic_bot_db(weather_db, "poly_weather", cash_usd=1900.0)
    _seed_basic_bot_db(crypto_db, "poly_crypto", cash_usd=2100.0)
    _seed_basic_bot_db(sport_db, "poly_sport", cash_usd=2020.0)
    _seed_basic_bot_db(arb_db, "poly_arb", cash_usd=2000.0)
    _seed_bonds_db(bonds_db)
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

    # Paper: 5 / 5 visible (Weather hidden) and exact cent sum matches summary equity
    assert paper_snap["summary"]["active_bots"] == 5
    assert paper_snap["summary"]["total_bots"] == 5
    assert [b["id"] for b in paper_snap["bots"]] == [
        "poly_copy",
        "poly_crypto",
        "poly_sport",
        "poly_arb",
        "poly_bonds",
    ]
    sum_cards = round(sum(b["metrics"]["mtm_equity_usd"] for b in paper_snap["bots"]), 2)
    assert paper_snap["summary"]["mtm_equity_usd"] == sum_cards
    assert paper_snap["summary"]["initial_balance_usd"] == 10000.0  # 5 * $2,000

    bonds_card = next(b for b in paper_snap["bots"] if b["id"] == "poly_bonds")
    assert bonds_card["metrics"]["cash_usd"] == 1920.0
    assert bonds_card["metrics"]["open_cost_usd"] == 80.0
    assert bonds_card["metrics"]["realized_equity_usd"] == 2000.0
    assert bonds_card["details"]["accounting_ok"] is True
    assert bonds_card["details"]["bond_verifications_stats"]["total"] == 2
    assert bonds_card["details"]["bond_verifications_stats"]["approved"] == 1
    assert bonds_card["details"]["bond_verifications_stats"]["high_risk"] == 1
    assert len(bonds_card["details"]["bond_verifications"]) == 2
    assert bonds_card["details"]["total_skips"] == 2

    # Live: strictly 1 / 1, no poly_bonds, no poly_weather
    assert live_snap["summary"]["active_bots"] == 1
    assert live_snap["summary"]["total_bots"] == 1
    assert [b["id"] for b in live_snap["bots"]] == ["live_poly_copy"]

    # AI Analyst facts include bonds_analytics in Paper and exclude it in Live
    facts_paper = build_facts_from_snapshot(paper_snap, hidden_bots="poly_weather")
    assert "bonds_analytics" in facts_paper
    assert facts_paper["bonds_analytics"]["verifications_stats"]["approved"] == 1
    facts_live = build_facts_from_snapshot(live_snap, hidden_bots="poly_weather")
    assert "bonds_analytics" not in facts_live

    # FastAPI end-to-end check: Paper 5/5, Live 1/1, /api/bots/poly_bonds isolated to Paper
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
        assert rp["summary"]["active_bots"] == 5
        assert rp["summary"]["total_bots"] == 5
        assert [b["id"] for b in rp["bots"]] == [
            "poly_copy",
            "poly_crypto",
            "poly_sport",
            "poly_arb",
            "poly_bonds",
        ]

        rl = client.get("/api/snapshot?env=live").json()
        assert rl["summary"]["active_bots"] == 1
        assert rl["summary"]["total_bots"] == 1
        assert [b["id"] for b in rl["bots"]] == ["live_poly_copy"]

        assert client.get("/api/bots/poly_bonds?env=paper").status_code == 200
        assert client.get("/api/bots/poly_bonds?env=live").status_code == 404
