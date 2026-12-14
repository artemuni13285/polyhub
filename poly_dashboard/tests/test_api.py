from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from backend.app import create_app  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.settlement import GammaSettlementCache  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def _sample_snapshot(is_active: bool = True) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "collected_at": "2026-12-12T07:10:00Z",
        "collect_duration_ms": 120,
        "clob_midpoints_fetched": 1,
        "clob_tokens_total": 1,
        "errors": [],
        "summary": {
            "initial_balance_usd": 2000.0,
            "realized_equity_usd": 2000.0,
            "mtm_equity_usd": 2050.0,
            "cash_usd": 1900.0,
            "open_cost_usd": 100.0,
            "open_mtm_value_usd": 150.0,
            "utilization_pct": 5.0,
            "open_positions_count": 1,
            "realized_pnl_usd": 0.0,
            "realized_pnl_pct": 0.0,
            "unrealized_pnl_usd": 50.0,
            "unrealized_pnl_pct": 50.0,
            "win_potential": {"payout_usd": 200.0, "net_profit_usd": 100.0, "roi_pct": 100.0},
            "active_bots": 1 if is_active else 0,
            "total_bots": 1,
            "allocation": [],
            "vertex_ai": None,
        },
        "analytics": {"pnl_series": [], "daily_activity": []},
        "bots": [
            {
                "id": "poly_copy",
                "name": "Копитрейдер",
                "subtitle": "Test",
                "strategy_type": "Copy Trading",
                "module_type": "poly_copy",
                "icon": "users",
                "accent_color": "#38bdf8",
                "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
                "db_size_bytes": 1024,
                "container_name": "sim_poly_copy",
                "container": {"name": "sim_poly_copy", "status": "Up 1h", "running": True},
                "state": {
                    "initial_balance_usd": 2000.0,
                    "cash_usd": 1900.0,
                    "peak_equity_usd": 2000.0,
                    "daily_start_equity_usd": 2000.0,
                    "is_active": is_active,
                    "pause_reason": None if is_active else "manual_dashboard",
                    "updated_at": "2026-12-12T07:10:00Z",
                },
                "metrics": {
                    "initial_balance_usd": 2000.0,
                    "cash_usd": 1900.0,
                    "open_positions_count": 1,
                    "open_cost_usd": 100.0,
                    "open_mtm_value_usd": 150.0,
                    "realized_equity_usd": 2000.0,
                    "mtm_equity_usd": 2050.0,
                    "realized_pnl_usd": 0.0,
                    "realized_pnl_pct": 0.0,
                    "unrealized_pnl_usd": 50.0,
                    "unrealized_pnl_pct": 50.0,
                    "win_potential": {"payout_usd": 200.0, "net_profit_usd": 100.0, "roi_pct": 100.0},
                },
                "sparkline": [],
                "action_counts": {"BUY": 1},
                "daily_stats": [],
                "open_positions": [],
                "closed_positions": [],
                "details": {"wallets": [], "trades_log": []},
            }
        ],
        "open_positions": [],
        "events": [
            {
                "id": "poly_copy:1",
                "bot_id": "poly_copy",
                "bot_name": "Копитрейдер",
                "bot_color": "#38bdf8",
                "timestamp": "2026-12-12T07:05:00Z",
                "action": "BUY",
                "title": "Spurs vs. Celtics",
                "subtitle": "Кит: COMEONDUDE",
                "side": "Celtics",
                "price": 0.45,
                "size_usd": 100.0,
                "pnl_usd": 0.0,
                "note": "filled",
            },
            {
                "id": "poly_weather:2",
                "bot_id": "poly_weather",
                "bot_name": "Погода v2",
                "bot_color": "#10b981",
                "timestamp": "2026-12-12T07:06:00Z",
                "action": "SKIP_SPREAD",
                "title": "Denver 34-35°F",
                "subtitle": "Сторона: NO",
                "side": "NO",
                "price": 0.47,
                "size_usd": 0.0,
                "pnl_usd": None,
                "note": "spread",
            },
        ],
        "system": {"containers": [], "geoblock": {"blocked": True, "ip": "1.2.3.4", "country": "DE", "region": "HE"}, "cpu": {}, "ram": {}, "disk": {}, "swap": {}},
    }


def test_api_endpoints_and_toggle(tmp_path: Path) -> None:
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "equicore-server",
                "collector_remote_path": "~/sim_bots/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [
                    {
                        "id": "poly_copy",
                        "name": "Копитрейдер",
                        "module_type": "poly_copy",
                        "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
                        "container_name": "sim_poly_copy",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    state_holder = {"active": True}

    def fake_ssh_runner(host: str, remote_cmd: str, stdin_payload: str | None = None, timeout_sec: float = 25.0):
        assert host == "equicore-server"
        if "--action pause" in remote_cmd:
            state_holder["active"] = False
            return 0, json.dumps({"ok": True, "bot_id": "poly_copy", "action": "pause", "is_active": False, "pause_reason": "manual_dashboard"}), "", 45
        if "--action resume" in remote_cmd:
            state_holder["active"] = True
            return 0, json.dumps({"ok": True, "bot_id": "poly_copy", "action": "resume", "is_active": True, "pause_reason": None}), "", 42
        return 0, json.dumps(_sample_snapshot(is_active=state_holder["active"])), "", 110

    reg = BotRegistry(reg_path)
    mgr = TelemetryManager(reg, ssh_runner=fake_ssh_runner)
    app = create_app(registry=reg, telemetry=mgr, enable_background_refresh=False)

    with TestClient(app) as client:
        r_snap = client.get("/api/snapshot")
        assert r_snap.status_code == 200
        body = r_snap.json()
        assert body["ssh"]["status"] == "connected"
        assert body["summary"]["mtm_equity_usd"] == 2050.0

        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["ok"] is True

        r_bot = client.get("/api/bots/poly_copy")
        assert r_bot.status_code == 200
        assert r_bot.json()["bot"]["state"]["is_active"] is True

        r_404 = client.get("/api/bots/does_not_exist")
        assert r_404.status_code == 404

        r_pause = client.post("/api/bots/poly_copy/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["toggle"]["is_active"] is False
        assert r_pause.json()["snapshot"]["bots"][0]["state"]["is_active"] is False

        r_resume = client.post("/api/bots/poly_copy/resume")
        assert r_resume.status_code == 200
        assert r_resume.json()["toggle"]["is_active"] is True

        r_events = client.get("/api/events?hide_skips=true")
        assert r_events.status_code == 200
        assert r_events.json()["total"] == 1
        assert r_events.json()["events"][0]["action"] == "BUY"

        r_reg = client.get("/api/registry")
        assert r_reg.status_code == 200
        assert r_reg.json()["template"]["id"] == "avito_radar"


def test_gamma_settlement_enrichment_and_caching(tmp_path: Path) -> None:
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "equicore-server",
                "collector_remote_path": "~/sim_bots/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [
                    {
                        "id": "poly_copy",
                        "name": "Копитрейдер",
                        "module_type": "poly_copy",
                        "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
                        "container_name": "sim_poly_copy",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    pos_past = {
        "id": 1,
        "bot_id": "poly_copy",
        "bot_name": "Копитрейдер",
        "bot_color": "#38bdf8",
        "condition_id": "0xpast_market",
        "market_label": "Spurs vs. Celtics",
        "market_question": "Spurs vs. Celtics",
        "token_id": "tok1",
        "outcome": "Celtics",
        "shares": 263.33,
        "entry_vwap": 0.45,
        "cost_usd": 120.0,
        "status": "OPEN",
        "opened_at": "2026-12-11T22:26:51Z",
        "closed_at": None,
        "win_potential": {"payout_usd": 263.33, "net_profit_usd": 143.33, "roi_pct": 119.44},
        "settlement": {"phase": "unknown", "source": "unknown", "market_end_utc": None},
        "outcome_hint": "in_play",
    }
    pos_missing = {
        "id": 2,
        "bot_id": "poly_copy",
        "bot_name": "Копитрейдер",
        "bot_color": "#38bdf8",
        "condition_id": "0xunknown_market",
        "market_label": "Mystery Event",
        "market_question": "Mystery Event",
        "token_id": "tok2",
        "outcome": "YES",
        "shares": 50.0,
        "entry_vwap": 0.50,
        "cost_usd": 25.0,
        "status": "OPEN",
        "opened_at": "2026-12-11T23:00:00Z",
        "closed_at": None,
        "win_potential": {"payout_usd": 50.0, "net_profit_usd": 25.0, "roi_pct": 100.0},
        "settlement": {"phase": "unknown", "source": "unknown", "market_end_utc": None},
        "outcome_hint": "in_play",
    }

    snap = _sample_snapshot(is_active=True)
    snap["open_positions"] = [dict(pos_past), dict(pos_missing)]
    snap["bots"][0]["open_positions"] = [dict(pos_past), dict(pos_missing)]

    gamma_calls = {"count": 0}

    async def fake_gamma_fetcher(cids: list[str]) -> dict[str, str | None]:
        gamma_calls["count"] += 1
        return {
            "0xpast_market": "2026-12-12T01:00:00Z",
            "0xunknown_market": None,
        }

    def fake_ssh_runner(host: str, remote_cmd: str, stdin_payload: str | None = None, timeout_sec: float = 25.0):
        return 0, json.dumps(snap), "", 80

    reg = BotRegistry(reg_path)
    cache = GammaSettlementCache(fetcher=fake_gamma_fetcher, positive_ttl_sec=2700)
    mgr = TelemetryManager(reg, ssh_runner=fake_ssh_runner, settlement_cache=cache)
    app = create_app(registry=reg, telemetry=mgr, enable_background_refresh=False)

    with TestClient(app) as client:
        r1 = client.get("/api/snapshot")
        assert r1.status_code == 200
        d1 = r1.json()
        assert gamma_calls["count"] == 1

        by_id = {p["id"]: p for p in d1["open_positions"]}
        assert by_id[1]["settlement"]["phase"] == "awaiting_oracle"
        assert by_id[1]["settlement"]["source"] == "gamma_api"
        assert by_id[1]["settlement"]["market_end_tomsk"] == "2026-12-12T08:00:00+07:00"
        assert by_id[1]["settlement"]["resolve_end_tomsk"] == "2026-12-12T10:00:00+07:00"
        assert by_id[2]["settlement"]["phase"] == "unknown"

        # Bot endpoint has the same enriched settlement and next_settlement
        r_bot = client.get("/api/bots/poly_copy")
        assert r_bot.status_code == 200
        bot_body = r_bot.json()["bot"]
        assert bot_body["next_settlement"]["label"] == "Spurs vs. Celtics"
        assert bot_body["next_settlement"]["phase"] == "awaiting_oracle"

        # Second snapshot call must hit in-memory TTL cache (no second Gamma call!)
        r2 = client.get("/api/snapshot")
        assert r2.status_code == 200
        assert gamma_calls["count"] == 1


def test_public_brand_icons_and_manifest_served_without_auth(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("POLYHUB_REQUIRE_AUTH", "1")
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "equicore-server",
                "collector_remote_path": "~/sim_bots/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [],
            }
        ),
        encoding="utf-8",
    )
    reg = BotRegistry(reg_path)
    mgr = TelemetryManager(reg, ssh_runner=lambda *a, **kw: (0, json.dumps(_sample_snapshot()), "", 10))
    app = create_app(registry=reg, telemetry=mgr, enable_background_refresh=False, require_auth_all=True)

    expected = [
        ("/favicon.ico", "image/x-icon"),
        ("/favicon-16x16.png", "image/png"),
        ("/favicon-32x32.png", "image/png"),
        ("/favicon-48x48.png", "image/png"),
        ("/logo-rounded-128.png", "image/png"),
        ("/logo-rounded-512.png", "image/png"),
        ("/apple-touch-icon.png", "image/png"),
        ("/icon-192.png", "image/png"),
        ("/icon-512.png", "image/png"),
        ("/manifest.webmanifest", "application/manifest+json"),
        ("/manifest.json", "application/manifest+json"),
    ]
    with TestClient(app) as client:
        # Protected API still requires auth
        assert client.get("/api/snapshot").status_code == 401
        for path, mime in expected:
            resp = client.get(path)
            assert resp.status_code == 200, f"{path} returned {resp.status_code}"
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            assert ctype == mime, f"{path} had content-type {ctype}, expected {mime}"
            assert len(resp.content) > 100
        # Verify manifest.json PWA structure
        m_json = client.get("/manifest.json").json()
        assert m_json["display"] == "standalone"
        assert m_json["start_url"] == "/"
        # Direct /m route serves SPA index.html
        m_route = client.get("/m")
        assert m_route.status_code == 200
        assert "text/html" in (m_route.headers.get("content-type") or "").lower()
        # HEAD must also succeed for curl -I checks
        head_ico = client.head("/favicon.ico")
        assert head_ico.status_code == 200
        assert "image/" in (head_ico.headers.get("content-type") or "")
        # Non-existent PNG must NOT silently fall back to index.html
        missing = client.get("/nonexistent-brand-icon.png")
        assert missing.status_code == 404

