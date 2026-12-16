"""Unit tests for per-bot & portfolio history across today (Asia/Tomsk), 24h, 7d, 30d, all and env isolation."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

DASH_DIR = Path(__file__).resolve().parent.parent
COLLECTOR_DIR = DASH_DIR / "collector"
for p in (str(DASH_DIR), str(COLLECTOR_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import hub_collector  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.bot_history import build_bot_history, build_portfolio_history  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def _make_sample_bot(
    *,
    bot_id: str = "poly_copy",
    env: str = "paper",
    initial_balance: float = 2000.0,
    realized_pnl: float = 49.25,
    unrealized_pnl: float = 2.45,
    trades_log: list[dict[str, Any]] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
    closed_positions: list[dict[str, Any]] | None = None,
    daily_stats: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    open_cost = sum(float(p.get("cost_usd", 0.0)) for p in (open_positions or []))
    return {
        "id": bot_id,
        "env": env,
        "name": "Копитрейдер [Live]" if env == "live" else "Копитрейдер",
        "module_type": "poly_copy",
        "metrics": {
            "initial_balance_usd": initial_balance,
            "cash_usd": round(initial_balance + realized_pnl - open_cost, 2),
            "open_cost_usd": round(open_cost, 2),
            "open_mtm_value_usd": round(open_cost + unrealized_pnl, 2),
            "realized_equity_usd": round(initial_balance + realized_pnl, 2),
            "mtm_equity_usd": round(initial_balance + realized_pnl + unrealized_pnl, 2),
            "realized_pnl_usd": realized_pnl,
            "unrealized_pnl_usd": unrealized_pnl,
            "open_positions_count": len(open_positions or []),
        },
        "state": {"is_active": True, "pause_reason": None},
        "open_positions": open_positions or [],
        "closed_positions": closed_positions or [],
        "daily_stats": daily_stats or [],
        "details": {"trades_log": trades_log or []},
    }


def test_today_window_strict_tomsk_midnight_boundary_and_all_five_periods() -> None:
    # 2026-12-14 13:30:00Z == 2026-12-14 20:30:00+07:00 (Asia/Tomsk)
    # 00:00:00 Tomsk today == 2026-12-13 17:00:00Z
    collected_at = "2026-12-14T13:30:00Z"

    trades_log = [
        # Yesterday 23:55 Tomsk (16:55 UTC Dec 13) -> BEFORE today window, INSIDE 24h window!
        {
            "id": 1,
            "timestamp": "2026-12-13T15:00:00Z",
            "action": "BUY",
            "market_question": "Yesterday Market",
            "size_usd": 60.0,
            "fee_usd": 0.0,
            "pnl_usd": 0.0,
        },
        {
            "id": 2,
            "timestamp": "2026-12-13T16:55:00Z",
            "action": "RESOLVE",
            "market_question": "Yesterday Market",
            "size_usd": 100.0,
            "fee_usd": 0.0,
            "pnl_usd": 40.0,
        },
        # Today 00:05 Tomsk (17:05 UTC Dec 13) -> INSIDE today AND 24h!
        {
            "id": 3,
            "timestamp": "2026-12-13T17:01:00Z",
            "action": "BUY",
            "market_question": "Early Tomsk Win",
            "size_usd": 20.0,
            "fee_usd": 0.0,
            "pnl_usd": 0.0,
        },
        {
            "id": 4,
            "timestamp": "2026-12-13T17:05:00Z",
            "action": "RESOLVE",
            "market_question": "Early Tomsk Win",
            "size_usd": 32.5,
            "fee_usd": 0.0,
            "pnl_usd": 12.5,
        },
        # Today 15:00 Tomsk (08:00 UTC Dec 14) -> INSIDE today AND 24h!
        {
            "id": 5,
            "timestamp": "2026-12-14T06:00:00Z",
            "action": "BUY",
            "market_question": "Afternoon Sell",
            "size_usd": 15.0,
            "fee_usd": 0.0,
            "pnl_usd": 0.0,
        },
        {
            "id": 6,
            "timestamp": "2026-12-14T08:00:00Z",
            "action": "SELL",
            "market_question": "Afternoon Sell",
            "size_usd": 11.75,
            "fee_usd": 0.0,
            "pnl_usd": -3.25,
        },
        # Active open position opened today 17:00 Tomsk (10:00 UTC Dec 14)
        {
            "id": 7,
            "timestamp": "2026-12-14T10:00:00Z",
            "action": "BUY",
            "market_question": "Open Position",
            "size_usd": 25.0,
            "fee_usd": 0.0,
            "pnl_usd": 0.0,
        },
    ]
    closed_positions = [
        {
            "id": 101,
            "market_label": "Yesterday Market",
            "entry_cost_usd": 60.0,
            "cost_usd": 60.0,
            "payout_usd": 100.0,
            "realized_pnl_usd": 40.0,
            "opened_at": "2026-12-13T15:00:00Z",
            "closed_at": "2026-12-13T16:55:00Z",
        },
        {
            "id": 102,
            "market_label": "Early Tomsk Win",
            "entry_cost_usd": 20.0,
            "cost_usd": 20.0,
            "payout_usd": 32.5,
            "realized_pnl_usd": 12.5,
            "opened_at": "2026-12-13T17:01:00Z",
            "closed_at": "2026-12-13T17:05:00Z",
        },
        {
            "id": 103,
            "market_label": "Afternoon Sell",
            "entry_cost_usd": 15.0,
            "cost_usd": 15.0,
            "payout_usd": 11.75,
            "realized_pnl_usd": -3.25,
            "opened_at": "2026-12-14T06:00:00Z",
            "closed_at": "2026-12-14T08:00:00Z",
        },
    ]
    open_positions = [
        {
            "id": 201,
            "market_label": "Open Position",
            "cost_usd": 25.0,
            "unrealized_pnl_usd": 2.45,
            "opened_at": "2026-12-14T10:00:00Z",
        }
    ]

    bot = _make_sample_bot(
        bot_id="poly_copy",
        env="paper",
        initial_balance=2000.0,
        realized_pnl=49.25,
        unrealized_pnl=2.45,
        trades_log=trades_log,
        open_positions=open_positions,
        closed_positions=closed_positions,
    )

    h_today = build_bot_history(bot, collected_at, period="today", tz_name="Asia/Tomsk")
    assert h_today["has_activity"] is True
    assert h_today["window_start_local"] == "2026-12-14T00:00:00+07:00"
    assert h_today["window_start_utc"] == "2026-12-13T17:00:00Z"
    assert h_today["summary"]["baseline_realized_pnl_usd"] == 40.0
    assert h_today["summary"]["period_realized_delta_usd"] == 9.25  # +12.50 - 3.25
    assert h_today["summary"]["period_mtm_delta_usd"] == 11.7  # +9.25 + 2.45
    assert h_today["summary"]["buys"] == 3  # 20 + 15 + 25 = 60
    assert h_today["summary"]["closes"] == 2
    assert h_today["summary"]["wins"] == 1
    assert h_today["summary"]["losses"] == 1
    assert h_today["summary"]["turnover_usd"] == 60.0
    assert h_today["summary"]["payout_usd"] == 44.25  # 32.50 + 11.75
    assert h_today["profit_series"][0]["label"] == "00:00"
    assert h_today["profit_series"][0]["realized_pnl_usd"] == 0.0
    assert h_today["profit_series"][-1]["label"] == "Сейчас"
    assert h_today["profit_series"][-1]["realized_pnl_usd"] == 9.25
    assert h_today["profit_series"][-1]["mtm_pnl_usd"] == 11.7

    # 24h includes yesterday's 23:55 Tomsk trade (20h35m ago)
    h_24h = build_bot_history(bot, collected_at, period="24h", tz_name="Asia/Tomsk")
    assert h_24h["summary"]["baseline_realized_pnl_usd"] == 0.0
    assert h_24h["summary"]["period_realized_delta_usd"] == 49.25
    assert h_24h["summary"]["period_mtm_delta_usd"] == 51.7
    assert h_24h["summary"]["buys"] == 4
    assert h_24h["summary"]["closes"] == 3
    assert h_24h["summary"]["wins"] == 2
    assert h_24h["summary"]["losses"] == 1
    assert h_24h["summary"]["turnover_usd"] == 120.0
    assert h_24h["summary"]["payout_usd"] == 144.25

    h_7d = build_bot_history(bot, collected_at, period="7d", tz_name="Asia/Tomsk")
    assert len(h_7d["profit_series"]) == 7
    assert h_7d["summary"]["period_realized_delta_usd"] == 49.25
    assert h_7d["profit_series"][-1]["mtm_pnl_usd"] == 51.7

    h_30d = build_bot_history(bot, collected_at, period="30d", tz_name="Asia/Tomsk")
    assert len(h_30d["profit_series"]) == 30
    assert len(h_30d["deals_series"]) == 30

    h_all = build_bot_history(bot, collected_at, period="all", tz_name="Asia/Tomsk")
    assert h_all["profit_series"][0]["label"] == "Старт"
    assert h_all["profit_series"][-1]["label"] == "Сейчас"
    assert h_all["summary"]["period_realized_delta_usd"] == 49.25
    assert h_all["summary"]["period_mtm_delta_usd"] == 51.7


def test_7d_window_subtracts_prior_baseline_when_older_history_exists() -> None:
    collected_at = "2026-12-20T12:00:00Z"
    bot = _make_sample_bot(
        bot_id="poly_weather",
        initial_balance=2000.0,
        realized_pnl=125.0,
        unrealized_pnl=5.0,
        trades_log=[
            {"id": 1, "timestamp": "2026-12-05T10:00:00Z", "action": "RESOLVE", "size_usd": 200.0, "fee_usd": 0.0, "pnl_usd": 100.0},
            {"id": 2, "timestamp": "2026-12-18T10:00:00Z", "action": "RESOLVE", "size_usd": 75.0, "fee_usd": 0.0, "pnl_usd": 25.0},
        ],
        open_positions=[
            {"id": 10, "cost_usd": 50.0, "unrealized_pnl_usd": 5.0, "opened_at": "2026-12-19T08:00:00Z"},
        ],
    )
    h_7d = build_bot_history(bot, collected_at, period="7d", tz_name="Asia/Tomsk")
    h_all = build_bot_history(bot, collected_at, period="all", tz_name="Asia/Tomsk")

    assert h_7d["summary"]["baseline_realized_pnl_usd"] == 100.0
    assert h_7d["summary"]["period_realized_delta_usd"] == 25.0
    assert h_7d["summary"]["period_mtm_delta_usd"] == 30.0
    assert h_7d["profit_series"][-1]["realized_pnl_usd"] == 25.0
    assert h_7d["profit_series"][-1]["mtm_pnl_usd"] == 30.0

    assert h_all["summary"]["baseline_realized_pnl_usd"] == 0.0
    assert h_all["summary"]["period_realized_delta_usd"] == 125.0
    assert h_all["summary"]["period_mtm_delta_usd"] == 130.0


def test_zero_trade_bot_with_skip_only_days_returns_empty_flat_zero() -> None:
    bot = _make_sample_bot(
        bot_id="poly_sport",
        env="paper",
        initial_balance=2000.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        daily_stats=[
            {"date": "2026-12-13", "buys": 0, "closes": 0, "wins": 0, "losses": 0, "skips": 450, "realized_pnl_usd": 0.0, "buy_volume_usd": 0.0, "payout_usd": 0.0},
            {"date": "2026-12-14", "buys": 0, "closes": 0, "wins": 0, "losses": 0, "skips": 820, "realized_pnl_usd": 0.0, "buy_volume_usd": 0.0, "payout_usd": 0.0},
        ],
    )
    for p in ("today", "24h", "7d", "30d", "all"):
        hist = build_bot_history(bot, "2026-12-14T13:30:00Z", period=p, tz_name="Asia/Tomsk")
        assert hist["has_activity"] is False
        assert hist["summary"]["total_deals"] == 0
        assert hist["summary"]["period_mtm_delta_usd"] == 0.0
        assert all(pt["mtm_pnl_usd"] == 0.0 and pt["realized_pnl_usd"] == 0.0 for pt in hist["profit_series"])


def test_api_bot_history_endpoints_strict_paper_vs_live_isolation(tmp_path: Path) -> None:
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "test-host",
                "collector_remote_path": "/tmp/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [
                    {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "db_path": "/tmp/p.db", "container_name": "sim_poly_copy"},
                    {"id": "live_poly_copy", "env": "live", "name": "Копитрейдер [Live]", "module_type": "poly_copy", "db_path": "/tmp/l.db", "container_name": "live_poly_copy"},
                ],
            }
        ),
        encoding="utf-8",
    )

    paper_bot = _make_sample_bot(
        bot_id="poly_copy",
        env="paper",
        initial_balance=2000.0,
        realized_pnl=875.56,
        unrealized_pnl=-8.99,
        trades_log=[
            {"id": 1, "timestamp": "2026-12-14T05:00:00Z", "action": "RESOLVE", "size_usd": 995.56, "fee_usd": 0.0, "pnl_usd": 875.56}
        ],
        open_positions=[
            {"id": 10, "cost_usd": 120.0, "unrealized_pnl_usd": -8.99, "opened_at": "2026-12-14T08:00:00Z"}
        ],
    )
    live_bot = _make_sample_bot(
        bot_id="live_poly_copy",
        env="live",
        initial_balance=200.0,
        realized_pnl=0.0,
        unrealized_pnl=2.45,
        trades_log=[
            {"id": 1, "timestamp": "2026-12-14T10:30:00Z", "action": "BUY", "size_usd": 5.0, "fee_usd": 0.05, "pnl_usd": 0.0}
        ],
        open_positions=[
            {"id": 1, "cost_usd": 5.0, "unrealized_pnl_usd": 2.45, "opened_at": "2026-12-14T10:30:00Z"}
        ],
    )

    def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
        parsed = json.loads(stdin_payload or "{}")
        env_lbl = parsed.get("env", "paper")
        b = live_bot if env_lbl == "live" else paper_bot
        snap = {
            "schema_version": "1.0",
            "env": env_lbl,
            "live_execution_mode": "LIVE_DRY_RUN" if env_lbl == "live" else "PAPER",
            "collected_at": "2026-12-14T13:30:00Z",
            "errors": [],
            "summary": {
                "initial_balance_usd": b["metrics"]["initial_balance_usd"],
                "realized_equity_usd": b["metrics"]["realized_equity_usd"],
                "mtm_equity_usd": b["metrics"]["mtm_equity_usd"],
                "cash_usd": b["metrics"]["cash_usd"],
                "open_cost_usd": b["metrics"]["open_cost_usd"],
                "open_mtm_value_usd": b["metrics"]["open_mtm_value_usd"],
                "utilization_pct": 5.0,
                "open_positions_count": 1,
                "realized_pnl_usd": b["metrics"]["realized_pnl_usd"],
                "realized_pnl_pct": 0.0,
                "unrealized_pnl_usd": b["metrics"]["unrealized_pnl_usd"],
                "unrealized_pnl_pct": 0.0,
                "win_potential": {"payout_usd": 0.0, "net_profit_usd": 0.0, "roi_pct": 0.0},
                "active_bots": 1,
                "total_bots": 1,
                "allocation": [],
                "vertex_ai": None,
            },
            "analytics": {"pnl_series": [], "daily_activity": []},
            "bots": [b],
            "open_positions": b["open_positions"],
            "events": [],
            "system": {"containers": [], "geoblock": {"blocked": False, "country": "LV"}},
        }
        return 0, json.dumps(snap), "", 5

    reg = BotRegistry(reg_path)
    mgr = TelemetryManager(reg, ssh_runner=fake_runner)
    app = create_app(registry=reg, telemetry=mgr, enable_background_refresh=False, prod_mode=False, require_auth_all=False)

    with TestClient(app) as client:
        r_live = client.get("/api/bots/live_poly_copy/history?env=live&period=today")
        assert r_live.status_code == 200
        body_live = r_live.json()
        assert body_live["env"] == "live"
        assert body_live["history"]["summary"]["initial_balance_usd"] == 200.0
        assert body_live["history"]["summary"]["period_mtm_delta_usd"] == 2.45
        assert body_live["history"]["summary"]["turnover_usd"] == 5.0

        r_paper = client.get("/api/bots/poly_copy/history?env=paper&period=today")
        assert r_paper.status_code == 200
        body_paper = r_paper.json()
        assert body_paper["env"] == "paper"
        assert body_paper["history"]["summary"]["initial_balance_usd"] == 2000.0
        assert body_paper["history"]["summary"]["period_realized_delta_usd"] == 875.56

        # Cross-env isolation must strictly 404
        assert client.get("/api/bots/live_poly_copy/history?env=paper&period=today").status_code == 404
        assert client.get("/api/bots/poly_copy/history?env=live&period=today").status_code == 404

        # Unsupported period must 400
        assert client.get("/api/bots/poly_copy/history?env=paper&period=99d").status_code == 400

        # /api/bots/{bot_id}?period=today includes embedded history
        r_detail = client.get("/api/bots/live_poly_copy?env=live&period=today")
        assert r_detail.status_code == 200
        assert r_detail.json()["history"]["summary"]["period_mtm_delta_usd"] == 2.45

        # /api/portfolio/history supports today and respects env
        r_port = client.get("/api/portfolio/history?env=live&period=today")
        assert r_port.status_code == 200
        assert r_port.json()["history"]["env"] == "live"
        assert r_port.json()["history"]["summary"]["initial_balance_usd"] == 200.0
        assert r_port.json()["history"]["summary"]["period_mtm_delta_usd"] == 2.45


def test_collector_enriches_per_bot_analytics_wins_losses_and_payouts(tmp_path: Path) -> None:
    db_path = tmp_path / "live_copy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE bots_state (bot_id TEXT PRIMARY KEY, initial_balance_usd REAL, cash_usd REAL, peak_equity_usd REAL, daily_start_equity_usd REAL, is_active INTEGER, pause_reason TEXT, updated_at TEXT, daily_reset_date TEXT);
        CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
        CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, condition_id TEXT, market_question TEXT, token_id TEXT, outcome TEXT, shares REAL, avg_entry_price REAL, cost_usd REAL, source_wallet TEXT, status TEXT, opened_at TEXT, closed_at TEXT);
        CREATE TABLE trades_log (id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT, timestamp TEXT, action TEXT, source_wallet TEXT, tx_hash TEXT UNIQUE, market_question TEXT, token_id TEXT, outcome TEXT, wallet_price REAL, sim_price REAL, slippage_pct REAL, size_usd REAL, shares REAL, fee_usd REAL, pnl_usd REAL, note TEXT);
        INSERT INTO bots_state VALUES ('live_poly_copy', 200.0, 202.45, 205.0, 200.0, 1, NULL, '2026-12-14T12:00:00Z', '2026-12-14');
        INSERT INTO tracked_wallets VALUES ('0xwhale', 'Whale1', 1, 100);
        INSERT INTO trades_log (bot_id, timestamp, action, source_wallet, tx_hash, market_question, token_id, outcome, wallet_price, sim_price, slippage_pct, size_usd, shares, fee_usd, pnl_usd, note) VALUES
        ('live_poly_copy', '2026-12-14T08:00:00Z', 'BUY', '0xwhale', 'tx1', 'Mkt1', 't1', 'YES', 0.5, 0.5, 0.0, 5.0, 10.0, 0.05, 0.0, 'buy'),
        ('live_poly_copy', '2026-12-14T09:00:00Z', 'RESOLVE', '0xwhale', 'tx2', 'Mkt1', 't1', 'YES', 1.0, 1.0, 0.0, 8.65, 10.0, 0.0, 3.65, 'WIN'),
        ('live_poly_copy', '2026-12-14T10:00:00Z', 'BUY', '0xwhale', 'tx3', 'Mkt2', 't2', 'NO', 0.5, 0.5, 0.0, 5.0, 10.0, 0.05, 0.0, 'buy'),
        ('live_poly_copy', '2026-12-14T11:00:00Z', 'SELL', '0xwhale', 'tx4', 'Mkt2', 't2', 'NO', 0.38, 0.38, 0.0, 3.85, 10.0, 0.05, -1.20, 'sell');
        """
    )
    conn.commit()
    conn.close()

    snap = hub_collector.collect_snapshot(
        [
            {
                "id": "live_poly_copy",
                "env": "live",
                "name": "Копитрейдер [Live]",
                "module_type": "poly_copy",
                "accent_color": "#0ea5e9",
                "db_path": str(db_path),
            }
        ],
        no_network=True,
    )
    assert snap["errors"] == []
    bot = snap["bots"][0]
    assert bot["analytics"]["daily_activity"][0]["wins"] == 1
    assert bot["analytics"]["daily_activity"][0]["losses"] == 1
    assert bot["analytics"]["daily_activity"][0]["payout_usd"] == pytest.approx(12.45, abs=0.01)  # 8.65 + (3.85 - 0.05)
    assert bot["analytics"]["pnl_series"][0]["realized_pnl_usd"] == pytest.approx(2.45, abs=0.01)
    assert snap["analytics"]["pnl_series"][0]["wins"] == 1
    assert snap["analytics"]["pnl_series"][0]["losses"] == 1


def test_same_day_launched_live_bot_stays_zero_before_first_trade() -> None:
    """Same-day daily_stats/pnl_series must NEVER project end-of-day MTM backward onto hours before launch."""
    collected_at = "2026-12-14T13:45:00Z"  # 20:45 Tomsk
    live_bot = _make_sample_bot(
        bot_id="live_poly_copy",
        env="live",
        initial_balance=200.0,
        realized_pnl=0.0,
        unrealized_pnl=-1.52,
        trades_log=[
            {"id": 1, "timestamp": "2026-12-14T10:21:17Z", "action": "BUY", "size_usd": 10.0, "fee_usd": 0.1, "pnl_usd": 0.0}
        ],
        open_positions=[
            {"id": 1, "cost_usd": 10.0, "unrealized_pnl_usd": -1.52, "opened_at": "2026-12-14T10:21:17Z"}
        ],
        daily_stats=[
            {"date": "2026-12-14", "buys": 1, "closes": 0, "wins": 0, "losses": 0, "skips": 10, "realized_pnl_usd": 0.0, "buy_volume_usd": 10.0, "payout_usd": 0.0}
        ],
    )
    for period in ("today", "24h"):
        h = build_bot_history(live_bot, collected_at, period=period, tz_name="Asia/Tomsk")
        # Every point strictly before 10:21:17Z (17:21 Tomsk) MUST have realized=0.0 and mtm=None (no MTM snapshot yet!)
        pre_launch_pts = [pt for pt in h["profit_series"] if pt["timestamp_utc"] < "2026-12-14T10:21:17Z"]
        assert len(pre_launch_pts) >= 3
        assert all(
            pt["mtm_pnl_usd"] is None and pt["has_mtm_snapshot"] is False and pt["realized_pnl_usd"] == 0.0
            for pt in pre_launch_pts
        )
        assert h["profit_series"][-1]["mtm_pnl_usd"] == -1.52
        assert h["profit_series"][-1]["has_mtm_snapshot"] is True

