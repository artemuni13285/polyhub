"""Integration tests for poly_arb visibility (4/4 Paper, 1/1 Live), collector, AI facts, and accounting reconciliation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
for _p in (str(DASHBOARD_DIR), str(REPO_ROOT), str(REPO_ROOT / "poly_arb")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_analyst.facts import build_facts_from_snapshot  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402
from collector import hub_collector  # noqa: E402
from src.db import ArbDB  # noqa: E402
from src.orderbook import LegSpec, evaluate_arb_bundle  # noqa: E402


def _seed_simple_db(db_path: Path, bot_id: str, initial_balance: float = 2000.0, cash_usd: float = 2000.0) -> None:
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
                bot_id TEXT, timestamp TEXT, action TEXT, condition_id TEXT,
                question TEXT, market_question TEXT, asset TEXT, strike_label TEXT,
                sport TEXT, sharp_book TEXT, match_title TEXT,
                outcome TEXT, side TEXT, token_id TEXT, source_wallet TEXT,
                size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL,
                market_vwap REAL, sim_price REAL, whale_price REAL, slippage_pct REAL,
                iv_used REAL, net_edge REAL, note TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO bots_state VALUES (?, ?, ?, ?, ?, 1, NULL, '2026-12-19T12:00:00Z')",
            (bot_id, initial_balance, cash_usd, initial_balance, initial_balance),
        )
        conn.commit()
    finally:
        conn.close()


async def _seed_arb_db(db_path: Path) -> None:
    db = ArbDB(db_path, bot_id="poly_arb")
    await db.connect(initial_balance_usd=2000.0)
    end_iso = (datetime.now(timezone.utc) + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Seed verified & rejected logical pairs
    await db.save_verified_pair(
        pair_key="0xa|0xb",
        condition_id_a="0xa",
        condition_id_b="0xb",
        question_a="Will BTC hit $120k by Dec 24?",
        question_b="Will BTC hit $110k by Dec 24?",
        event_slug_a="btc-dec",
        event_slug_b="btc-dec",
        yes_token_a="ya",
        no_token_a="na",
        yes_token_b="yb",
        no_token_b="nb",
        end_date_a=end_iso,
        end_date_b=end_iso,
        fee_rate_a=0.01,
        fee_exp_a=1.0,
        fee_rate_b=0.01,
        fee_exp_b=1.0,
        relation_type="IMPLICATION_A_TO_B",
        strict_entailment=True,
        same_oracle=True,
        confidence=0.98,
        reason="Identical Binance BTC/USDT oracle; hitting $120k strictly implies hitting $110k.",
        model_name="gemini-3-flash-preview",
        tokens_in=350,
        tokens_out=50,
    )
    await db.save_verified_pair(
        pair_key="0xc|0xd",
        condition_id_a="0xc",
        condition_id_b="0xd",
        question_a="Will ETH hit $5k?",
        question_b="Will ETH ETF volume hit $1B?",
        event_slug_a="eth-dec",
        event_slug_b="eth-etf",
        yes_token_a="yc",
        no_token_a="nc",
        yes_token_b="yd",
        no_token_b="nd",
        end_date_a=end_iso,
        end_date_b=end_iso,
        fee_rate_a=0.01,
        fee_exp_a=1.0,
        fee_rate_b=0.01,
        fee_exp_b=1.0,
        relation_type="NONE",
        strict_entailment=False,
        same_oracle=False,
        confidence=0.15,
        reason="No mathematical implication; different oracles.",
        model_name="gemini-3-flash-preview",
    )

    # Seed skip funnel (all 4 key arb skip codes)
    for rsn in ("SKIP_WINDOW_CLOSED", "SKIP_EDGE", "SKIP_LIQUIDITY", "SKIP_VERTEX_REJECTED"):
        await db.log_skipped_signal(
            reason=rsn,
            strategy_kind="IMPLICATION_PAIR",
            arb_group_key=f"K:{rsn}",
            title=f"Sample {rsn}",
            cost_per_set=0.992,
            net_edge=0.008,
            min_depth_usd=45.0,
            days_to_expiry=4.0,
            note=f"test={rsn}",
        )

    # Open 1 atomic 2-leg bundle ($95 total cost)
    legs = [
        LegSpec("0xa", "btc-dec", "BTC Dec", "BTC $120k", "NO", "NO", "na", end_iso, 0.0, 1.0),
        LegSpec("0xb", "btc-dec", "BTC Dec", "BTC $110k", "YES", "YES", "yb", end_iso, 0.0, 1.0),
    ]
    books = {
        "na": {"asks": [{"price": "0.45", "size": "400"}], "bids": []},
        "yb": {"asks": [{"price": "0.50", "size": "400"}], "bids": []},
    }
    q = evaluate_arb_bundle(legs, books, days_to_expiry=4.0, budget_cap_usd=95.0)
    assert q.ok is True
    await db.open_arb_bundle_atomic(
        strategy_kind="IMPLICATION_PAIR",
        arb_group_key="IMP:0xa:0xb",
        title="BTC $120k => BTC $110k",
        event_slug="btc-dec",
        quote=q,
        max_payout_per_set=2.0,
    )
    await db.set_meta("accounting_ok", "1")
    await db.set_meta(
        "last_scan_summary_json",
        json.dumps(
            {
                "scanned_at": "2026-12-19T12:00:00Z",
                "status": "ok",
                "events_scanned": 200,
                "negrisk_events": 40,
                "negrisk_valid_complete": 12,
                "pairs_confirmed_active": 1,
                "vertex_calls_today": 2,
                "vertex_daily_limit": 180,
                "accounting_ok": True,
                "http_429_count": 0,
            }
        ),
    )
    await db.close()


def test_production_registry_visibility_4_paper_and_1_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify real bots_registry.json shows 4 active Paper bots (incl. poly_arb) and 1 Live bot (no poly_arb)."""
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

    arb = reg.get_bot("poly_arb", env="paper")
    assert arb is not None
    assert arb["env"] == "paper"
    assert arb["container_name"] == "sim_poly_arb"
    assert arb["db_path"] == "/root/sim_bots/data/sim_arb.db"
    assert reg.get_bot("poly_arb", env="live") is None
    assert reg.get_bot("poly_weather", env="paper") is None


def test_collector_and_api_4_of_4_paper_and_1_of_1_live_with_poly_arb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "poly_weather")

    copy_db = tmp_path / "sim_copy.db"
    weather_db = tmp_path / "sim_weather.db"
    crypto_db = tmp_path / "sim_crypto.db"
    sport_db = tmp_path / "sim_sport.db"
    arb_db = tmp_path / "sim_arb.db"
    live_copy_db = tmp_path / "live_copy.db"
    live_weather_db = tmp_path / "live_weather.db"

    _seed_simple_db(copy_db, "poly_copy", 2000.0, 2050.0)
    _seed_simple_db(weather_db, "poly_weather", 2000.0, 2999.0)
    _seed_simple_db(crypto_db, "poly_crypto", 2000.0, 1980.0)
    _seed_simple_db(sport_db, "poly_sport", 2000.0, 2020.0)
    asyncio.run(_seed_arb_db(arb_db))
    _seed_simple_db(live_copy_db, "live_poly_copy", 200.0, 210.0)
    _seed_simple_db(live_weather_db, "live_poly_weather", 200.0, 250.0)

    monkeypatch.setattr(hub_collector, "collect_system_metrics", lambda no_network=False: {"containers": []})

    bots_cfg = [
        {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy", "enabled": True},
        {"id": "poly_weather", "env": "paper", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "enabled": True},
        {"id": "poly_crypto", "env": "paper", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "enabled": True},
        {"id": "poly_sport", "env": "paper", "name": "Спорт-Value", "module_type": "poly_sport", "accent_color": "#f59e0b", "db_path": str(sport_db), "container_name": "sim_poly_sport", "enabled": True},
        {"id": "poly_arb", "env": "paper", "name": "Арбитраж", "module_type": "poly_arb", "accent_color": "#14b8a6", "db_path": str(arb_db), "container_name": "sim_poly_arb", "enabled": True},
        {"id": "live_poly_copy", "env": "live", "name": "Копитрейдер [Live]", "module_type": "poly_copy", "accent_color": "#0ea5e9", "db_path": str(live_copy_db), "container_name": "live_poly_copy", "enabled": True},
        {"id": "live_poly_weather", "env": "live", "name": "Погода v2 [Live]", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(live_weather_db), "container_name": "live_poly_weather", "enabled": True},
    ]

    # 1. Paper collector snapshot -> strictly 4/4 bots and exact cent reconciliation
    paper_cfg = [b for b in bots_cfg if b["env"] == "paper"]
    snap_paper = hub_collector.collect_snapshot(paper_cfg, no_network=True, hidden_bots="poly_weather")
    assert [b["id"] for b in snap_paper["bots"]] == ["poly_copy", "poly_crypto", "poly_sport", "poly_arb"]
    assert snap_paper["summary"]["active_bots"] == 4
    assert snap_paper["summary"]["total_bots"] == 4
    assert snap_paper["summary"]["initial_balance_usd"] == 8000.0
    expected_mtm = round(sum(b["metrics"]["mtm_equity_usd"] for b in snap_paper["bots"]), 2)
    assert snap_paper["summary"]["mtm_equity_usd"] == expected_mtm
    assert snap_paper["summary"]["mtm_equity_usd"] == 8050.0  # 2050 + 1980 + 2020 + 2000

    arb_bot = next(b for b in snap_paper["bots"] if b["id"] == "poly_arb")
    assert arb_bot["details"]["accounting_ok"] is True
    assert arb_bot["details"]["arb_pairs_stats"] == {
        "total": 2,
        "confirmed_active": 1,
        "confirmed_total": 1,
        "rejected_total": 1,
    }
    assert len(arb_bot["details"]["arb_pairs"]) == 2
    assert len(arb_bot["open_positions"]) == 2
    skip_actions = {s["action"] for s in arb_bot["details"]["skip_summary"]}
    assert {"SKIP_WINDOW_CLOSED", "SKIP_EDGE", "SKIP_LIQUIDITY", "SKIP_VERTEX_REJECTED"}.issubset(skip_actions)

    # 2. Live collector snapshot -> strictly 1/1 bot, ZERO poly_arb
    live_cfg = [b for b in bots_cfg if b["env"] == "live"]
    snap_live = hub_collector.collect_snapshot(live_cfg, no_network=True, hidden_bots="poly_weather")
    assert [b["id"] for b in snap_live["bots"]] == ["live_poly_copy"]
    assert snap_live["summary"]["active_bots"] == 1
    assert snap_live["summary"]["total_bots"] == 1

    # 3. AI Analyst facts include arb_analytics in Paper and exclude in Live
    facts_paper = build_facts_from_snapshot(snap_paper, hidden_bots="poly_weather")
    assert "arb_analytics" in facts_paper
    assert facts_paper["arb_analytics"]["pairs_stats"]["confirmed_active"] == 1
    assert facts_paper["portfolio"]["initial_deposit_usd"] == 8000.0
    facts_live = build_facts_from_snapshot(snap_live, hidden_bots="poly_weather")
    assert "arb_analytics" not in facts_live

    # 4. FastAPI end-to-end check: Paper 4/4, Live 1/1, /api/bots/poly_arb isolated to Paper
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps({"ssh_host": "test", "collector_remote_path": "/tmp/c.py", "refresh_interval_seconds": 30, "bots": bots_cfg}),
        encoding="utf-8",
    )
    reg = BotRegistry(reg_path)

    def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
        parsed = json.loads(stdin_payload or "{}")
        env_lbl = parsed.get("env", "paper")
        snap = snap_live if env_lbl == "live" else snap_paper
        return 0, json.dumps(snap, ensure_ascii=False), "", 5

    mgr = TelemetryManager(reg, ssh_runner=fake_runner)
    auth = AuthStore(tmp_path / "users.db", disable_demo=False)
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        enable_background_refresh=False,
        prod_mode=False,
        require_auth_all=False,
    )
    with TestClient(app) as client:
        rp = client.get("/api/snapshot?env=paper").json()
        assert rp["summary"]["active_bots"] == 4
        assert rp["summary"]["total_bots"] == 4
        assert [b["id"] for b in rp["bots"]] == ["poly_copy", "poly_crypto", "poly_sport", "poly_arb"]

        rl = client.get("/api/snapshot?env=live").json()
        assert rl["summary"]["active_bots"] == 1
        assert rl["summary"]["total_bots"] == 1
        assert [b["id"] for b in rl["bots"]] == ["live_poly_copy"]

        assert client.get("/api/bots/poly_arb?env=paper").status_code == 200
        assert client.get("/api/bots/poly_arb?env=live").status_code == 404
