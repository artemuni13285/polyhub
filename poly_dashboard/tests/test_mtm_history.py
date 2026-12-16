"""Unit tests for MtmHistoryStore, lifespan 10-min recorder, hybrid Live scoping, and honest MTM curves."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

DASH_DIR = Path(__file__).resolve().parent.parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.bot_history import build_bot_history, build_portfolio_history  # noqa: E402
from backend.mtm_history import MtmHistoryStore  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def _make_bot(
    *,
    bot_id: str,
    env: str,
    execution_mode: str,
    initial_balance: float = 200.0,
    realized_pnl: float = 0.0,
    unrealized_pnl: float = 0.0,
    open_cost: float = 10.0,
    open_count: int = 1,
    trades_log: list[dict[str, Any]] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
    closed_positions: list[dict[str, Any]] | None = None,
    daily_stats: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cash = round(initial_balance + realized_pnl - open_cost, 2)
    return {
        "id": bot_id,
        "env": env,
        "execution_mode": execution_mode,
        "name": bot_id,
        "module_type": "poly_weather" if "weather" in bot_id else "poly_copy",
        "accent_color": "#0ea5e9",
        "state": {"is_active": True, "pause_reason": None},
        "metrics": {
            "initial_balance_usd": initial_balance,
            "cash_usd": cash,
            "open_cost_usd": round(open_cost, 2),
            "open_mtm_value_usd": round(open_cost + unrealized_pnl, 2),
            "realized_equity_usd": round(initial_balance + realized_pnl, 2),
            "mtm_equity_usd": round(initial_balance + realized_pnl + unrealized_pnl, 2),
            "realized_pnl_usd": round(realized_pnl, 2),
            "unrealized_pnl_usd": round(unrealized_pnl, 2),
            "open_positions_count": open_count,
        },
        "open_positions": open_positions or [],
        "closed_positions": closed_positions or [],
        "daily_stats": daily_stats or [],
        "details": {"trades_log": trades_log or []},
    }


def test_mtm_store_write_read_wal_indexes_and_90d_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "mtm_history.db"
    store = MtmHistoryStore(db_path=db_path, retention_days=90)

    # Verify WAL mode, table schema, and required indexes
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        cols = [r[1] for r in conn.execute("PRAGMA table_info(bot_mtm_snapshots);").fetchall()]
        for required_col in (
            "id",
            "ts_utc",
            "env",
            "bot_id",
            "execution_mode",
            "realized_pnl",
            "unrealized_mtm",
            "total_mtm_pnl",
            "equity_usd",
            "cash_usd",
            "open_cost_usd",
            "open_count",
        ):
            assert required_col in cols

        idx_names = {r[1] for r in conn.execute("PRAGMA index_list(bot_mtm_snapshots);").fetchall()}
        assert "idx_bot_mtm_env_bot_ts" in idx_names
        assert "idx_bot_mtm_env_ts" in idx_names
    finally:
        conn.close()

    now_ref = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)

    # Insert old (>90d) and recent (<=90d) snapshots
    old_snap = {
        "env": "live",
        "collected_at": "2026-09-10T10:00:00Z",  # 97 days old
        "bots": [_make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", realized_pnl=1.0, unrealized_pnl=-0.5)],
    }
    border_old_snap = {
        "env": "live",
        "collected_at": "2026-09-17T09:59:59Z",  # 90 days + 1s old
        "bots": [_make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", realized_pnl=2.0, unrealized_pnl=-0.5)],
    }
    recent_snap = {
        "env": "live",
        "collected_at": "2026-12-16T09:50:00Z",
        "bots": [_make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", realized_pnl=5.0, unrealized_pnl=-1.25)],
    }

    assert store.record_snapshot(old_snap) == 1
    assert store.record_snapshot(border_old_snap) == 1
    assert store.record_snapshot(recent_snap) == 1
    # Re-recording exact same timestamp updates in place without duplicating
    assert store.record_snapshot(recent_snap) == 1
    assert store.count_rows("live") == 3

    pruned = store.prune_older_than(days=90, now_utc=now_ref)
    assert pruned == 2
    assert store.count_rows("live") == 1

    series = store.get_bot_history("live", "live_poly_copy")
    assert len(series) == 1
    assert series[0] == {
        "ts_utc": "2026-12-16T09:50:00Z",
        "realized_pnl": 5.0,
        "unrealized_mtm": -1.25,
        "total_mtm_pnl": 3.75,
    }


def test_mtm_store_strict_env_and_micro_live_only_isolation(tmp_path: Path) -> None:
    store = MtmHistoryStore(db_path=tmp_path / "mtm_history.db")

    ts1 = "2026-12-16T07:00:00Z"
    ts2 = "2026-12-16T07:10:00Z"

    # Paper contour: 2 bots
    store.record_snapshot(
        {
            "env": "paper",
            "collected_at": ts1,
            "bots": [
                _make_bot(bot_id="poly_copy", env="paper", execution_mode="PAPER", initial_balance=2000, realized_pnl=100.0, unrealized_pnl=20.0),
                _make_bot(bot_id="poly_weather", env="paper", execution_mode="PAPER", initial_balance=2000, realized_pnl=50.0, unrealized_pnl=-5.0),
            ],
        }
    )

    # Hybrid Live contour: live_poly_copy is MICRO_LIVE, live_poly_weather is LIVE_DRY_RUN
    store.record_snapshot(
        {
            "env": "live",
            "collected_at": ts1,
            "bots": [
                _make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", initial_balance=200, realized_pnl=10.0, unrealized_pnl=-2.5),
                _make_bot(bot_id="live_poly_weather", env="live", execution_mode="LIVE_DRY_RUN", initial_balance=200, realized_pnl=80.0, unrealized_pnl=30.0),
            ],
        }
    )
    store.record_snapshot(
        {
            "env": "live",
            "collected_at": ts2,
            "bots": [
                _make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", initial_balance=200, realized_pnl=10.0, unrealized_pnl=-6.0),
                _make_bot(bot_id="live_poly_weather", env="live", execution_mode="LIVE_DRY_RUN", initial_balance=200, realized_pnl=95.0, unrealized_pnl=40.0),
            ],
        }
    )

    # Paper portfolio strictly isolates paper bots
    paper_port = store.get_portfolio_history("paper", scope="all")
    assert paper_port == [
        {"ts_utc": ts1, "realized_pnl": 150.0, "unrealized_mtm": 15.0, "total_mtm_pnl": 165.0}
    ]

    # Hybrid Live portfolio (micro_live_only) STRICTLY excludes LIVE_DRY_RUN live_poly_weather
    live_micro = store.get_portfolio_history("live", scope="micro_live_only")
    assert live_micro == [
        {"ts_utc": ts1, "realized_pnl": 10.0, "unrealized_mtm": -2.5, "total_mtm_pnl": 7.5},
        {"ts_utc": ts2, "realized_pnl": 10.0, "unrealized_mtm": -6.0, "total_mtm_pnl": 4.0},
    ]

    # Yet live_poly_weather gets its OWN full MTM series inside its own card
    weather_own = store.get_bot_history("live", "live_poly_weather")
    assert weather_own == [
        {"ts_utc": ts1, "realized_pnl": 80.0, "unrealized_mtm": 30.0, "total_mtm_pnl": 110.0},
        {"ts_utc": ts2, "realized_pnl": 95.0, "unrealized_mtm": 40.0, "total_mtm_pnl": 135.0},
    ]

    # If all Live bots are DRY-RUN (scope="all"), portfolio aggregates all Live bots
    live_all = store.get_portfolio_history("live", scope="all")
    assert live_all[0] == {"ts_utc": ts1, "realized_pnl": 90.0, "unrealized_mtm": 27.5, "total_mtm_pnl": 117.5}
    assert live_all[1] == {"ts_utc": ts2, "realized_pnl": 105.0, "unrealized_mtm": 34.0, "total_mtm_pnl": 139.0}


def test_honest_mtm_curve_null_before_first_snapshot_and_sharp_divergence_all_5_periods() -> None:
    """Before first_mtm_ts, blue MTM line MUST be None (zero linear smearing!).
    After first_mtm_ts, blue line MUST reflect exact recorded total_mtm_pnl including sharp drops.
    """
    # 2026-12-16 07:00:00Z == 14:00 Tomsk (UTC+7)
    collected_at = "2026-12-16T07:00:00Z"

    bot = _make_bot(
        bot_id="live_poly_copy",
        env="live",
        execution_mode="MICRO_LIVE",
        initial_balance=200.0,
        realized_pnl=10.0,
        unrealized_pnl=-4.5,
        open_cost=15.0,
        open_count=1,
        trades_log=[
            # 11:00 Tomsk (04:00Z): Closed winning trade +$10 BEFORE MTM recording began
            {"id": 1, "timestamp": "2026-12-16T03:00:00Z", "action": "BUY", "market_question": "BTC Up", "size_usd": 10.0, "fee_usd": 0.0, "pnl_usd": 0.0},
            {"id": 2, "timestamp": "2026-12-16T04:00:00Z", "action": "RESOLVE", "market_question": "BTC Up", "size_usd": 20.0, "fee_usd": 0.0, "pnl_usd": 10.0},
            # 11:30 Tomsk (04:30Z): Opened XRP trade (still open, currently -$4.50)
            {"id": 3, "timestamp": "2026-12-16T04:30:00Z", "action": "BUY", "market_question": "XRP Up", "size_usd": 15.0, "fee_usd": 0.0, "pnl_usd": 0.0},
        ],
        open_positions=[
            {"id": 10, "cost_usd": 15.0, "unrealized_pnl_usd": -4.5, "opened_at": "2026-12-16T04:30:00Z"}
        ],
        closed_positions=[
            {"id": 1, "entry_cost_usd": 10.0, "payout_usd": 20.0, "realized_pnl_usd": 10.0, "opened_at": "2026-12-16T03:00:00Z", "closed_at": "2026-12-16T04:00:00Z"}
        ],
    )

    # First real MTM snapshot begins at 12:30 Tomsk (05:30Z), with sharp divergence at 12:40 Tomsk
    first_mtm_ts = "2026-12-16T05:30:00Z"
    mtm_history = [
        {"ts_utc": "2026-12-16T05:30:00Z", "realized_pnl": 10.0, "unrealized_mtm": 3.5, "total_mtm_pnl": 13.5},
        {"ts_utc": "2026-12-16T05:40:00Z", "realized_pnl": 10.0, "unrealized_mtm": -7.25, "total_mtm_pnl": 2.75},
        {"ts_utc": "2026-12-16T05:50:00Z", "realized_pnl": 10.0, "unrealized_mtm": -2.0, "total_mtm_pnl": 8.0},
    ]

    for period in ("today", "24h", "all"):
        hist = build_bot_history(bot, collected_at, period=period, tz_name="Asia/Tomsk", mtm_history=mtm_history)
        series = hist["profit_series"]

        pre_pts = [p for p in series if p["timestamp_utc"] < first_mtm_ts]
        assert len(pre_pts) >= 2, f"Expected pre-MTM points in period={period}"
        # CRITICAL: zero artificial smearing before first_mtm_ts!
        assert all(p["mtm_pnl_usd"] is None for p in pre_pts)
        assert all(p["unrealized_mtm_usd"] is None for p in pre_pts)
        assert all(p["has_mtm_snapshot"] is False for p in pre_pts)

        # At 11:00 Tomsk (04:00Z), realized jumped to +10 while MTM stays strictly None
        close_pt = next(p for p in pre_pts if p["timestamp_utc"] == "2026-12-16T04:00:00Z")
        assert close_pt["realized_pnl_usd"] == 10.0
        assert close_pt["mtm_pnl_usd"] is None

        # After first_mtm_ts: exact recorded total_mtm_pnl including sharp drop from +13.50 to +2.75!
        by_ts = {p["timestamp_utc"]: p for p in series}
        assert by_ts["2026-12-16T05:30:00Z"]["mtm_pnl_usd"] == 13.5
        assert by_ts["2026-12-16T05:30:00Z"]["unrealized_mtm_usd"] == 3.5
        assert by_ts["2026-12-16T05:40:00Z"]["mtm_pnl_usd"] == 2.75
        assert by_ts["2026-12-16T05:40:00Z"]["unrealized_mtm_usd"] == -7.25
        assert by_ts["2026-12-16T05:40:00Z"]["realized_pnl_usd"] == 10.0
        assert by_ts["2026-12-16T05:50:00Z"]["mtm_pnl_usd"] == 8.0

        # Live 'Сейчас' point reflects current live MTM (10 - 4.5 = 5.5)
        assert series[-1]["label"] == "Сейчас"
        assert series[-1]["realized_pnl_usd"] == 10.0
        assert series[-1]["mtm_pnl_usd"] == 5.5
        assert series[-1]["unrealized_mtm_usd"] == -4.5
        assert series[-1]["has_mtm_snapshot"] is True

    # Multi-day 7d and 30d: days before recording have None, days with snapshots use last snapshot of day
    multi_day_mtm = [
        {"ts_utc": "2026-12-14T10:00:00Z", "realized_pnl": 0.0, "unrealized_mtm": 4.0, "total_mtm_pnl": 4.0},
        {"ts_utc": "2026-12-14T15:30:00Z", "realized_pnl": 0.0, "unrealized_mtm": -1.5, "total_mtm_pnl": -1.5},  # 22:30 Tomsk Dec 14 (last of day!)
        {"ts_utc": "2026-12-15T14:00:00Z", "realized_pnl": 0.0, "unrealized_mtm": 2.25, "total_mtm_pnl": 2.25},  # 21:00 Tomsk Dec 15
    ]
    for period, expected_len in (("7d", 7), ("30d", 30)):
        hist = build_bot_history(bot, collected_at, period=period, tz_name="Asia/Tomsk", mtm_history=multi_day_mtm)
        series = hist["profit_series"]
        assert len(series) == expected_len
        # Pre-recording days (Dec 10..Dec 13) have mtm_pnl_usd=None
        assert series[0]["mtm_pnl_usd"] is None
        assert series[0]["has_mtm_snapshot"] is False
        # Dec 14 uses LAST snapshot of Dec 14 (-1.5), NOT earlier +4.0
        assert series[-3]["mtm_pnl_usd"] == -1.5
        assert series[-3]["unrealized_mtm_usd"] == -1.5
        # Dec 15 uses +2.25
        assert series[-2]["mtm_pnl_usd"] == 2.25
        # Today ('Сейчас') uses live +5.5
        assert series[-1]["label"] == "Сейчас"
        assert series[-1]["mtm_pnl_usd"] == 5.5
        assert series[-1]["unrealized_mtm_usd"] == -4.5


def test_lifespan_recorder_creates_db_and_snapshot_api_serves_scoped_mtm_history(tmp_path: Path) -> None:
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "test-host",
                "collector_remote_path": "/tmp/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [
                    {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "db_path": "/tmp/p.db", "container_name": "sim_poly_copy"},
                    {"id": "live_poly_copy", "env": "live", "name": "Копитрейдер [Live]", "module_type": "poly_copy", "db_path": "/tmp/lc.db", "container_name": "live_poly_copy"},
                    {"id": "live_poly_weather", "env": "live", "name": "Погода v2 [Live]", "module_type": "poly_weather", "db_path": "/tmp/lw.db", "container_name": "live_poly_weather"},
                ],
            }
        ),
        encoding="utf-8",
    )
    live_env_path = tmp_path / ".live_env"
    live_env_path.write_text(
        "COPY_EXECUTION_MODE=MICRO_LIVE\nCOPY_LIVE_DRY_RUN=false\nWEATHER_EXECUTION_MODE=LIVE_DRY_RUN\nWEATHER_LIVE_DRY_RUN=true\n",
        encoding="utf-8",
    )

    def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
        parsed = json.loads(stdin_payload or "{}")
        env_lbl = parsed.get("env", "paper")
        if env_lbl == "live":
            bots = [
                _make_bot(bot_id="live_poly_copy", env="live", execution_mode="MICRO_LIVE", initial_balance=200.0, realized_pnl=3.5, unrealized_pnl=-1.2),
                _make_bot(bot_id="live_poly_weather", env="live", execution_mode="LIVE_DRY_RUN", initial_balance=200.0, realized_pnl=40.0, unrealized_pnl=12.0),
            ]
        else:
            bots = [
                _make_bot(bot_id="poly_copy", env="paper", execution_mode="PAPER", initial_balance=2000.0, realized_pnl=120.0, unrealized_pnl=15.0),
            ]
        snap = {
            "schema_version": "1.0",
            "env": env_lbl,
            "live_execution_mode": "MICRO_LIVE" if env_lbl == "live" else "PAPER",
            "collected_at": "2026-12-16T07:20:00Z",
            "errors": [],
            "summary": {
                "initial_balance_usd": sum(b["metrics"]["initial_balance_usd"] for b in bots),
                "realized_equity_usd": sum(b["metrics"]["realized_equity_usd"] for b in bots),
                "mtm_equity_usd": sum(b["metrics"]["mtm_equity_usd"] for b in bots),
                "cash_usd": sum(b["metrics"]["cash_usd"] for b in bots),
                "open_cost_usd": sum(b["metrics"]["open_cost_usd"] for b in bots),
                "open_mtm_value_usd": sum(b["metrics"]["open_mtm_value_usd"] for b in bots),
                "utilization_pct": 5.0,
                "open_positions_count": len(bots),
                "realized_pnl_usd": sum(b["metrics"]["realized_pnl_usd"] for b in bots),
                "realized_pnl_pct": 0.0,
                "unrealized_pnl_usd": sum(b["metrics"]["unrealized_pnl_usd"] for b in bots),
                "unrealized_pnl_pct": 0.0,
                "win_potential": {"payout_usd": 0.0, "net_profit_usd": 0.0, "roi_pct": 0.0},
                "active_bots": len(bots),
                "total_bots": len(bots),
                "allocation": [],
                "vertex_ai": None,
            },
            "analytics": {"pnl_series": [], "daily_activity": []},
            "bots": bots,
            "open_positions": [],
            "events": [],
            "system": {"containers": [], "geoblock": {"blocked": False, "country": "LV"}},
        }
        return 0, json.dumps(snap), "", 5

    mtm_db = tmp_path / "mtm_history.db"
    mtm_store = MtmHistoryStore(db_path=mtm_db)
    reg = BotRegistry(reg_path)
    mgr = TelemetryManager(reg, ssh_runner=fake_runner, live_env_path=live_env_path, mtm_store=mtm_store)
    auth = AuthStore(db_path=tmp_path / "users.db", disable_demo=False)

    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        mtm_history_store=mtm_store,
        mtm_record_interval_seconds=300.0,
        enable_background_refresh=True,
        prod_mode=False,
        require_auth_all=False,
    )

    with TestClient(app) as client:
        # Wait up to 3s for startup background recorder to write initial live & paper slices
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if mtm_store.count_rows("live") >= 2 and mtm_store.count_rows("paper") >= 1:
                break
            time.sleep(0.05)

        assert mtm_db.exists()
        assert mtm_store.count_rows("live") == 2
        assert mtm_store.count_rows("paper") == 1

        r_live = client.get("/api/snapshot?env=live")
        assert r_live.status_code == 200
        live_body = r_live.json()
        assert live_body["summary"]["scope"] == "micro_live_only"
        # Portfolio mtm_history strictly excludes LIVE_DRY_RUN live_poly_weather (+52.0)
        assert live_body["analytics"]["mtm_history"] == [
            {"ts_utc": "2026-12-16T07:20:00Z", "realized_pnl": 3.5, "unrealized_mtm": -1.2, "total_mtm_pnl": 2.3}
        ]
        # Per-bot mtm_history includes live_poly_weather's own series inside its card
        bots_by_id = {b["id"]: b for b in live_body["bots"]}
        assert bots_by_id["live_poly_copy"]["analytics"]["mtm_history"] == [
            {"ts_utc": "2026-12-16T07:20:00Z", "realized_pnl": 3.5, "unrealized_mtm": -1.2, "total_mtm_pnl": 2.3}
        ]
        assert bots_by_id["live_poly_weather"]["analytics"]["mtm_history"] == [
            {"ts_utc": "2026-12-16T07:20:00Z", "realized_pnl": 40.0, "unrealized_mtm": 12.0, "total_mtm_pnl": 52.0}
        ]

        r_paper = client.get("/api/snapshot?env=paper")
        assert r_paper.status_code == 200
        paper_body = r_paper.json()
        assert paper_body["analytics"]["mtm_history"] == [
            {"ts_utc": "2026-12-16T07:20:00Z", "realized_pnl": 120.0, "unrealized_mtm": 15.0, "total_mtm_pnl": 135.0}
        ]

        # Portfolio history endpoint works across all 5 periods and excludes LIVE_DRY_RUN
        for period in ("today", "24h", "7d", "30d", "all"):
            rp = client.get(f"/api/portfolio/history?env=live&period={period}")
            assert rp.status_code == 200
            h = rp.json()["history"]
            assert h["summary"]["current_mtm_pnl_usd"] == 2.3
            assert h["profit_series"][-1]["label"] == "Сейчас"
            assert h["profit_series"][-1]["mtm_pnl_usd"] == 2.3
