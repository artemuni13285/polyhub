"""Unit tests for DASHBOARD_HIDDEN_BOTS filtering (Paper & Live), MTM scoping, AI facts, and recent_closed feed."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
for _p in (str(DASHBOARD_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_analyst import PortfolioAnalyst, build_facts_from_snapshot  # noqa: E402
from ai_analyst.vertex_client import VertexReply  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.assistant import AssistantService  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.mtm_history import MtmHistoryStore  # noqa: E402
from backend.registry import BotRegistry, is_bot_hidden, parse_hidden_bots  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402
from backend.wallet import WalletStore, read_live_bot_modes  # noqa: E402
from collector import hub_collector  # noqa: E402


def _create_bot_db(
    db_path: Path,
    *,
    bot_id: str,
    initial_balance: float,
    cash_usd: float,
    open_positions: list[dict[str, Any]] | None = None,
    closed_positions: list[dict[str, Any]] | None = None,
    log_rows: list[dict[str, Any]] | None = None,
    module_type: str = "poly_copy",
) -> None:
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
            CREATE TABLE bot_meta (
                bot_id TEXT,
                meta_key TEXT,
                meta_value TEXT
            );
            CREATE TABLE tracked_wallets (
                address TEXT PRIMARY KEY,
                label TEXT,
                is_active INTEGER,
                last_processed_ts INTEGER
            );
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT,
                condition_id TEXT,
                market_question TEXT,
                question TEXT,
                city TEXT,
                station_icao TEXT,
                target_date TEXT,
                horizon_days INTEGER,
                bucket_label TEXT,
                asset TEXT,
                market_type TEXT,
                strike_label TEXT,
                sport TEXT,
                league TEXT,
                match_title TEXT,
                start_time_utc TEXT,
                outcome TEXT,
                side TEXT,
                token_id TEXT,
                shares REAL,
                avg_entry_price REAL,
                entry_vwap REAL,
                cost_usd REAL,
                fee_usd REAL,
                exit_price REAL,
                payout_usd REAL,
                pnl_usd REAL,
                source_wallet TEXT,
                status TEXT,
                end_date TEXT,
                opened_at TEXT,
                closed_at TEXT
            );
            CREATE TABLE trades_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT,
                timestamp TEXT,
                action TEXT,
                token_id TEXT,
                market_question TEXT,
                question TEXT,
                city TEXT,
                bucket_label TEXT,
                outcome TEXT,
                side TEXT,
                source_wallet TEXT,
                size_usd REAL,
                shares REAL,
                fee_usd REAL,
                pnl_usd REAL,
                market_vwap REAL,
                sim_price REAL,
                whale_price REAL,
                slippage_pct REAL,
                note TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO bots_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (bot_id, initial_balance, cash_usd, initial_balance, initial_balance, 1, None, "2026-12-17T14:00:00Z"),
        )
        if module_type == "poly_copy":
            conn.execute(
                "INSERT INTO tracked_wallets VALUES (?, ?, ?, ?)",
                ("0xwhale1", "AlphaWhale", 1, 1765980000),
            )
        for p in (open_positions or []) + (closed_positions or []):
            conn.execute(
                """
                INSERT INTO positions (
                    bot_id, condition_id, market_question, question, city, bucket_label,
                    asset, strike_label, sport, league, match_title, start_time_utc,
                    outcome, side, token_id, shares, avg_entry_price, entry_vwap,
                    cost_usd, fee_usd, exit_price, payout_usd, pnl_usd, source_wallet,
                    status, end_date, opened_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bot_id,
                    p.get("condition_id", "0xc"),
                    p.get("market_question", p.get("question", "Test Market")),
                    p.get("question", p.get("market_question", "Test Market")),
                    p.get("city"),
                    p.get("bucket_label"),
                    p.get("asset"),
                    p.get("strike_label"),
                    p.get("sport"),
                    p.get("league"),
                    p.get("match_title"),
                    p.get("start_time_utc"),
                    p.get("outcome", "YES"),
                    p.get("side", p.get("outcome", "YES")),
                    p.get("token_id", "tok_1"),
                    p.get("shares", 20.0),
                    p.get("entry_price", 0.5),
                    p.get("entry_price", 0.5),
                    p.get("cost_usd", 10.0),
                    p.get("fee_usd", 0.0),
                    p.get("exit_price"),
                    p.get("payout_usd"),
                    p.get("pnl_usd"),
                    p.get("source_wallet", "0xwhale1" if module_type == "poly_copy" else None),
                    p.get("status", "OPEN"),
                    p.get("end_date"),
                    p.get("opened_at", "2026-12-17T10:00:00Z"),
                    p.get("closed_at"),
                ),
            )
        for row in log_rows or []:
            conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, token_id, market_question, question,
                    city, bucket_label, outcome, side, source_wallet, size_usd,
                    shares, fee_usd, pnl_usd, market_vwap, sim_price, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bot_id,
                    row.get("timestamp", "2026-12-17T12:00:00Z"),
                    row.get("action", "RESOLVE"),
                    row.get("token_id", "tok_1"),
                    row.get("market_question", "Test Market"),
                    row.get("question", row.get("market_question", "Test Market")),
                    row.get("city"),
                    row.get("bucket_label"),
                    row.get("outcome", "YES"),
                    row.get("side", row.get("outcome", "YES")),
                    row.get("source_wallet"),
                    row.get("size_usd"),
                    row.get("shares"),
                    row.get("fee_usd", 0.0),
                    row.get("pnl_usd"),
                    row.get("market_vwap", 0.5),
                    row.get("sim_price", 0.5),
                    row.get("note", ""),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _build_registry_file(tmp_path: Path, bots: list[dict[str, Any]]) -> Path:
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "test-host",
                "collector_remote_path": "/tmp/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": bots,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return reg_path


def test_parse_and_match_hidden_bots_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_hidden_bots("") == frozenset()
    assert parse_hidden_bots("poly_weather, ") == frozenset({"poly_weather"})

    # Single token `poly_weather` hides both Paper and Live weather strategies
    hidden = parse_hidden_bots("poly_weather")
    assert is_bot_hidden({"id": "poly_weather", "module_type": "poly_weather"}, hidden) is True
    assert is_bot_hidden({"id": "live_poly_weather", "module_type": "poly_weather"}, hidden) is True
    assert is_bot_hidden("live_poly_weather", hidden) is True
    assert is_bot_hidden({"id": "poly_copy", "module_type": "poly_copy"}, hidden) is False
    assert is_bot_hidden({"id": "live_poly_copy", "module_type": "poly_copy"}, hidden) is False

    # Specific live id hides ONLY live_poly_weather, preserving Paper poly_weather
    only_live = parse_hidden_bots("live_poly_weather")
    assert is_bot_hidden({"id": "live_poly_weather", "module_type": "poly_weather"}, only_live) is True
    assert is_bot_hidden({"id": "poly_weather", "module_type": "poly_weather"}, only_live) is False

    # Env var toggle is reversible in one line
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "poly_weather")
    assert parse_hidden_bots() == frozenset({"poly_weather"})
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "")
    assert parse_hidden_bots() == frozenset()


def test_collector_hides_weather_recalculates_kpis_and_returns_recent_closed(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_copy.db"
    weather_db = tmp_path / "sim_weather.db"
    crypto_db = tmp_path / "sim_crypto.db"
    sport_db = tmp_path / "sim_sport.db"

    _create_bot_db(
        copy_db,
        bot_id="poly_copy",
        module_type="poly_copy",
        initial_balance=2000.0,
        cash_usd=1950.0,
        open_positions=[
            {
                "market_question": "Knicks vs Pacers",
                "outcome": "Knicks",
                "token_id": "tok_copy_open",
                "shares": 100.0,
                "entry_price": 0.60,
                "cost_usd": 60.0,
                "status": "OPEN",
                "end_date": "2026-12-18T02:00:00Z",
            }
        ],
        closed_positions=[
            {
                "market_question": "Lakers vs Heat",
                "outcome": "Over",
                "token_id": "tok_copy_cl1",
                "shares": 22.41,
                "entry_price": 0.4962,
                "cost_usd": 11.12,
                "status": "CLOSED",
                "opened_at": "2026-12-17T08:00:00Z",
                "closed_at": "2026-12-17T14:30:00Z",
            },
        ],
        log_rows=[
            {
                "timestamp": "2026-12-17T08:00:00Z",
                "action": "BUY",
                "token_id": "tok_copy_cl1",
                "market_question": "Lakers vs Heat",
                "outcome": "Over",
                "size_usd": 11.12,
                "shares": 22.41,
            },
            {
                "timestamp": "2026-12-17T14:30:00Z",
                "action": "RESOLVE",
                "token_id": "tok_copy_cl1",
                "market_question": "Lakers vs Heat",
                "outcome": "Over",
                "size_usd": 22.41,
                "shares": 22.41,
                "pnl_usd": 11.29,
            },
        ],
    )
    _create_bot_db(
        weather_db,
        bot_id="poly_weather",
        module_type="poly_weather",
        initial_balance=2000.0,
        cash_usd=2500.0,  # +$500 distortion if NOT hidden!
        open_positions=[
            {
                "city": "Chicago",
                "bucket_label": "42-43°F",
                "outcome": "NO",
                "token_id": "tok_w_open",
                "shares": 100.0,
                "entry_price": 0.50,
                "cost_usd": 50.0,
                "status": "OPEN",
            }
        ],
        closed_positions=[
            {
                "city": "London",
                "bucket_label": "10°C",
                "outcome": "YES",
                "token_id": "tok_w_cl",
                "shares": 200.0,
                "entry_price": 0.50,
                "cost_usd": 100.0,
                "status": "CLOSED",
                "opened_at": "2026-12-17T09:00:00Z",
                "closed_at": "2026-12-17T15:00:00Z",
            }
        ],
        log_rows=[
            {
                "timestamp": "2026-12-17T15:00:00Z",
                "action": "RESOLVE",
                "token_id": "tok_w_cl",
                "city": "London",
                "bucket_label": "10°C",
                "size_usd": 200.0,
                "pnl_usd": 100.0,
            }
        ],
    )
    _create_bot_db(
        crypto_db,
        bot_id="poly_crypto",
        module_type="poly_crypto",
        initial_balance=2000.0,
        cash_usd=1992.0,
        closed_positions=[
            {
                "question": "BTC above $105k on Dec 17?",
                "asset": "BTC",
                "strike_label": ">$105k",
                "outcome": "No",
                "token_id": "tok_cr_cl1",
                "shares": 16.0,
                "entry_price": 0.50,
                "cost_usd": 8.0,
                "status": "CLOSED",
                "opened_at": "2026-12-17T07:00:00Z",
                "closed_at": "2026-12-17T13:15:00Z",
            }
        ],
        log_rows=[
            {
                "timestamp": "2026-12-17T13:15:00Z",
                "action": "RESOLVE",
                "token_id": "tok_cr_cl1",
                "question": "BTC above $105k on Dec 17?",
                "outcome": "No",
                "size_usd": 0.0,
                "pnl_usd": -8.0,
            }
        ],
    )
    _create_bot_db(
        sport_db,
        bot_id="poly_sport",
        module_type="poly_sport",
        initial_balance=2000.0,
        cash_usd=2025.0,
    )

    bots_cfg = [
        {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": str(copy_db), "container_name": "sim_poly_copy", "enabled": True},
        {"id": "poly_weather", "env": "paper", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": str(weather_db), "container_name": "sim_poly_weather", "enabled": True},
        {"id": "poly_crypto", "env": "paper", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": str(crypto_db), "container_name": "sim_poly_crypto", "enabled": True},
        {"id": "poly_sport", "env": "paper", "name": "Спорт-Value", "module_type": "poly_sport", "accent_color": "#f59e0b", "db_path": str(sport_db), "container_name": "sim_poly_sport", "enabled": True},
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True, hidden_bots="poly_weather")
    bot_ids = [b["id"] for b in snap["bots"]]
    assert bot_ids == ["poly_copy", "poly_crypto", "poly_sport"]
    assert snap["summary"]["active_bots"] == 3
    assert snap["summary"]["total_bots"] == 3
    assert snap["summary"]["initial_balance_usd"] == 6000.0

    # Exact cent reconciliation against the 3 visible strategies (NO weather +$500 leak!)
    expected_mtm = round(sum(b["metrics"]["mtm_equity_usd"] for b in snap["bots"]), 2)
    assert snap["summary"]["mtm_equity_usd"] == expected_mtm
    assert snap["summary"]["mtm_equity_usd"] == 6027.0  # (1950+60) + 1992 + 2025 = 6027.00
    assert [seg["id"] for seg in snap["summary"]["allocation"]] == ["poly_copy", "poly_crypto", "poly_sport"]

    # Zero weather positions or events
    assert all(p["bot_id"] != "poly_weather" for p in snap["open_positions"])
    assert all(ev["bot_id"] != "poly_weather" for ev in snap["events"])

    # recent_closed contains ONLY visible bots, sorted newest-first
    recent = snap["recent_closed"]
    assert snap["summary"]["closed_positions_count"] == 2
    assert len(recent) == 2
    assert [r["bot_id"] for r in recent] == ["poly_copy", "poly_crypto"]
    assert recent[0]["realized_pnl_usd"] == 11.29
    assert recent[0]["payout_usd"] == 22.41
    assert recent[0]["close_status"] == "win"
    assert recent[1]["realized_pnl_usd"] == -8.0
    assert recent[1]["payout_usd"] == 0.0
    assert recent[1]["close_status"] == "loss"

    # Re-enabling Weather v2 via empty hidden_bots restores all 4 strategies without touching DBs
    snap_all = hub_collector.collect_snapshot(bots_cfg, no_network=True, hidden_bots="")
    assert [b["id"] for b in snap_all["bots"]] == ["poly_copy", "poly_weather", "poly_crypto", "poly_sport"]
    assert snap_all["summary"]["total_bots"] == 4
    assert snap_all["summary"]["initial_balance_usd"] == 8000.0


def test_api_mtm_wallet_and_assistant_exclude_hidden_weather_in_paper_and_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_HIDDEN_BOTS", "poly_weather")

    reg_path = _build_registry_file(
        tmp_path,
        [
            {"id": "poly_copy", "env": "paper", "name": "Копитрейдер", "module_type": "poly_copy", "accent_color": "#38bdf8", "db_path": "/tmp/pc.db", "container_name": "sim_poly_copy", "enabled": True},
            {"id": "poly_weather", "env": "paper", "name": "Погода v2", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": "/tmp/pw.db", "container_name": "sim_poly_weather", "enabled": True},
            {"id": "poly_crypto", "env": "paper", "name": "Крипто-опционы", "module_type": "poly_crypto", "accent_color": "#8b5cf6", "db_path": "/tmp/pcr.db", "container_name": "sim_poly_crypto", "enabled": True},
            {"id": "poly_sport", "env": "paper", "name": "Спорт-Value", "module_type": "poly_sport", "accent_color": "#f59e0b", "db_path": "/tmp/ps.db", "container_name": "sim_poly_sport", "enabled": True},
            {"id": "live_poly_copy", "env": "live", "name": "Копитрейдер [Live]", "module_type": "poly_copy", "accent_color": "#0ea5e9", "db_path": "/tmp/lc.db", "container_name": "live_poly_copy", "enabled": True},
            {"id": "live_poly_weather", "env": "live", "name": "Погода v2 [Live]", "module_type": "poly_weather", "accent_color": "#10b981", "db_path": "/tmp/lw.db", "container_name": "live_poly_weather", "enabled": True},
        ],
    )
    live_env = tmp_path / ".live.env"
    live_env.write_text(
        "COPY_EXECUTION_MODE=MICRO_LIVE\nCOPY_LIVE_DRY_RUN=false\n"
        "WEATHER_EXECUTION_MODE=LIVE_DRY_RUN\nWEATHER_LIVE_DRY_RUN=true\n",
        encoding="utf-8",
    )

    # Pre-seed MTM history DB with historical weather rows (must stay in DB, yet be excluded from portfolio MTM!)
    mtm_store = MtmHistoryStore(db_path=tmp_path / "mtm_history.db")
    mtm_store.record_snapshot(
        {
            "env": "paper",
            "collected_at": "2026-12-17T10:00:00Z",
            "bots": [
                {"id": "poly_copy", "execution_mode": "PAPER", "metrics": {"realized_pnl_usd": 100.0, "unrealized_pnl_usd": 10.0, "mtm_equity_usd": 2110.0}},
                {"id": "poly_weather", "execution_mode": "PAPER", "metrics": {"realized_pnl_usd": 999.0, "unrealized_pnl_usd": -50.0, "mtm_equity_usd": 2949.0}},
                {"id": "poly_crypto", "execution_mode": "PAPER", "metrics": {"realized_pnl_usd": -20.0, "unrealized_pnl_usd": 5.0, "mtm_equity_usd": 1985.0}},
                {"id": "poly_sport", "execution_mode": "PAPER", "metrics": {"realized_pnl_usd": 30.0, "unrealized_pnl_usd": 0.0, "mtm_equity_usd": 2030.0}},
            ],
        }
    )
    mtm_store.record_snapshot(
        {
            "env": "live",
            "collected_at": "2026-12-17T10:00:00Z",
            "bots": [
                {"id": "live_poly_copy", "execution_mode": "MICRO_LIVE", "metrics": {"realized_pnl_usd": 12.0, "unrealized_pnl_usd": -2.0, "mtm_equity_usd": 210.0}},
                {"id": "live_poly_weather", "execution_mode": "LIVE_DRY_RUN", "metrics": {"realized_pnl_usd": 77.0, "unrealized_pnl_usd": 15.0, "mtm_equity_usd": 292.0}},
            ],
        }
    )

    def _bot_fixture(bid: str, env: str, mtype: str, init_bal: float, cash: float, open_cost: float, unreal: float, closed: list[dict[str, Any]]) -> dict[str, Any]:
        real_eq = cash + open_cost
        mtm_eq = real_eq + unreal
        return {
            "id": bid,
            "env": env,
            "execution_mode": "MICRO_LIVE" if bid == "live_poly_copy" else ("LIVE_DRY_RUN" if env == "live" else "PAPER"),
            "name": bid,
            "module_type": mtype,
            "accent_color": "#0ea5e9",
            "state": {"is_active": True, "pause_reason": None},
            "metrics": {
                "initial_balance_usd": init_bal,
                "cash_usd": cash,
                "open_cost_usd": open_cost,
                "open_mtm_value_usd": open_cost + unreal,
                "realized_equity_usd": real_eq,
                "mtm_equity_usd": mtm_eq,
                "realized_pnl_usd": round(real_eq - init_bal, 2),
                "unrealized_pnl_usd": unreal,
                "open_positions_count": 1 if open_cost > 0 else 0,
                "win_potential": {"payout_usd": open_cost * 2, "net_profit_usd": open_cost, "roi_pct": 100.0},
            },
            "open_positions": [],
            "closed_positions": closed,
            "daily_stats": [],
            "analytics": {"pnl_series": [], "daily_activity": []},
            "details": {},
        }

    # Even if a runner somehow returns unfiltered weather bots, TelemetryManager must defensively strip them!
    def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
        parsed = json.loads(stdin_payload or "{}")
        env_lbl = parsed.get("env", "paper")
        assert parsed.get("hidden_bots") == ["poly_weather"]
        assert all(b["id"] not in ("poly_weather", "live_poly_weather") for b in parsed.get("bots", []))
        if env_lbl == "live":
            bots = [
                _bot_fixture(
                    "live_poly_copy",
                    "live",
                    "poly_copy",
                    200.0,
                    188.0,
                    24.0,
                    -2.0,
                    [
                        {
                            "id": 11,
                            "bot_id": "live_poly_copy",
                            "bot_name": "Копитрейдер [Live]",
                            "bot_color": "#0ea5e9",
                            "market_label": "NBA Live Trade",
                            "outcome": "Yes",
                            "entry_cost_usd": 10.0,
                            "cost_usd": 10.0,
                            "payout_usd": 22.0,
                            "realized_pnl_usd": 12.0,
                            "close_status": "win",
                            "closed_at": "2026-12-17T12:00:00Z",
                        }
                    ],
                ),
                # Intentionally inject hidden live_poly_weather to test defensive server filtering
                _bot_fixture("live_poly_weather", "live", "poly_weather", 200.0, 277.0, 0.0, 0.0, []),
            ]
            events = [
                {"id": "lc:1", "bot_id": "live_poly_copy", "action": "BUY", "timestamp": "2026-12-17T11:00:00Z"},
                {"id": "lw:1", "bot_id": "live_poly_weather", "action": "SKIP_EDGE", "timestamp": "2026-12-17T11:05:00Z"},
            ]
        else:
            bots = [
                _bot_fixture("poly_copy", "paper", "poly_copy", 2000.0, 2100.0, 0.0, 10.0, []),
                _bot_fixture("poly_weather", "paper", "poly_weather", 2000.0, 2999.0, 0.0, -50.0, []),
                _bot_fixture("poly_crypto", "paper", "poly_crypto", 2000.0, 1980.0, 0.0, 5.0, []),
                _bot_fixture("poly_sport", "paper", "poly_sport", 2000.0, 2030.0, 0.0, 0.0, []),
            ]
            events = [
                {"id": "pc:1", "bot_id": "poly_copy", "action": "BUY", "timestamp": "2026-12-17T11:00:00Z"},
                {"id": "pw:1", "bot_id": "poly_weather", "action": "BUY", "timestamp": "2026-12-17T11:05:00Z"},
            ]
        snap = {
            "schema_version": "1.0",
            "env": env_lbl,
            "collected_at": "2026-12-17T14:00:00Z",
            "errors": [],
            "summary": {"initial_balance_usd": 9999.0, "active_bots": 99, "total_bots": 99, "allocation": []},
            "analytics": {"pnl_series": [], "daily_activity": []},
            "bots": bots,
            "open_positions": [],
            "events": events,
            "system": {"containers": [], "geoblock": {"blocked": False, "country": "LV"}},
        }
        return 0, json.dumps(snap), "", 5

    reg = BotRegistry(reg_path)
    mgr = TelemetryManager(reg, ssh_runner=fake_runner, live_env_path=live_env, mtm_store=mtm_store)
    auth = AuthStore(tmp_path / "users.db", disable_demo=False)
    wallet = WalletStore(db_path=auth.db_path, live_env_path=live_env)

    captured_facts: list[dict[str, Any]] = []

    async def fake_llm(system_instruction: str, messages: Sequence[dict[str, str]]) -> VertexReply:
        marker = "PORTFOLIO_FACTS_JSON:\n"
        if marker in system_instruction:
            captured_facts.append(json.loads(system_instruction.split(marker, 1)[1]))
        return VertexReply(text="OK", model="fake", tokens_in=10, tokens_out=5, latency_ms=10)

    svc = AssistantService(db_path=auth.db_path, analyst=PortfolioAnalyst(llm_transport=fake_llm))
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        wallet_store=wallet,
        assistant_service=svc,
        mtm_history_store=mtm_store,
        enable_background_refresh=False,
        prod_mode=False,
        require_auth_all=False,
    )

    with TestClient(app) as client:
        # 1. Paper snapshot & MTM history exclude poly_weather completely
        rp = client.get("/api/snapshot?env=paper")
        assert rp.status_code == 200
        sp = rp.json()
        assert [b["id"] for b in sp["bots"]] == ["poly_copy", "poly_crypto", "poly_sport"]
        assert sp["summary"]["active_bots"] == 3
        assert sp["summary"]["total_bots"] == 3
        assert sp["summary"]["initial_balance_usd"] == 6000.0
        # MTM history sum excludes poly_weather's +999/-50 rows! (100 - 20 + 30 = 110, unreal 10 + 5 = 15, total = 125)
        assert sp["analytics"]["mtm_history"] == [
            {"ts_utc": "2026-12-17T10:00:00Z", "realized_pnl": 110.0, "unrealized_mtm": 15.0, "total_mtm_pnl": 125.0}
        ]
        # Portfolio history endpoint ALSO excludes historical weather MTM rows
        rhp = client.get("/api/portfolio/history?env=paper&period=24h")
        assert rhp.status_code == 200
        hist_pts = rhp.json()["history"]["profit_series"]
        mtm_10 = next(pt for pt in hist_pts if pt["timestamp_utc"] == "2026-12-17T10:00:00Z")
        assert mtm_10["mtm_pnl_usd"] == 125.0
        # Historical rows remain safely in mtm_history.db (not deleted!)
        assert mtm_store.count_rows("paper") == 4

        # 2. Live snapshot excludes live_poly_weather, zero DRY-RUN count, recent_closed populated
        rl = client.get("/api/snapshot?env=live")
        assert rl.status_code == 200
        sl = rl.json()
        assert [b["id"] for b in sl["bots"]] == ["live_poly_copy"]
        assert sl["summary"]["active_bots"] == 1
        assert sl["summary"]["total_bots"] == 1
        assert sl["summary"]["excluded_dry_run_count"] == 0
        assert sl["live_execution_mode"] == "MICRO_LIVE"
        assert list(sl["live_bots"]["bots"].keys()) == ["live_poly_copy"]
        assert len(sl["recent_closed"]) == 1
        assert sl["recent_closed"][0]["market_label"] == "NBA Live Trade"
        assert sl["recent_closed"][0]["realized_pnl_usd"] == 12.0

        # 3. Direct API detail for hidden weather bots returns 404; events contain zero weather
        assert client.get("/api/bots/poly_weather?env=paper").status_code == 404
        assert client.get("/api/bots/live_poly_weather?env=live").status_code == 404
        assert all(ev["bot_id"] != "poly_weather" for ev in client.get("/api/events?env=paper").json()["events"])
        assert all(ev["bot_id"] != "live_poly_weather" for ev in client.get("/api/events?env=live").json()["events"])

        # 4. Wallet status live_bots excludes live_poly_weather
        live_modes = read_live_bot_modes(live_env)
        assert list(live_modes["bots"].keys()) == ["live_poly_copy"]

        # 5. AI Assistant facts strictly exclude weather in both Paper and Live
        assert client.post("/api/auth/demo").status_code == 200
        assert client.post("/api/assistant/chat?env=paper", json={"message": "Статус?"}).status_code == 200
        assert client.post("/api/assistant/chat?env=live", json={"message": "Live?"}).status_code == 200
        assert len(captured_facts) == 2
        paper_facts, live_facts = captured_facts[0], captured_facts[1]
        assert "weather_analytics" not in paper_facts
        assert [s["id"] for s in paper_facts["strategies"]] == ["poly_copy", "poly_crypto", "poly_sport"]
        assert paper_facts["portfolio"]["initial_deposit_usd"] == 6000.0
        assert "weather_analytics" not in live_facts
        assert [s["id"] for s in live_facts["strategies"]] == ["live_poly_copy"]
        assert live_facts["portfolio"]["initial_deposit_usd"] == 200.0

    # 6. Direct call to build_facts_from_snapshot with hidden_bots strips weather & recomputes totals
    unfiltered_snap = {
        "env": "paper",
        "summary": {"initial_balance_usd": 4000.0, "realized_pnl_usd": 500.0, "unrealized_pnl_usd": 0.0, "cash_usd": 4500.0, "open_cost_usd": 0.0},
        "bots": [
            {"id": "poly_copy", "module_type": "poly_copy", "name": "Копитрейдер", "state": {"is_active": True}, "metrics": {"initial_balance_usd": 2000.0, "cash_usd": 2100.0, "open_cost_usd": 0.0, "realized_pnl_usd": 100.0, "unrealized_pnl_usd": 0.0, "mtm_equity_usd": 2100.0, "open_positions_count": 0}, "open_positions": [], "closed_positions": [], "details": {}},
            {"id": "poly_weather", "module_type": "poly_weather", "name": "Погода v2", "state": {"is_active": True}, "metrics": {"initial_balance_usd": 2000.0, "cash_usd": 2400.0, "open_cost_usd": 0.0, "realized_pnl_usd": 400.0, "unrealized_pnl_usd": 0.0, "mtm_equity_usd": 2400.0, "open_positions_count": 0}, "open_positions": [], "closed_positions": [], "details": {}},
        ],
    }
    clean_facts = build_facts_from_snapshot(unfiltered_snap, hidden_bots="poly_weather")
    assert [s["id"] for s in clean_facts["strategies"]] == ["poly_copy"]
    assert "weather_analytics" not in clean_facts
    assert clean_facts["portfolio"]["initial_deposit_usd"] == 2000.0
    assert clean_facts["portfolio"]["realized_pnl_usd"] == 100.0


def test_collector_and_telemetry_expose_feed_price_and_payout_fields(tmp_path: Path, monkeypatch) -> None:
    """Backend snapshot guarantees current_price, entry_price, cost_usd, potential_payout_usd, shares in Paper & Live."""
    copy_db = tmp_path / "copy.db"
    _create_bot_db(
        copy_db,
        bot_id="poly_copy",
        initial_balance=2000.0,
        cash_usd=1980.0,
        open_positions=[
            {
                "id": 1,
                "market_question": "Pacers vs Knicks",
                "outcome": "Pacers",
                "token_id": "tok_live_mid",
                "shares": 20.2826,
                "entry_price": 0.46,
                "cost_usd": 9.33,
                "status": "OPEN",
            },
            {
                "id": 2,
                "market_question": "Nuggets vs Heat",
                "outcome": "Nuggets",
                "token_id": "tok_no_mid",
                "shares": 14.7143,
                "entry_price": 0.63,
                "cost_usd": 9.27,
                "status": "OPEN",
            },
        ],
        closed_positions=[
            {
                "id": 10,
                "market_question": "Lakers Over 220.5",
                "outcome": "Over",
                "token_id": "tok_closed_1",
                "shares": 22.6939,
                "entry_price": 0.49,
                "cost_usd": 11.12,
                "status": "CLOSED",
                "closed_at": "2026-12-17T14:30:00Z",
                "pnl_usd": 11.29,
                "payout_usd": 22.41,
            },
        ],
    )

    monkeypatch.setattr(hub_collector, "collect_system_metrics", lambda no_network=False: {"containers": []})
    monkeypatch.setattr(
        hub_collector,
        "fetch_clob_midpoints",
        lambda token_ids, no_network=False: {"tok_live_mid": 0.445},
    )

    bots_cfg = [
        {
            "id": "poly_copy",
            "name": "Копитрейдер",
            "module_type": "poly_copy",
            "container_name": "sim_poly_copy",
            "db_path": str(copy_db),
            "accent_color": "#38bdf8",
            "env": "paper",
        }
    ]
    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True, hidden_bots="poly_weather")
    open_by_tok = {p["token_id"]: p for p in snap["open_positions"]}

    # Live CLOB mid present => current_price = 0.445, entry_price = 0.46, exact potential_payout_usd = 20.28
    p_mid = open_by_tok["tok_live_mid"]
    assert p_mid["current_price"] == 0.445
    assert p_mid["entry_price"] == 0.46
    assert p_mid["cost_usd"] == 9.33
    assert p_mid["shares"] == 20.2826
    assert p_mid["potential_payout_usd"] == 20.28
    assert p_mid["win_potential"]["net_profit_usd"] == 10.95

    # CLOB mid missing => current_price is None (explicit fallback to entry_price on frontend)
    p_fb = open_by_tok["tok_no_mid"]
    assert p_fb["current_price"] is None
    assert p_fb["entry_price"] == 0.63
    assert p_fb["cost_usd"] == 9.27
    assert p_fb["shares"] == 14.7143
    assert p_fb["potential_payout_usd"] == 14.71

    # Closed item carries entry_price, cost_usd, shares, payout_usd, potential_payout_usd
    assert len(snap["recent_closed"]) == 1
    rc = snap["recent_closed"][0]
    assert rc["entry_price"] == 0.49
    assert rc["cost_usd"] == 11.12
    assert rc["shares"] == 22.6939
    assert rc["potential_payout_usd"] == 22.69

    # TelemetryManager defensive normalizer fills missing aliases on legacy/mock snapshots
    mock_snap = {
        "open_positions": [
            {
                "id": 99,
                "bot_id": "live_poly_copy",
                "entry_vwap": 0.47,
                "mtm_price": 0.505,
                "mtm_source": "clob_mid",
                "cost_usd": 7.55,
                "shares": 16.0638,
                "win_potential": {"payout_usd": 16.06, "net_profit_usd": 8.51, "roi_pct": 112.77},
            }
        ],
        "recent_closed": [
            {
                "id": 100,
                "bot_id": "live_poly_copy",
                "entry_vwap": 0.44,
                "cost_usd": 8.0,
                "shares": 18.1818,
                "exit_price": 0.0,
            }
        ],
        "bots": [],
    }
    TelemetryManager._ensure_feed_position_fields(mock_snap)
    assert mock_snap["open_positions"][0]["current_price"] == 0.505
    assert mock_snap["open_positions"][0]["entry_price"] == 0.47
    assert mock_snap["open_positions"][0]["potential_payout_usd"] == 16.06
    assert mock_snap["recent_closed"][0]["entry_price"] == 0.44
    assert mock_snap["recent_closed"][0]["current_price"] == 0.0
    assert mock_snap["recent_closed"][0]["potential_payout_usd"] == 18.18


def test_four_hidden_shelf_bots_leaves_three_paper_bots_with_exact_summary(tmp_path: Path) -> None:
    """Audit 2026-12-24 Step 1: hiding poly_weather,poly_bonds,poly_trackers,poly_crypto leaves strictly
    3 active Paper bots (poly_copy, poly_arb, poly_sport) whose Fact/MTM sum matches summary to $0.00."""
    hidden_csv = "poly_weather,poly_bonds,poly_trackers,poly_crypto"
    hidden = parse_hidden_bots(hidden_csv)
    assert hidden == frozenset({"poly_weather", "poly_bonds", "poly_trackers", "poly_crypto"})

    # Verify docker-compose.yml & .env.example defaults include all 4 SHELF bots
    compose_txt = (DASHBOARD_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    assert f"DASHBOARD_HIDDEN_BOTS=${{DASHBOARD_HIDDEN_BOTS:-{hidden_csv}}}" in compose_txt
    env_ex_txt = (DASHBOARD_DIR / ".env.example").read_text(encoding="utf-8")
    assert f"DASHBOARD_HIDDEN_BOTS={hidden_csv}" in env_ex_txt

    copy_db = tmp_path / "copy.db"
    weather_db = tmp_path / "weather.db"
    crypto_db = tmp_path / "crypto.db"
    sport_db = tmp_path / "sport.db"
    arb_db = tmp_path / "arb.db"
    bonds_db = tmp_path / "bonds.db"
    trackers_db = tmp_path / "trackers.db"

    _create_bot_db(
        copy_db,
        bot_id="poly_copy",
        module_type="poly_copy",
        initial_balance=2000.0,
        cash_usd=3016.81,
        open_positions=[
            {
                "market_question": "Al-Nasr vs Khor Fakkan",
                "outcome": "Khor Fakkan",
                "token_id": "tok_copy_1",
                "shares": 1518.30,
                "entry_price": 0.50,
                "cost_usd": 759.15,
                "status": "OPEN",
            }
        ],
    )
    _create_bot_db(weather_db, bot_id="poly_weather", module_type="poly_weather", initial_balance=2000.0, cash_usd=1753.16)
    _create_bot_db(crypto_db, bot_id="poly_crypto", module_type="poly_crypto", initial_balance=2000.0, cash_usd=2515.68)
    _create_bot_db(sport_db, bot_id="poly_sport", module_type="poly_sport", initial_balance=2000.0, cash_usd=2246.09)
    # Use real poly_arb SCHEMA_SQL so collect_poly_arb parses all arb tables & positions cleanly
    import importlib.util

    arb_db_spec = importlib.util.spec_from_file_location("poly_arb_db_mod", REPO_ROOT / "poly_arb" / "src" / "db.py")
    assert arb_db_spec is not None and arb_db_spec.loader is not None
    # Load SCHEMA_SQL directly from file text to avoid relative import issues
    arb_db_src = (REPO_ROOT / "poly_arb" / "src" / "db.py").read_text(encoding="utf-8")
    schema_start = arb_db_src.index('SCHEMA_SQL = """') + len('SCHEMA_SQL = """')
    schema_end = arb_db_src.index('"""', schema_start)
    arb_schema_sql = arb_db_src[schema_start:schema_end]
    with sqlite3.connect(str(arb_db)) as aconn:
        aconn.executescript(arb_schema_sql)
        aconn.execute(
            "INSERT INTO bots_state VALUES ('poly_arb', 2000.0, 1900.00, 2000.0, 1999.35, 1, NULL, '2026-12-24T10:00:00Z')"
        )
        aconn.execute(
            """
            INSERT INTO positions (
                bot_id, arb_group_id, arb_group_key, strategy_kind, leg_index, legs_total,
                event_slug, event_title, condition_id, question, outcome, side, token_id,
                end_date, shares, entry_vwap, effective_price, fee_rate, fee_exponent,
                model_prob, edge_at_entry, cost_usd, fee_usd, status, opened_at
            ) VALUES (
                'poly_arb', 'grp1', 'NEGRISK:millennium', 'NEGRISK_BASKET', 1, 5,
                'millennium', 'Millennium AI', '0xca', 'Millennium solutions = 2', '2', 'YES', 'tok_arb_1',
                '2026-12-31T23:59:00Z', 198.70, 0.50, 0.50, 0.01, 1.0,
                1.0, 0.028, 99.35, 0.98, 'OPEN', '2026-12-20T02:35:17Z'
            )
            """
        )
        aconn.commit()
    _create_bot_db(bonds_db, bot_id="poly_bonds", module_type="poly_bonds", initial_balance=2000.0, cash_usd=1462.73)
    _create_bot_db(trackers_db, bot_id="poly_trackers", module_type="poly_trackers", initial_balance=2000.0, cash_usd=1730.80)

    specs = [
        ("poly_copy", "Копитрейдер", "poly_copy", copy_db),
        ("poly_weather", "Погода v2", "poly_weather", weather_db),
        ("poly_crypto", "Крипто-опционы", "poly_crypto", crypto_db),
        ("poly_sport", "Спорт-Value", "poly_sport", sport_db),
        ("poly_arb", "Арбитраж", "poly_arb", arb_db),
        ("poly_bonds", "Пост-фактум", "poly_bonds", bonds_db),
        ("poly_trackers", "Трекеры", "poly_trackers", trackers_db),
    ]
    bots_cfg = [
        {
            "id": bid,
            "env": "paper",
            "name": name,
            "module_type": mtype,
            "accent_color": "#38bdf8",
            "db_path": str(dbp),
            "container_name": f"sim_{bid}",
            "enabled": True,
        }
        for bid, name, mtype, dbp in specs
    ]

    snap = hub_collector.collect_snapshot(bots_cfg, no_network=True, hidden_bots=hidden_csv)
    visible_ids = [b["id"] for b in snap["bots"]]
    assert visible_ids == ["poly_copy", "poly_sport", "poly_arb"]
    assert snap["summary"]["total_bots"] == 3
    assert snap["summary"]["active_bots"] == 3
    assert snap["summary"]["initial_balance_usd"] == 6000.0

    # Exact $0.00 match with sum of the 3 visible Paper DBs:
    # poly_copy (3016.81+759.15=3775.96) + poly_sport (2246.09) + poly_arb (1900.00+99.35=1999.35) = 8021.40
    expected_fact = round(3775.96 + 2246.09 + 1999.35, 2)
    assert snap["summary"]["realized_equity_usd"] == expected_fact
    assert snap["summary"]["mtm_equity_usd"] == round(sum(b["metrics"]["mtm_equity_usd"] for b in snap["bots"]), 2)
    assert set(seg["id"] for seg in snap["summary"]["allocation"]) == {"poly_copy", "poly_sport", "poly_arb"}
    assert all(p["bot_id"] in {"poly_copy", "poly_sport", "poly_arb"} for p in snap["open_positions"])

    # Live contour: live_poly_copy stays visible, live_poly_weather stays hidden
    assert is_bot_hidden({"id": "live_poly_copy", "module_type": "poly_copy"}, hidden) is False
    assert is_bot_hidden({"id": "live_poly_weather", "module_type": "poly_weather"}, hidden) is True

