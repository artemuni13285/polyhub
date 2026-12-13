from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Sequence

from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DASHBOARD_DIR.parent
for _p in (str(DASHBOARD_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_analyst import PortfolioAnalyst, build_facts_from_snapshot  # noqa: E402
from ai_analyst.vertex_client import VertexReply  # noqa: E402
from backend.app import create_app  # noqa: E402
from backend.assistant import AssistantRateLimiter, AssistantService  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def _sample_snapshot() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "collected_at": "2026-12-13T16:00:00Z",
        "summary": {
            "initial_balance_usd": 8000.0,
            "cash_usd": 6500.0,
            "open_cost_usd": 1989.34,
            "open_mtm_value_usd": 1852.06,
            "realized_pnl_usd": 489.34,
            "unrealized_pnl_usd": -137.28,
        },
        "bots": [
            {
                "id": "poly_copy",
                "name": "Копитрейдер",
                "state": {"is_active": True, "pause_reason": None},
                "metrics": {
                    "initial_balance_usd": 2000.0,
                    "cash_usd": 1400.0,
                    "open_cost_usd": 800.0,
                    "open_mtm_value_usd": 720.0,
                    "realized_pnl_usd": 200.0,
                    "unrealized_pnl_usd": -80.0,
                    "mtm_equity_usd": 2120.0,
                    "open_positions_count": 2,
                },
                "open_positions": [
                    {
                        "market_label": "Lakers vs Celtics",
                        "outcome": "Celtics",
                        "cost_usd": 400.0,
                        "mtm_value_usd": 320.0,
                        "unrealized_pnl_usd": -80.0,
                        "source_wallet_label": "COMEONDUDE",
                    }
                ],
                "closed_positions": [
                    {
                        "market_label": "Knicks vs Heat",
                        "outcome": "Knicks",
                        "entry_cost_usd": 100.0,
                        "payout_usd": 160.0,
                        "realized_pnl_usd": 60.0,
                        "close_status": "win",
                        "closed_at": "2026-12-13T14:00:00Z",
                        "source_wallet_label": "COMEONDUDE",
                    }
                ],
                "details": {
                    "wallets": [
                        {
                            "address": "0xabc",
                            "label": "COMEONDUDE",
                            "is_active": True,
                            "wins": 4,
                            "losses": 1,
                            "realized_pnl_usd": 200.0,
                            "unrealized_pnl_usd": -80.0,
                            "open_positions_count": 1,
                        }
                    ]
                },
            },
            {
                "id": "poly_sport",
                "name": "Спорт-Value",
                "state": {"is_active": True, "pause_reason": None},
                "metrics": {
                    "initial_balance_usd": 2000.0,
                    "cash_usd": 2000.0,
                    "open_cost_usd": 0.0,
                    "open_mtm_value_usd": 0.0,
                    "realized_pnl_usd": 0.0,
                    "unrealized_pnl_usd": 0.0,
                    "mtm_equity_usd": 2000.0,
                    "open_positions_count": 0,
                },
                "open_positions": [],
                "closed_positions": [],
                "details": {
                    "last_scan_summary": {
                        "mode": "active",
                        "provider_used": "pinnacle_guest",
                        "provider_status": "ok",
                        "sharp_events_count": 944,
                        "matched_events_count": 18,
                        "skip_counts": {"SKIP_EDGE": 28, "SKIP_LIQUIDITY": 8},
                    }
                },
            },
        ],
        "system": {
            "geoblock": {"blocked": False, "country": "LV", "via_proxy": True},
        },
    }


def test_facts_builder_exact_math_and_small_sample_flag() -> None:
    facts = build_facts_from_snapshot(_sample_snapshot())
    pf = facts["portfolio"]
    assert pf["initial_deposit_usd"] == 8000.0
    assert pf["current_mtm_equity_usd"] == 8352.06
    assert pf["realized_balance_excl_open_usd"] == 8489.34
    assert pf["realized_pnl_usd"] == 489.34
    assert pf["unrealized_pnl_usd"] == -137.28
    assert pf["total_pnl_usd"] == 352.06
    assert facts["min_sample_size_rule"] == 15

    # Small sample (<15 closed trades) MUST be flagged sample_sufficient=False
    whales = facts["copy_whales"]["top_5"]
    assert len(whales) == 1
    assert whales[0]["closed_trades"] == 5
    assert whales[0]["sample_sufficient"] is False
    assert facts["sport_analytics"]["feed_status"]["provider_used"] == "pinnacle_guest"
    assert facts["sport_analytics"]["skip_funnel"]["SKIP_EDGE"] == 28


def test_assistant_endpoints_auth_history_rate_limit_and_mock_vertex(tmp_path: Path) -> None:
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
    snap_json = json.dumps(_sample_snapshot(), ensure_ascii=False)
    mgr = TelemetryManager(reg, ssh_runner=lambda *a, **kw: (0, snap_json, "", 5))
    auth = AuthStore(tmp_path / "users.db")

    captured_prompts: list[str] = []

    async def fake_llm(system_instruction: str, messages: Sequence[dict[str, str]]) -> VertexReply:
        captured_prompts.append(system_instruction)
        last_q = messages[-1]["content"]
        return VertexReply(
            text=f"Текущий капитал **$8,352.06**. Ответ на: {last_q} (выборка мала, только наблюдать).",
            model="gemini-3-flash-preview",
            tokens_in=450,
            tokens_out=60,
            latency_ms=420,
        )

    analyst = PortfolioAnalyst(llm_transport=fake_llm)
    svc = AssistantService(
        db_path=auth.db_path,
        analyst=analyst,
        rate_limiter=AssistantRateLimiter(max_requests=2, window_seconds=60),
    )
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        assistant_service=svc,
        enable_background_refresh=False,
    )

    with TestClient(app) as client:
        # Must require auth (401 without session)
        assert client.get("/api/assistant/history").status_code == 401
        assert client.post("/api/assistant/chat", json={"message": "Итоги за 24ч"}).status_code == 401

        # Sign in
        assert client.post("/api/auth/demo").status_code == 200

        # Empty initial history + online status
        h0 = client.get("/api/assistant/history")
        assert h0.status_code == 200
        assert h0.json()["status"]["configured"] is True
        assert h0.json()["messages"] == []

        # Ask 1st question -> persisted & grounded in exact snapshot numbers
        r1 = client.post("/api/assistant/chat", json={"message": "Итоги за 24ч"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert "$8,352.06" in d1["reply"]["content"]
        assert len(d1["messages"]) == 2
        assert "PORTFOLIO_FACTS_JSON" in captured_prompts[0]
        assert "8352.06" in captured_prompts[0]

        # Ask 2nd question -> succeeds
        assert client.post("/api/assistant/chat", json={"message": "Где убытки?"}).status_code == 200

        # 3rd question inside 60s window hits rate-limit (429)
        r3 = client.post("/api/assistant/chat", json={"message": "Ещё вопрос"})
        assert r3.status_code == 429
        assert r3.json()["detail"] == "rate_limited"

        # Clear history works
        cl = client.delete("/api/assistant/history")
        assert cl.status_code == 200
        assert cl.json()["messages"] == []
