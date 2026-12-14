from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.bot_settings import (  # noqa: E402
    BotSettingsManager,
    extract_ui_settings,
    validate_settings_patch,
)
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


SAMPLE_WEATHER_CFG = {
    "initial_balance_usd": 2000.0,
    "max_position_usd": 60.0,
    "max_total_exposure_usd": 1200.0,
    "min_cash_reserve_usd": 800.0,
    "max_new_trades_per_cycle": 5,
    "min_net_edge": 0.08,
    "max_spread": 0.05,
    "kill_switch": {
        "max_daily_loss_pct": 0.20,
        "max_drawdown_pct": 0.25,
        "max_consecutive_api_errors": 5,
    },
}

SAMPLE_COPY_CFG = {
    "initial_balance_usd": 2000.0,
    "trade_size_usd": 60.0,
    "max_total_open_usd": 1400.0,
    "min_cash_reserve_usd": 600.0,
    "max_market_exposure_usd": 180.0,
    "max_buys_per_market": 2,
    "max_usd_per_market": 120.0,
    "market_dedup_cooldown_sec": 90,
    "max_days_to_resolution": 30,
    "max_slippage_pct": 4.0,
    "min_whale_trade_usd": 200.0,
    "max_open_positions_per_whale": 5,
    "daily_loss_limit_pct": 20.0,
    "max_drawdown_pct": 25.0,
}

SAMPLE_NEWS_CFG = {
    "initial_balance_usd": 2000.0,
    "max_days_to_resolution": 30,
    "execution": {
        "max_position_usd": 60.0,
        "max_total_exposure_usd": 1200.0,
        "min_cash_reserve_usd": 800.0,
        "catalyst_min_net_edge": 0.12,
        "confirmed_min_net_edge": 0.05,
    },
    "vertex": {
        "max_llm_calls_per_day": 200,
    },
}


def test_extract_ui_settings_all_three_bots() -> None:
    w_fields, w_vals = extract_ui_settings("poly_weather", SAMPLE_WEATHER_CFG)
    assert len(w_fields) == 8
    assert w_vals["max_position_usd"] == 60.0
    assert w_vals["min_net_edge_pct"] == 8.0
    assert w_vals["max_spread_pct"] == 5.0
    assert w_vals["max_new_trades_per_cycle"] == 5
    assert w_vals["kill_switch_daily_loss_pct"] == 20.0
    assert w_vals["kill_switch_max_drawdown_pct"] == 25.0

    c_fields, c_vals = extract_ui_settings("poly_copy", SAMPLE_COPY_CFG)
    assert len(c_fields) == 13
    assert c_vals["max_position_usd"] == 60.0
    assert c_vals["max_buys_per_market"] == 2
    assert c_vals["max_usd_per_market"] == 120.0
    assert c_vals["market_dedup_cooldown_sec"] == 90
    assert c_vals["max_total_exposure_usd"] == 1400.0
    assert c_vals["max_days_to_resolution"] == 30
    assert c_vals["min_whale_trade_usd"] == 200.0
    assert c_vals["max_open_positions_per_whale"] == 5
    assert c_vals["kill_switch_daily_loss_pct"] == 20.0
    assert c_vals["kill_switch_max_drawdown_pct"] == 25.0

    n_fields, n_vals = extract_ui_settings("poly_news", SAMPLE_NEWS_CFG)
    assert len(n_fields) == 7
    assert n_vals["max_position_usd"] == 60.0
    assert n_vals["catalyst_min_net_edge_pct"] == 12.0
    assert n_vals["confirmed_min_net_edge_pct"] == 5.0
    assert n_vals["max_llm_calls_per_day"] == 200


def test_validate_settings_patch_bounds_and_cross_rules() -> None:
    _, current_w = extract_ui_settings("poly_weather", SAMPLE_WEATHER_CFG)
    _, patch_map, changed = validate_settings_patch(
        "poly_weather",
        {"max_position_usd": 75, "min_net_edge_pct": 10.0},
        current_w,
    )
    assert patch_map["max_position_usd"] == 75.0
    assert patch_map["min_net_edge"] == pytest.approx(0.10)
    assert changed["max_position_usd"] == {"old": 60.0, "new": 75.0}
    assert changed["min_net_edge_pct"] == {"old": 8.0, "new": 10.0}

    # Unknown field rejected
    with pytest.raises(ValueError, match="unknown_setting"):
        validate_settings_patch("poly_weather", {"hack_field": 1}, current_w)

    # Out of range rejected
    with pytest.raises(ValueError, match="out_of_range"):
        validate_settings_patch("poly_weather", {"max_position_usd": 999}, current_w)

    # Non-integer for int field rejected
    with pytest.raises(ValueError, match="integer_required"):
        validate_settings_patch("poly_weather", {"max_new_trades_per_cycle": 3.5}, current_w)

    # Boolean rejected
    with pytest.raises(ValueError, match="invalid_number"):
        validate_settings_patch("poly_weather", {"max_position_usd": True}, current_w)

    # Cross-field rule: max_position_usd <= max_total_exposure_usd
    with pytest.raises(ValueError, match="max_position_exceeds_total_exposure"):
        validate_settings_patch(
            "poly_weather",
            {"max_position_usd": 200, "max_total_exposure_usd": 150},
            current_w,
        )

    # Cross-field rule for poly_copy: max_position_usd <= max_market_exposure_usd & max_usd_per_market
    _, current_c = extract_ui_settings("poly_copy", SAMPLE_COPY_CFG)
    with pytest.raises(ValueError, match="max_position_exceeds_market_exposure"):
        validate_settings_patch(
            "poly_copy",
            {"max_position_usd": 200, "max_market_exposure_usd": 100},
            current_c,
        )
    with pytest.raises(ValueError, match="max_position_exceeds_max_usd_per_market"):
        validate_settings_patch(
            "poly_copy",
            {"max_position_usd": 90, "max_usd_per_market": 80},
            current_c,
        )

    # Cross-field rule for poly_news: confirmed_min_net_edge_pct <= catalyst_min_net_edge_pct
    _, current_n = extract_ui_settings("poly_news", SAMPLE_NEWS_CFG)
    with pytest.raises(ValueError, match="confirmed_edge_exceeds_catalyst_edge"):
        validate_settings_patch(
            "poly_news",
            {"confirmed_min_net_edge_pct": 18.0, "catalyst_min_net_edge_pct": 10.0},
            current_n,
        )


def _make_mock_ssh_runner(store: dict[str, dict[str, Any]]):
    calls: list[dict[str, Any]] = []

    def runner(ssh_host: str, command: str, stdin_payload: str, timeout: float):
        req = json.loads(stdin_payload)
        calls.append({"ssh_host": ssh_host, "req": req})
        cfg_path = req["config_path"]
        cfg = store[cfg_path]
        if "updates" in req:
            # Apply dot-path updates onto copy
            updated = json.loads(json.dumps(cfg))
            for dotted, val in req["updates"].items():
                parts = dotted.split(".")
                cur = updated
                for p in parts[:-1]:
                    cur = cur.setdefault(p, {})
                cur[parts[-1]] = val
            store[cfg_path] = updated
            return (
                0,
                json.dumps(
                    {
                        "ok": True,
                        "config": updated,
                        "backup_path": f"{cfg_path}.bak.20261212_180000",
                        "restarted": bool(req.get("restart_container")),
                        "restart_message": "restarted" if req.get("restart_container") else "not_requested",
                    }
                ),
                "",
                0.05,
            )
        return 0, json.dumps({"ok": True, "config": cfg}), "", 0.03

    return runner, calls


def test_manager_read_cache_and_mocked_write_with_backup_and_audit(tmp_path: Path) -> None:
    registry = BotRegistry(DASHBOARD_DIR / "bots_registry.json")
    store = {
        "/root/sim_bots/poly_weather/config.json": json.loads(json.dumps(SAMPLE_WEATHER_CFG)),
    }
    runner, calls = _make_mock_ssh_runner(store)
    mgr = BotSettingsManager(
        registry=registry,
        db_path=tmp_path / "users.db",
        ssh_runner=runner,
        cache_ttl_sec=60.0,
    )

    first = asyncio.run(mgr.get_settings("poly_weather"))
    assert first["ok"] is True
    assert first["cached"] is False
    assert first["values"]["max_position_usd"] == 60.0
    assert len(calls) == 1

    # Second read comes from cache
    second = asyncio.run(mgr.get_settings("poly_weather"))
    assert second["cached"] is True
    assert len(calls) == 1

    # No-op write should NOT trigger remote write command
    noop = asyncio.run(
        mgr.update_settings(
            "poly_weather",
            values={"max_position_usd": 60.0},
            restart_container=False,
            user_id=1,
            user_label="Test User",
        )
    )
    assert noop["changed"] == {}
    assert noop["restarted"] is False
    assert noop["restart_message"] == "no_changes"
    # Only a live read happened (no write)
    assert len(calls) == 2
    assert "updates" not in calls[-1]["req"]

    # Real change writes config, creates backup, records audit, and respects restart_container=False
    saved = asyncio.run(
        mgr.update_settings(
            "poly_weather",
            values={"max_position_usd": 80.0, "min_net_edge_pct": 9.5},
            restart_container=False,
            user_id=7,
            user_label="Artem",
        )
    )
    assert saved["ok"] is True
    assert saved["values"]["max_position_usd"] == 80.0
    assert saved["values"]["min_net_edge_pct"] == 9.5
    assert saved["backup_path"].endswith(".bak.20261212_180000")
    assert saved["restarted"] is False
    assert len(saved["audit_log"]) == 1
    assert saved["audit_log"][0]["user_label"] == "Artem"
    assert saved["audit_log"][0]["changes"]["max_position_usd"] == {"old": 60.0, "new": 80.0}
    assert store["/root/sim_bots/poly_weather/config.json"]["min_net_edge"] == pytest.approx(0.095)


def test_api_endpoints_auth_and_validation(tmp_path: Path) -> None:
    registry = BotRegistry(DASHBOARD_DIR / "bots_registry.json")
    auth_store = AuthStore(db_path=tmp_path / "users.db")
    store = {
        "/root/sim_bots/poly_weather/config.json": json.loads(json.dumps(SAMPLE_WEATHER_CFG)),
        "/root/sim_bots/poly_news/config.json": json.loads(json.dumps(SAMPLE_NEWS_CFG)),
    }
    runner, _ = _make_mock_ssh_runner(store)
    settings_mgr = BotSettingsManager(
        registry=registry,
        db_path=tmp_path / "users.db",
        ssh_runner=runner,
    )
    telemetry = TelemetryManager(registry)
    app = create_app(
        telemetry=telemetry,
        registry=registry,
        auth_store=auth_store,
        bot_settings_mgr=settings_mgr,
        enable_background_refresh=False,
    )

    with TestClient(app) as client:
        # Unauthenticated rejected
        r_unauth = client.get("/api/bots/poly_weather/settings")
        assert r_unauth.status_code == 401

        # Sign in via demo endpoint
        assert client.post("/api/auth/demo").status_code == 200

        # GET settings works
        r_get = client.get("/api/bots/poly_news/settings")
        assert r_get.status_code == 200
        body = r_get.json()
        assert body["values"]["max_llm_calls_per_day"] == 200
        assert body["values"]["catalyst_min_net_edge_pct"] == 12.0

        # Out of bounds POST returns 400
        r_bad = client.post(
            "/api/bots/poly_news/settings",
            json={"values": {"max_days_to_resolution": 365}, "restart_container": False},
        )
        assert r_bad.status_code == 400

        # Valid POST updates config and logs audit
        r_ok = client.post(
            "/api/bots/poly_news/settings",
            json={"values": {"max_days_to_resolution": 21}, "restart_container": False},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["values"]["max_days_to_resolution"] == 21
        assert len(r_ok.json()["audit_log"]) == 1


def test_poly_crypto_settings_extract_validate_and_patch(tmp_path: Path) -> None:
    sample_crypto_cfg = {
        "bot_id": "poly_crypto",
        "initial_balance_usd": 2000.0,
        "max_trade_usd": 45.0,
        "min_edge": 0.07,
        "max_days_to_expiry": 14,
        "max_total_exposure_pct": 0.50,
        "max_exposure_per_asset_usd": {"BTC": 320.0, "ETH": 320.0, "SOL": 200.0},
        "kill_switch": {"max_daily_loss_pct": 0.20, "max_drawdown_pct": 0.25},
    }
    fields, vals = extract_ui_settings("poly_crypto", sample_crypto_cfg)
    assert len(fields) == 9
    assert vals["kill_switch_daily_loss_pct"] == 20.0
    assert vals["kill_switch_max_drawdown_pct"] == 25.0
    assert vals["max_trade_usd"] == 45.0
    assert vals["min_edge_pct"] == 7.0
    assert vals["max_days_to_expiry"] == 14
    assert vals["max_total_exposure_pct"] == 50.0
    assert vals["max_exposure_btc_usd"] == 320.0
    assert vals["max_exposure_sol_usd"] == 200.0

    # Cross-field check: max_trade_usd cannot exceed an asset cap
    with pytest.raises(ValueError, match="max_trade_exceeds_max_exposure_sol_usd"):
        validate_settings_patch(
            "poly_crypto",
            {"max_trade_usd": 120.0, "max_exposure_sol_usd": 100.0},
            vals,
        )

    # Valid nested patch updates max_exposure_per_asset_usd.SOL and min_edge
    registry = BotRegistry(DASHBOARD_DIR / "bots_registry.json")
    store = {"/root/sim_bots/poly_crypto/config.json": json.loads(json.dumps(sample_crypto_cfg))}
    runner, _ = _make_mock_ssh_runner(store)
    mgr = BotSettingsManager(registry=registry, db_path=tmp_path / "users.db", ssh_runner=runner)

    saved = asyncio.run(
        mgr.update_settings(
            "poly_crypto",
            values={"max_trade_usd": 50.0, "min_edge_pct": 8.5, "max_exposure_sol_usd": 240.0},
            restart_container=False,
            user_id=1,
            user_label="Demo",
        )
    )
    assert saved["ok"] is True
    assert saved["values"]["max_trade_usd"] == 50.0
    assert saved["values"]["min_edge_pct"] == 8.5
    assert saved["values"]["max_exposure_sol_usd"] == 240.0
    assert store["/root/sim_bots/poly_crypto/config.json"]["min_edge"] == pytest.approx(0.085)
    assert store["/root/sim_bots/poly_crypto/config.json"]["max_exposure_per_asset_usd"]["SOL"] == 240.0
    assert store["/root/sim_bots/poly_crypto/config.json"]["max_exposure_per_asset_usd"]["BTC"] == 320.0


def test_kill_switch_validation_and_poly_sport_settings() -> None:
    _, cur_w = extract_ui_settings("poly_weather", SAMPLE_WEATHER_CFG)
    _, patch_w, _ = validate_settings_patch(
        "poly_weather",
        {"kill_switch_daily_loss_pct": 18.0, "kill_switch_max_drawdown_pct": 28.0},
        cur_w,
    )
    assert patch_w["kill_switch.max_daily_loss_pct"] == pytest.approx(0.18)
    assert patch_w["kill_switch.max_drawdown_pct"] == pytest.approx(0.28)

    # daily loss cannot exceed max drawdown
    with pytest.raises(ValueError, match="daily_loss_exceeds_max_drawdown"):
        validate_settings_patch(
            "poly_weather",
            {"kill_switch_daily_loss_pct": 30.0, "kill_switch_max_drawdown_pct": 25.0},
            cur_w,
        )

    # poly_copy stores percentages unscaled (scale=1.0)
    _, cur_c = extract_ui_settings("poly_copy", SAMPLE_COPY_CFG)
    _, patch_c, _ = validate_settings_patch(
        "poly_copy",
        {"kill_switch_daily_loss_pct": 20.0, "kill_switch_max_drawdown_pct": 25.0},
        cur_c,
    )
    assert patch_c["daily_loss_limit_pct"] == pytest.approx(20.0)
    assert patch_c["max_drawdown_pct"] == pytest.approx(25.0)

    # poly_sport extraction & validation
    sample_sport = {
        "max_trade_usd": 45.0,
        "min_edge": 0.045,
        "max_spread": 0.04,
        "max_hours_to_start": 72,
        "max_total_exposure_pct": 0.50,
        "kill_switch": {"max_daily_loss_pct": 0.20, "max_drawdown_pct": 0.25},
    }
    sp_fields, sp_vals = extract_ui_settings("poly_sport", sample_sport)
    assert len(sp_fields) == 7
    assert sp_vals["min_edge_pct"] == 4.5
    assert sp_vals["max_hours_to_start"] == 72
    assert sp_vals["kill_switch_daily_loss_pct"] == 20.0
    assert sp_vals["kill_switch_max_drawdown_pct"] == 25.0
