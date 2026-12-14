"""Unit tests verifying strict env=paper vs env=live isolation in poly_dashboard API, collector, and ai_analyst."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DASH_ROOT = Path(__file__).resolve().parent.parent
for p in (str(REPO_ROOT), str(DASH_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from ai_analyst.facts import build_facts_from_snapshot

try:
    from backend.assistant import AssistantService
    from backend.auth import AuthStore
    from backend.registry import BotRegistry, normalize_env
    from backend.ssh_client import TelemetryManager
except ImportError:
    from poly_dashboard.backend.assistant import AssistantService
    from poly_dashboard.backend.auth import AuthStore
    from poly_dashboard.backend.registry import BotRegistry, normalize_env
    from poly_dashboard.backend.ssh_client import TelemetryManager


class _FakeReply:
    def __init__(self, answer: str) -> None:
        self.ok = True
        self.answer = answer
        self.model = "fake-gemini"
        self.latency_ms = 12
        self.error = ""


class _FakeAnalyst:
    def __init__(self) -> None:
        self.seen_facts: list[dict] = []
        self.status_info = {
            "configured": True,
            "status": "ready",
            "model": "fake-gemini",
            "location": "europe-west4",
            "detail": "ok",
        }

    async def ask(self, question: str, facts: dict, history=None, channel: str = "web"):
        self.seen_facts.append(facts)
        env = facts.get("env", "?")
        dep = facts.get("portfolio", {}).get("initial_deposit_usd", 0)
        return _FakeReply(f"[{env}] deposit=${dep}")

    async def aclose(self) -> None:
        pass


class TestEnvIsolation(unittest.TestCase):
    def _build_registry(self, td: Path) -> BotRegistry:
        reg_path = td / "bots_registry.json"
        reg_path.write_text(
            json.dumps(
                {
                    "ssh_host": "test-host",
                    "collector_remote_path": "/tmp/hub_collector.py",
                    "refresh_interval_seconds": 30,
                    "bots": [
                        {
                            "id": "poly_copy",
                            "env": "paper",
                            "name": "Копитрейдер",
                            "module_type": "poly_copy",
                            "db_path": "/tmp/sim_copy.db",
                            "container_name": "sim_poly_copy",
                            "enabled": True,
                        },
                        {
                            "id": "poly_weather",
                            "env": "paper",
                            "name": "Погода v2",
                            "module_type": "poly_weather",
                            "db_path": "/tmp/sim_weather.db",
                            "container_name": "sim_poly_weather",
                            "enabled": True,
                        },
                        {
                            "id": "poly_crypto",
                            "env": "paper",
                            "name": "Крипто",
                            "module_type": "poly_crypto",
                            "db_path": "/tmp/sim_crypto.db",
                            "container_name": "sim_poly_crypto",
                            "enabled": True,
                        },
                        {
                            "id": "poly_sport",
                            "env": "paper",
                            "name": "Спорт",
                            "module_type": "poly_sport",
                            "db_path": "/tmp/sim_sport.db",
                            "container_name": "sim_poly_sport",
                            "enabled": True,
                        },
                        {
                            "id": "live_poly_copy",
                            "env": "live",
                            "name": "Копитрейдер [Live]",
                            "module_type": "poly_copy",
                            "db_path": "/tmp/live_copy.db",
                            "container_name": "live_poly_copy",
                            "enabled": True,
                        },
                        {
                            "id": "live_poly_weather",
                            "env": "live",
                            "name": "Погода v2 [Live]",
                            "module_type": "poly_weather",
                            "db_path": "/tmp/live_weather.db",
                            "container_name": "live_poly_weather",
                            "enabled": True,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        return BotRegistry(reg_path)

    def test_registry_and_telemetry_strict_paper_vs_live_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = self._build_registry(Path(td))
            self.assertEqual(normalize_env("live"), "live")
            self.assertEqual(normalize_env("paper"), "paper")
            self.assertEqual(normalize_env("invalid"), "paper")

            paper_bots = [b["id"] for b in reg.get_bots(env="paper")]
            live_bots = [b["id"] for b in reg.get_bots(env="live")]
            self.assertEqual(paper_bots, ["poly_copy", "poly_weather", "poly_crypto", "poly_sport"])
            self.assertEqual(live_bots, ["live_poly_copy", "live_poly_weather"])

            # Fake collector runner builds isolated snapshot strictly from stdin registry bots
            def fake_runner(_host: str, _cmd: str, stdin_payload: str | None, _timeout: float):
                parsed_reg = json.loads(stdin_payload or "{}")
                bots_in = parsed_reg.get("bots", [])
                env_lbl = parsed_reg.get("env", "paper")
                dep_per_bot = 200.0 if env_lbl == "live" else 2000.0
                bots_out = [
                    {
                        "id": b["id"],
                        "env": env_lbl,
                        "execution_mode": "LIVE_DRY_RUN" if env_lbl == "live" else "PAPER",
                        "name": b["name"],
                        "module_type": b["module_type"],
                        "state": {"is_active": True, "pause_reason": None},
                        "metrics": {
                            "initial_balance_usd": dep_per_bot,
                            "cash_usd": dep_per_bot,
                            "open_cost_usd": 0.0,
                            "open_mtm_value_usd": 0.0,
                            "realized_pnl_usd": 0.0,
                            "unrealized_pnl_usd": 0.0,
                            "mtm_equity_usd": dep_per_bot,
                            "open_positions_count": 0,
                        },
                        "open_positions": [],
                        "closed_positions": [],
                        "details": {"wallets": []} if b["module_type"] == "poly_copy" else {},
                    }
                    for b in bots_in
                ]
                tot = dep_per_bot * len(bots_out)
                snap = {
                    "schema_version": "1.0",
                    "env": env_lbl,
                    "live_execution_mode": "LIVE_DRY_RUN" if env_lbl == "live" else "PAPER",
                    "collected_at": "2026-12-14T10:00:00Z",
                    "errors": [],
                    "summary": {
                        "initial_balance_usd": tot,
                        "realized_equity_usd": tot,
                        "mtm_equity_usd": tot,
                        "cash_usd": tot,
                        "open_cost_usd": 0.0,
                        "open_mtm_value_usd": 0.0,
                        "utilization_pct": 0.0,
                        "open_positions_count": 0,
                        "realized_pnl_usd": 0.0,
                        "realized_pnl_pct": 0.0,
                        "unrealized_pnl_usd": 0.0,
                        "unrealized_pnl_pct": 0.0,
                        "win_potential": {"payout_usd": 0.0, "net_profit_usd": 0.0, "roi_pct": 0.0},
                        "active_bots": len(bots_out),
                        "total_bots": len(bots_out),
                        "allocation": [],
                        "vertex_ai": None,
                    },
                    "analytics": {"pnl_series": [], "daily_activity": []},
                    "bots": bots_out,
                    "open_positions": [],
                    "events": [{"id": f"ev_{env_lbl}", "bot_id": bots_out[0]["id"], "action": "BUY"}],
                    "system": {"containers": [], "geoblock": {"blocked": False, "country": "LV"}},
                }
                return 0, json.dumps(snap), "", 5

            mgr = TelemetryManager(reg, ssh_runner=fake_runner)
            snap_paper = asyncio.run(mgr.get_snapshot(env="paper"))
            snap_live = asyncio.run(mgr.get_snapshot(env="live"))

            self.assertEqual(snap_paper["env"], "paper")
            self.assertEqual(snap_paper["summary"]["initial_balance_usd"], 8000.0)
            self.assertEqual([b["id"] for b in snap_paper["bots"]], paper_bots)

            self.assertEqual(snap_live["env"], "live")
            self.assertEqual(snap_live["live_execution_mode"], "LIVE_DRY_RUN")
            self.assertEqual(snap_live["summary"]["initial_balance_usd"], 400.0)
            self.assertEqual([b["id"] for b in snap_live["bots"]], live_bots)

            # Verify AI Analyst facts & chat history strict env isolation
            db_path = Path(td) / "users.db"
            auth = AuthStore(db_path=db_path, disable_demo=False)
            demo = auth.get_demo_user()
            fake_analyst = _FakeAnalyst()
            svc = AssistantService(db_path=db_path, analyst=fake_analyst)

            res_paper = asyncio.run(svc.chat(demo["id"], "Paper check?", snap_paper, env="paper"))
            res_live = asyncio.run(svc.chat(demo["id"], "Live check?", snap_live, env="live"))

            self.assertIn("[paper] deposit=$8000.0", res_paper["reply"]["content"])
            self.assertIn("[live] deposit=$400.0", res_live["reply"]["content"])

            hist_paper = svc.get_history(demo["id"], env="paper")["messages"]
            hist_live = svc.get_history(demo["id"], env="live")["messages"]
            self.assertEqual(len(hist_paper), 2)
            self.assertEqual(len(hist_live), 2)
            self.assertTrue(all(m["env"] == "paper" for m in hist_paper))
            self.assertTrue(all(m["env"] == "live" for m in hist_live))

            # Verify facts built for Live contain zero Paper bots
            facts_live = build_facts_from_snapshot(snap_live)
            self.assertEqual(facts_live["env"], "live")
            self.assertEqual(facts_live["portfolio"]["mode"], "LIVE_DRY_RUN")
            self.assertEqual(facts_live["portfolio"]["initial_deposit_usd"], 400.0)
            self.assertEqual([s["id"] for s in facts_live["strategies"]], ["live_poly_copy", "live_poly_weather"])

            # Verify FastAPI endpoints strictly isolate env=paper vs env=live (when fastapi is installed)
            try:
                from fastapi.testclient import TestClient
                try:
                    from backend.app import create_app
                except ImportError:
                    from poly_dashboard.backend.app import create_app
            except ImportError:
                return

            app = create_app(
                registry=reg,
                telemetry=mgr,
                auth_store=auth,
                assistant_service=svc,
                enable_background_refresh=False,
                prod_mode=False,
                require_auth_all=False,
            )
            client = TestClient(app)
            r_p = client.get("/api/snapshot?env=paper")
            self.assertEqual(r_p.status_code, 200)
            self.assertEqual([b["id"] for b in r_p.json()["bots"]], paper_bots)

            r_l = client.get("/api/snapshot?env=live")
            self.assertEqual(r_l.status_code, 200)
            self.assertEqual([b["id"] for b in r_l.json()["bots"]], live_bots)
            self.assertEqual(r_l.json()["live_execution_mode"], "LIVE_DRY_RUN")

            # Cross-env bot detail request must 404
            r_cross = client.get("/api/bots/live_poly_copy?env=paper")
            self.assertEqual(r_cross.status_code, 404)

            r_ok_live = client.get("/api/bots/live_poly_copy?env=live")
            self.assertEqual(r_ok_live.status_code, 200)
            self.assertEqual(r_ok_live.json()["bot"]["id"], "live_poly_copy")

            # Events strictly isolated
            ev_live = client.get("/api/events?env=live")
            self.assertEqual(ev_live.status_code, 200)
            self.assertTrue(all(e["bot_id"] in live_bots for e in ev_live.json()["events"]))

            # Auth + assistant chat env isolation
            login = client.post("/api/auth/demo")
            self.assertEqual(login.status_code, 200)
            chat_live = client.post("/api/assistant/chat?env=live", json={"message": "Live status?"})
            self.assertEqual(chat_live.status_code, 200)
            self.assertIn("[live] deposit=$400.0", chat_live.json()["reply"]["content"])


if __name__ == "__main__":
    unittest.main()
