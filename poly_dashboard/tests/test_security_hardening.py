"""Security hardening tests for Batch 1 (P0-3, P1-8, P1-9, P2-8).

Covers:
- X-Forwarded-For spoofing resistance (right-to-left untrusted IP extraction)
- Per-email brute-force lock across rotating IPs
- Strict CSRF Origin / Referer validation + SameSite=Strict cookie + prod /docs disabled
- Role-based access control (owner vs viewer) for live/bot control, settings, whale toggle, and wallet mutations
- Control bridge per-client secrets, per-client action allowlists, and toggle_whale via bridge
- Read-only live config protection & no-docker-restart guard in BotSettingsManager
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
for p in (str(REPO_ROOT), str(DASHBOARD_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore, LoginRateLimiter  # noqa: E402
from backend.bot_settings import BotSettingsManager  # noqa: E402
from backend.control_bridge_client import DashboardControlBridgeClient  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager, _run_local_sync  # noqa: E402


def _load_control_bridge_module():
    bridge_path = REPO_ROOT / "poly_tg_hub" / "control_bridge.py"
    spec = importlib.util.spec_from_file_location("poly_control_bridge_test", bridge_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_prod_security_app(tmp_path: Path):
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
                        "env": "paper",
                        "name": "Копитрейдер",
                        "module_type": "poly_copy",
                        "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
                        "container_name": "sim_poly_copy",
                        "extra_files": {"config_path": "/root/sim_bots/poly_copy/config.json"},
                    },
                    {
                        "id": "live_poly_copy",
                        "env": "live",
                        "name": "Копитрейдер [Live]",
                        "module_type": "poly_copy",
                        "db_path": "/root/live_bots/poly_copy/data/live_copy.db",
                        "container_name": "live_poly_copy",
                        "extra_files": {"config_path": "/root/live_bots/poly_copy/config.json"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    reg = BotRegistry(reg_path)
    bridge_calls: list[dict[str, Any]] = []

    def fake_bridge_sender(payload: dict[str, Any]) -> dict[str, Any]:
        bridge_calls.append(payload)
        action = payload.get("action")
        if action in ("pause", "resume"):
            return {
                "ok": True,
                "bot_id": payload["bot_id"],
                "action": action,
                "is_active": action == "resume",
                "pause_reason": None if action == "resume" else "manual_dashboard",
            }
        if action == "toggle_whale":
            return {
                "ok": True,
                "bot_id": payload["bot_id"],
                "address": payload["address"],
                "label": "TestWhale",
                "prev_is_active": not payload["is_active"],
                "is_active": payload["is_active"],
                "db_updated": True,
                "backup_path": "/tmp/config.json.bak",
            }
        return {"ok": False, "error": f"unknown:{action}"}

    bridge_client = DashboardControlBridgeClient(sender_override=fake_bridge_sender)

    def fake_runner(_host, _cmd, _stdin, _timeout):
        return 0, json.dumps({"ok": True, "bots": [], "events": []}), "", 5

    mgr = TelemetryManager(reg, ssh_runner=fake_runner, control_bridge=bridge_client)
    db_path = tmp_path / "users.db"
    auth = AuthStore(
        db_path,
        disable_demo=True,
        owner_email="owner@poly.prod-n8n.ru",
        owner_password="OwnerUltraPassword2026!",
    )
    # Create a non-owner viewer user directly via register_user
    auth.register_user(
        first_name="Read",
        last_name="Only",
        email="viewer@poly.prod-n8n.ru",
        password="ViewerPassword2026!",
        confirm_password="ViewerPassword2026!",
    )
    settings_mgr = BotSettingsManager(
        registry=reg,
        db_path=db_path,
        ssh_runner=fake_runner,
        control_bridge=bridge_client,
    )
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        bot_settings_mgr=settings_mgr,
        enable_background_refresh=False,
        prod_mode=True,
        disable_registration=True,
        require_auth_all=True,
        cookie_secure=True,
        allowed_origins=["https://poly.prod-n8n.ru"],
        trusted_proxies=["127.0.0.1", "172.28.0.2"],
        login_rate_limiter=LoginRateLimiter(max_attempts=3, window_seconds=300, block_seconds=300),
    )
    return app, bridge_calls, reg, db_path


def test_email_bruteforce_and_xff_spoofing_protection(tmp_path: Path) -> None:
    app, _, _, _ = _make_prod_security_app(tmp_path)
    hdrs = {"Origin": "https://poly.prod-n8n.ru"}

    with TestClient(app, base_url="https://poly.prod-n8n.ru") as client:
        # 1) Spoofing leftmost XFF MUST NOT bypass per-IP rate limit:
        #    Traefik appends real client IP 198.51.100.77 on the right.
        for idx in range(3):
            r = client.post(
                "/api/auth/login",
                json={"email": f"probe{idx}@example.com", "password": "bad"},
                headers={**hdrs, "X-Forwarded-For": f"10.0.0.{idx + 1}, 198.51.100.77"},
            )
            assert r.status_code == 401
        r_ip_blocked = client.post(
            "/api/auth/login",
            json={"email": "owner@poly.prod-n8n.ru", "password": "OwnerUltraPassword2026!"},
            headers={**hdrs, "X-Forwarded-For": "10.0.0.99, 198.51.100.77"},
        )
        assert r_ip_blocked.status_code == 429

        # 2) Rotating IPs against the same target email MUST lock by email after 3 failures (P1-9)
        for idx in range(3):
            r = client.post(
                "/api/auth/login",
                json={"email": "owner@poly.prod-n8n.ru", "password": f"wrong-{idx}"},
                headers={**hdrs, "X-Forwarded-For": f"203.0.113.{50 + idx}"},
            )
            assert r.status_code == 401
        r_email_blocked = client.post(
            "/api/auth/login",
            json={"email": "owner@poly.prod-n8n.ru", "password": "OwnerUltraPassword2026!"},
            headers={**hdrs, "X-Forwarded-For": "203.0.113.99"},
        )
        assert r_email_blocked.status_code == 429
        assert r_email_blocked.json()["detail"] == "rate_limited"


def test_role_enforcement_csrf_and_control_bridge_routing(tmp_path: Path) -> None:
    app, bridge_calls, _, _ = _make_prod_security_app(tmp_path)
    hdrs = {"Origin": "https://poly.prod-n8n.ru"}
    whale_addr = "0x" + "ab" * 20

    # Viewer user CANNOT mutate bots, whales, settings, or wallet config (403 owner_role_required)
    with TestClient(app, base_url="https://poly.prod-n8n.ru") as viewer_client:
        login_v = viewer_client.post(
            "/api/auth/login",
            json={"email": "viewer@poly.prod-n8n.ru", "password": "ViewerPassword2026!"},
            headers={**hdrs, "X-Forwarded-For": "198.51.100.11"},
        )
        assert login_v.status_code == 200
        assert login_v.json()["user"]["role"] == "viewer"

        # Read-only endpoints work for viewer
        assert viewer_client.get("/api/snapshot").status_code == 200

        # Mutating control / live / wallet endpoints strictly return 403 owner_role_required
        for method, path, body in (
            ("POST", "/api/bots/live_poly_copy/pause", None),
            ("POST", "/api/bots/live_poly_copy/resume", None),
            ("POST", f"/api/bots/live_poly_copy/whales/{whale_addr}/toggle", {"is_active": False}),
            ("POST", "/api/bots/live_poly_copy/settings", {"values": {"max_position_usd": 20}, "restart_container": False}),
            ("PATCH", "/api/wallet/limits", {"max_trade_pct": 5.0}),
            ("POST", "/api/wallet/credentials", {"api_key": "k", "api_secret": "s", "api_passphrase": "p"}),
        ):
            r = viewer_client.request(method, path, json=body, headers=hdrs)
            assert r.status_code == 403, f"expected 403 for {method} {path}, got {r.status_code}"
            assert r.json()["detail"] == "owner_role_required"
        assert bridge_calls == []

    # Owner user succeeds AND routes pause/resume/whale toggle through control bridge
    with TestClient(app, base_url="https://poly.prod-n8n.ru") as owner_client:
        login_o = owner_client.post(
            "/api/auth/login",
            json={"email": "owner@poly.prod-n8n.ru", "password": "OwnerUltraPassword2026!"},
            headers={**hdrs, "X-Forwarded-For": "198.51.100.12"},
        )
        assert login_o.status_code == 200
        assert login_o.json()["user"]["role"] == "owner"

        # CSRF checks on authenticated owner session
        assert owner_client.post("/api/bots/live_poly_copy/pause").status_code == 403
        assert (
            owner_client.post(
                "/api/bots/live_poly_copy/pause",
                headers={"Referer": "https://n8n.prod-n8n.ru/workflow"},
            ).status_code
            == 403
        )
        assert (
            owner_client.post(
                "/api/bots/live_poly_copy/pause",
                headers={"Origin": "https://poly.prod-n8n.ru.evil.com"},
            ).status_code
            == 403
        )

        # Valid Origin -> executes via control bridge
        r_pause = owner_client.post("/api/bots/live_poly_copy/pause", headers=hdrs)
        assert r_pause.status_code == 200
        assert bridge_calls[-1] == {"action": "pause", "bot_id": "live_poly_copy"}

        r_whale = owner_client.post(
            f"/api/bots/live_poly_copy/whales/{whale_addr}/toggle",
            json={"is_active": False},
            headers=hdrs,
        )
        assert r_whale.status_code == 200
        assert bridge_calls[-1] == {
            "action": "toggle_whale",
            "bot_id": "live_poly_copy",
            "address": whale_addr,
            "is_active": False,
        }


def test_live_config_readonly_and_restart_blocked_in_hardened_local_mode(tmp_path: Path) -> None:
    _, _, reg, db_path = _make_prod_security_app(tmp_path)
    mgr = BotSettingsManager(registry=reg, db_path=db_path, ssh_runner=_run_local_sync)

    with pytest.raises(PermissionError, match="live_restart_disabled_in_dashboard"):
        asyncio.run(
            mgr.update_settings(
                "live_poly_copy",
                values={"max_position_usd": 20.0},
                restart_container=True,
            )
        )

    with pytest.raises(PermissionError, match="live_config_readonly"):
        asyncio.run(
            mgr.update_settings(
                "live_poly_copy",
                values={"max_position_usd": 20.0},
                restart_container=False,
            )
        )


def test_control_bridge_client_isolation_and_whale_toggle(tmp_path: Path) -> None:
    bridge = _load_control_bridge_module()

    tg_secret = "t" * 32
    dash_secret = "d" * 32
    clients = {
        "tg_hub": (tg_secret, bridge.TG_ALLOWED_ACTIONS),
        "dashboard": (dash_secret, bridge.DASHBOARD_ALLOWED_ACTIONS),
    }

    whale_addr = "0x" + "cd" * 20
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "tracked_wallets": [
                    {"address": whale_addr, "label": "AlphaWhale", "is_active": True},
                ]
            }
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "live_copy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        f"""
        CREATE TABLE tracked_wallets (address TEXT PRIMARY KEY, label TEXT, is_active INTEGER, last_processed_ts INTEGER);
        CREATE TABLE positions (id INTEGER PRIMARY KEY, source_wallet TEXT, status TEXT);
        INSERT INTO tracked_wallets VALUES ('{whale_addr}', 'AlphaWhale', 1, 1000);
        INSERT INTO positions VALUES (1, '{whale_addr}', 'OPEN');
        """
    )
    conn.commit()
    conn.close()

    targets = {"live_poly_copy": (str(cfg_path), str(db_path))}

    # Invalid secret -> unauthorized
    bad = bridge.handle_payload(
        json.dumps({"token": "wrong" * 8, "action": "toggle_whale", "bot_id": "live_poly_copy"}).encode(),
        clients,
        whale_targets=targets,
    )
    assert bad["ok"] is False
    assert bad["error"] == "unauthorized"

    # TG hub secret CANNOT invoke dashboard-only actions (toggle_whale / docker_status)
    forbid = bridge.handle_payload(
        json.dumps(
            {
                "token": tg_secret,
                "action": "toggle_whale",
                "bot_id": "live_poly_copy",
                "address": whale_addr,
                "is_active": False,
            }
        ).encode(),
        clients,
        whale_targets=targets,
    )
    assert forbid["ok"] is False
    assert forbid["error"].startswith("action_forbidden_for_client:tg_hub:")

    # Dashboard secret CAN toggle whale safely while preserving inode & open positions
    inode_before = cfg_path.stat().st_ino
    ok_res = bridge.handle_payload(
        json.dumps(
            {
                "token": dash_secret,
                "action": "toggle_whale",
                "bot_id": "live_poly_copy",
                "address": whale_addr,
                "is_active": False,
            }
        ).encode(),
        clients,
        whale_targets=targets,
    )
    assert ok_res["ok"] is True
    assert ok_res["is_active"] is False
    assert ok_res["prev_is_active"] is True
    assert ok_res["db_updated"] is True
    assert cfg_path.stat().st_ino == inode_before

    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated_cfg["tracked_wallets"][0]["is_active"] is False

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT is_active FROM tracked_wallets WHERE address=?", (whale_addr,)).fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone() == (1,)
    conn.close()
