from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
for _p in (str(DASHBOARD_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_analyst.facts import build_facts_from_snapshot  # noqa: E402
from ai_analyst.whale_rating import compute_whale_rating, enrich_and_rank_whales  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.bot_settings import BotSettingsManager  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def test_mandatory_7w3l_outranks_1w0l_with_comparable_pnl() -> None:
    """Mandatory case: 7W/3L whale with solid turnover & -0.04% slippage MUST rank strictly above 1W/0L lucky shot."""
    consistent_whale = {
        "address": "0x934a375567da25fb5b8989b870d62087fd4ca684",
        "label": "Richidd · Спорт/Кибер",
        "closed_markets": 10,
        "buys": 10,
        "wins": 7,
        "losses": 3,
        "closed_turnover_usd": 450.0,
        "realized_pnl_usd": 140.0,
        "avg_buy_slippage_pct": -0.04,
        "skip_slippage": 0,
    }
    lucky_shot_whale = {
        "address": "0x054964a95e2cb3fc2105a62a1edf3da44979c052",
        "label": "COMEONDUDE · Спорт",
        "closed_markets": 1,
        "buys": 2,
        "wins": 1,
        "losses": 0,
        "closed_turnover_usd": 120.0,
        "realized_pnl_usd": 143.33,
        "avg_buy_slippage_pct": 0.0,
        "skip_slippage": 0,
    }

    ranked = enrich_and_rank_whales([lucky_shot_whale, consistent_whale])
    assert ranked[0]["address"] == consistent_whale["address"]
    assert ranked[1]["address"] == lucky_shot_whale["address"]
    assert ranked[0]["rank"] == 1
    assert ranked[1]["rank"] == 2

    # Score separation must be decisive and tiers strictly transparent
    assert ranked[0]["whale_score"] > ranked[1]["whale_score"] + 15.0
    assert ranked[0]["adjusted_win_rate_pct"] > ranked[1]["adjusted_win_rate_pct"]
    assert ranked[0]["whale_tier"] == "top"
    assert ranked[1]["whale_tier"] == "low_sample"


def test_whale_score_tiers_slippage_penalty_and_live_12_ranking() -> None:
    # 1) High slippage degrades score and prevents 'top' tier
    clean_10 = compute_whale_rating(
        closed_markets=10,
        buys=12,
        wins=7,
        losses=3,
        closed_turnover_usd=480.0,
        realized_pnl_usd=95.0,
        avg_buy_slippage_pct=-0.04,
        skip_slippage=0,
    )
    slippy_10 = compute_whale_rating(
        closed_markets=10,
        buys=12,
        wins=7,
        losses=3,
        closed_turnover_usd=480.0,
        realized_pnl_usd=95.0,
        avg_buy_slippage_pct=3.1,
        skip_slippage=8,
    )
    assert clean_10["whale_tier"] == "top"
    assert slippy_10["whale_tier"] == "unstable"
    assert clean_10["whale_score"] > slippy_10["whale_score"] + 12.0
    assert slippy_10["score_breakdown"]["slippage"] < -8.0

    # 2) Negative PnL with >= 6 closed markets -> 'weak'
    losing_whale = compute_whale_rating(
        closed_markets=11,
        buys=18,
        wins=5,
        losses=6,
        closed_turnover_usd=680.0,
        realized_pnl_usd=-34.81,
        avg_buy_slippage_pct=0.93,
        skip_slippage=1,
    )
    assert losing_whale["whale_tier"] == "weak"
    assert losing_whale["whale_score"] < 45.0

    # 3) Zero-trade whale stays low_sample (never misclassified as top or weak)
    idle_whale = compute_whale_rating(
        closed_markets=0,
        buys=0,
        wins=0,
        losses=0,
        closed_turnover_usd=0.0,
        realized_pnl_usd=0.0,
        avg_buy_slippage_pct=None,
        skip_slippage=0,
    )
    assert idle_whale["whale_tier"] == "low_sample"
    assert idle_whale["roi_pct"] is None
    assert idle_whale["sample_weight"] == 0.0

    # 4) 15W/5L outranks 7W/3L which outranks 1W/0L
    elite = compute_whale_rating(
        closed_markets=20,
        buys=22,
        wins=15,
        losses=5,
        closed_turnover_usd=1000.0,
        realized_pnl_usd=320.0,
        avg_buy_slippage_pct=0.1,
        skip_slippage=1,
    )
    assert elite["whale_score"] > clean_10["whale_score"]
    assert elite["adjusted_win_rate_pct"] > clean_10["adjusted_win_rate_pct"]


def test_ai_facts_includes_whale_score_and_tiers() -> None:
    wallets = enrich_and_rank_whales(
        [
            {
                "address": "0x054964a95e2cb3fc2105a62a1edf3da44979c052",
                "label": "COMEONDUDE · Спорт",
                "is_active": True,
                "closed_markets": 1,
                "unique_markets": 1,
                "buys": 2,
                "wins": 1,
                "losses": 0,
                "closed_turnover_usd": 120.0,
                "realized_pnl_usd": 143.33,
                "unrealized_pnl_usd": 0.0,
                "open_positions_count": 0,
                "avg_buy_slippage_pct": 0.0,
                "skip_slippage": 0,
            },
            {
                "address": "0x934a375567da25fb5b8989b870d62087fd4ca684",
                "label": "Richidd · Спорт/Кибер",
                "is_active": True,
                "closed_markets": 8,
                "unique_markets": 8,
                "buys": 9,
                "wins": 7,
                "losses": 2,
                "closed_turnover_usd": 520.0,
                "realized_pnl_usd": 136.25,
                "unrealized_pnl_usd": 0.0,
                "open_positions_count": 0,
                "avg_buy_slippage_pct": -0.04,
                "skip_slippage": 0,
            },
        ]
    )
    snap = {
        "summary": {
            "initial_balance_usd": 2000.0,
            "cash_usd": 2279.58,
            "open_cost_usd": 0.0,
            "open_mtm_value_usd": 0.0,
            "realized_pnl_usd": 279.58,
            "unrealized_pnl_usd": 0.0,
        },
        "bots": [
            {
                "id": "poly_copy",
                "name": "Копитрейдер",
                "state": {"is_active": True, "pause_reason": None},
                "metrics": {
                    "initial_balance_usd": 2000.0,
                    "cash_usd": 2279.58,
                    "open_cost_usd": 0.0,
                    "open_mtm_value_usd": 0.0,
                    "realized_pnl_usd": 279.58,
                    "unrealized_pnl_usd": 0.0,
                    "mtm_equity_usd": 2279.58,
                    "open_positions_count": 0,
                },
                "open_positions": [],
                "closed_positions": [],
                "details": {"wallets": wallets},
            }
        ],
        "system": {},
    }
    facts = build_facts_from_snapshot(snap)
    top = facts["copy_whales"]["top_5"]
    assert len(top) == 2
    assert top[0]["label"].startswith("Richidd")
    assert top[0]["whale_tier"] == "top"
    assert top[0]["whale_score"] > top[1]["whale_score"]
    assert top[1]["whale_tier"] == "low_sample"
    assert "all_ranked" in facts["copy_whales"]


def test_whale_toggle_api_updates_config_and_sqlite_preserving_open_positions(
    tmp_path: Path,
) -> None:
    """End-to-end API test for POST /api/bots/poly_copy/whales/{address}/toggle."""
    sim_dir = tmp_path / "poly_copy"
    data_dir = sim_dir / "data"
    data_dir.mkdir(parents=True)

    whale_addr = "0x32bb3f0f842da76d3c3bba7d6d76376334733c1a"
    other_addr = "0x934a375567da25fb5b8989b870d62087fd4ca684"
    cfg_path = sim_dir / "config.json"
    db_path = data_dir / "sim_bots.db"

    cfg_path.write_text(
        json.dumps(
            {
                "bot_id": "poly_copy",
                "initial_balance_usd": 2000.0,
                "trade_size_usd": 40.0,
                "max_buys_per_market": 2,
                "max_usd_per_market": 80.0,
                "market_dedup_cooldown_sec": 90,
                "tracked_wallets": [
                    {"address": whale_addr, "label": "Limousin · Спорт", "category": "Спорт", "is_active": True},
                    {"address": other_addr, "label": "Richidd · Спорт/Кибер", "category": "Спорт/Кибер", "is_active": True},
                ],
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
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
        """
    )
    conn.execute(
        "INSERT INTO tracked_wallets VALUES (?, 'Limousin · Спорт', 1, 1700000000)",
        (whale_addr,),
    )
    conn.execute(
        "INSERT INTO tracked_wallets VALUES (?, 'Richidd · Спорт/Кибер', 1, 1700000000)",
        (other_addr,),
    )
    conn.execute(
        """
        INSERT INTO positions (bot_id, condition_id, market_question, token_id, outcome,
                               shares, avg_entry_price, cost_usd, source_wallet, status, opened_at)
        VALUES ('poly_copy', '0xcond1', 'Open match', 'tok1', 'Yes', 80.0, 0.5, 40.0, ?, 'OPEN', '2026-12-14T00:00:00Z')
        """,
        (whale_addr,),
    )
    conn.commit()
    conn.close()

    # Registry points to safe canonical server paths; mock runner redirects those paths to tmp_path!
    reg_file = tmp_path / "bots_registry.json"
    reg_file.write_text(
        json.dumps(
            {
                "ssh_host": "mock-server",
                "collector_remote_path": "/root/sim_bots/hub_collector.py",
                "refresh_interval_seconds": 60,
                "bots": [
                    {
                        "id": "poly_copy",
                        "name": "Копитрейдер",
                        "module_type": "poly_copy",
                        "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
                        "container_name": "sim_poly_copy",
                        "enabled": True,
                        "extra_files": {"config_path": "/root/sim_bots/poly_copy/config.json"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def _mock_runner(
        _host: str,
        remote_cmd: str,
        stdin_payload: str | None = None,
        timeout_sec: float = 20.0,
    ) -> tuple[int, str, str, int]:
        if "hub_collector.py" in remote_cmd:
            # Return minimal snapshot reflecting current tracked_wallets state from tmp DB
            c = sqlite3.connect(str(db_path))
            c.row_factory = sqlite3.Row
            rows = [dict(r) for r in c.execute("SELECT * FROM tracked_wallets").fetchall()]
            c.close()
            snap = {
                "schema_version": "1.0",
                "collected_at": "2026-12-14T08:00:00Z",
                "errors": [],
                "summary": {},
                "analytics": {"pnl_series": [], "daily_activity": []},
                "bots": [
                    {
                        "id": "poly_copy",
                        "module_type": "poly_copy",
                        "details": {
                            "wallets": [
                                {"address": r["address"], "label": r["label"], "is_active": bool(r["is_active"])}
                                for r in rows
                            ]
                        },
                    }
                ],
                "open_positions": [],
                "events": [],
                "system": {},
            }
            return 0, json.dumps(snap), "", 5

        # Execute the real remote python payload locally against tmp_path!
        req = json.loads(stdin_payload or "{}")
        req["config_path"] = str(cfg_path)
        req["db_path"] = str(db_path)
        # Extract the base64 snippet from `python3 -c '...'`
        start_q = remote_cmd.index("'") + 1
        end_q = remote_cmd.rindex("'")
        code = remote_cmd[start_q:end_q]
        proc = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(req),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout, proc.stderr, 10

    users_db = tmp_path / "users.db"
    registry = BotRegistry(reg_file)
    auth = AuthStore(db_path=users_db, disable_demo=False)
    telemetry = TelemetryManager(registry, ssh_runner=_mock_runner)
    settings_mgr = BotSettingsManager(registry=registry, db_path=users_db, ssh_runner=_mock_runner)

    app = create_app(
        registry=registry,
        telemetry=telemetry,
        auth_store=auth,
        bot_settings_mgr=settings_mgr,
        enable_background_refresh=False,
        prod_mode=False,
    )
    client = TestClient(app)

    # 1) Unauthenticated rejected
    r_unauth = client.post(
        f"/api/bots/poly_copy/whales/{whale_addr}/toggle",
        json={"is_active": False},
    )
    assert r_unauth.status_code == 401

    # Authenticate via demo
    assert client.post("/api/auth/demo").status_code == 200

    # 2) Invalid address rejected
    r_bad = client.post(
        "/api/bots/poly_copy/whales/not-an-address/toggle",
        json={"is_active": False},
    )
    assert r_bad.status_code == 400

    # 3) Unknown whale -> 404
    r_missing = client.post(
        "/api/bots/poly_copy/whales/0x1111111111111111111111111111111111111111/toggle",
        json={"is_active": False},
    )
    assert r_missing.status_code == 404

    # 4) Pause Limousin -> updates config.json + SQLite, leaves OPEN position intact!
    r_pause = client.post(
        f"/api/bots/poly_copy/whales/{whale_addr}/toggle",
        json={"is_active": False},
    )
    assert r_pause.status_code == 200
    body = r_pause.json()
    assert body["ok"] is True
    assert body["whale"]["is_active"] is False
    assert body["whale"]["prev_is_active"] is True
    assert body["whale"]["db_updated"] is True

    # Verify config.json backup created and updated
    backups = list(sim_dir.glob("config.json.bak.*"))
    assert len(backups) >= 1
    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    lim_cfg = next(w for w in updated_cfg["tracked_wallets"] if w["address"] == whale_addr)
    assert lim_cfg["is_active"] is False

    # Verify SQLite tracked_wallets paused AND OPEN position untouched
    c = sqlite3.connect(str(db_path))
    row_w = c.execute("SELECT is_active, last_processed_ts FROM tracked_wallets WHERE address=?", (whale_addr,)).fetchone()
    assert row_w[0] == 0
    open_pos_cnt = c.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN' AND source_wallet=?", (whale_addr,)).fetchone()[0]
    assert open_pos_cnt == 1
    c.close()

    # Verify snapshot returned already shows Limousin paused
    snap_wallets = body["snapshot"]["bots"][0]["details"]["wallets"]
    lim_snap = next(w for w in snap_wallets if w["address"] == whale_addr)
    assert lim_snap["is_active"] is False

    # 5) Re-enable Limousin -> sets is_active=1 AND bumps last_processed_ts forward (no historical backfill!)
    r_resume = client.post(
        f"/api/bots/poly_copy/whales/{whale_addr}/toggle",
        json={"is_active": True},
    )
    assert r_resume.status_code == 200
    assert r_resume.json()["whale"]["is_active"] is True
    c = sqlite3.connect(str(db_path))
    row_w2 = c.execute("SELECT is_active, last_processed_ts FROM tracked_wallets WHERE address=?", (whale_addr,)).fetchone()
    c.close()
    assert row_w2[0] == 1
    assert row_w2[1] > 1700000000
