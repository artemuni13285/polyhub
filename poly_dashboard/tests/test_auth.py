from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from backend.app import create_app  # noqa: E402
from backend.auth import AuthStore  # noqa: E402
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402


def _make_test_app(tmp_path: Path):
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
    mgr = TelemetryManager(reg, ssh_runner=lambda *a, **kw: (0, "{}", "", 10))
    auth = AuthStore(tmp_path / "users.db")
    return create_app(registry=reg, telemetry=mgr, auth_store=auth, enable_background_refresh=False)


def test_register_login_profile_password_and_sessions(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)

    with TestClient(app) as client:
        # Unauthenticated /me returns 401
        assert client.get("/api/auth/me").status_code == 401

        # Password mismatch fails cleanly
        bad_reg = client.post(
            "/api/auth/register",
            json={
                "first_name": "Elena",
                "last_name": "Vance",
                "email": "elena@example.com",
                "password": "StrongPass123!",
                "confirm_password": "DifferentPass!",
            },
        )
        assert bad_reg.status_code == 400
        assert bad_reg.json()["detail"] == "password_mismatch"

        # Successful registration sets HttpOnly cookie & returns user
        reg = client.post(
            "/api/auth/register",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"},
            json={
                "first_name": "Elena",
                "last_name": "Vance",
                "email": "Elena@Example.com",
                "password": "StrongPass123!",
                "confirm_password": "StrongPass123!",
                "language": "fr",
                "timezone": "Asia/Tomsk",
            },
        )
        assert reg.status_code == 200
        reg_body = reg.json()
        assert reg_body["user"]["first_name"] == "Elena"
        assert reg_body["user"]["last_name"] == "Vance"
        assert reg_body["user"]["email"] == "elena@example.com"
        assert reg_body["user"]["language"] == "fr"

        # Duplicate email rejected
        dup = client.post(
            "/api/auth/register",
            json={
                "first_name": "Another",
                "last_name": "User",
                "email": "elena@example.com",
                "password": "StrongPass123!",
                "confirm_password": "StrongPass123!",
            },
        )
        assert dup.status_code == 409

        # /me works via HttpOnly cookie
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["email"] == "elena@example.com"

        # Update profile (name, language, timezone, 2FA)
        upd = client.patch(
            "/api/auth/profile",
            json={
                "first_name": "Hélène",
                "last_name": "Laurent",
                "language": "vi",
                "timezone": "Asia/Ho_Chi_Minh",
                "two_factor_enabled": True,
            },
        )
        assert upd.status_code == 200
        u = upd.json()["user"]
        assert u["first_name"] == "Hélène"
        assert u["last_name"] == "Laurent"
        assert u["language"] == "vi"
        assert u["timezone"] == "Asia/Ho_Chi_Minh"
        assert u["two_factor_enabled"] is True

        # Wrong current password rejected
        bad_pw = client.post(
            "/api/auth/password",
            json={
                "current_password": "WrongPassword!",
                "new_password": "NewStrongPass99!",
                "confirm_password": "NewStrongPass99!",
            },
        )
        assert bad_pw.status_code == 403

        # Valid password change succeeds
        ok_pw = client.post(
            "/api/auth/password",
            json={
                "current_password": "StrongPass123!",
                "new_password": "NewStrongPass99!",
                "confirm_password": "NewStrongPass99!",
            },
        )
        assert ok_pw.status_code == 200

        # Open a second session via a separate client using the NEW password
        with TestClient(app) as client2:
            # Old password fails
            assert (
                client2.post(
                    "/api/auth/login",
                    json={"email": "elena@example.com", "password": "StrongPass123!"},
                ).status_code
                == 401
            )
            # New password works
            login2 = client2.post(
                "/api/auth/login",
                headers={"User-Agent": "Mozilla/5.0 (Macintosh) Firefox/131.0"},
                json={"email": "elena@example.com", "password": "NewStrongPass99!"},
            )
            assert login2.status_code == 200

            # Should list 2 active sessions
            sess = client2.get("/api/auth/sessions")
            assert sess.status_code == 200
            sessions = sess.json()["sessions"]
            assert len(sessions) == 2
            assert any(s["is_current"] for s in sessions)

            # Revoke other sessions
            rev = client2.post("/api/auth/sessions/revoke-others")
            assert rev.status_code == 200
            assert rev.json()["revoked_count"] == 1
            assert len(rev.json()["sessions"]) == 1

            # Original client1 is now signed out
            assert client.get("/api/auth/me").status_code == 401

            # Logout client2
            assert client2.post("/api/auth/logout").status_code == 200
            assert client2.get("/api/auth/me").status_code == 401


def test_quick_demo_login(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        res = client.post("/api/auth/demo")
        assert res.status_code == 200
        user = res.json()["user"]
        assert user["first_name"] == "Артём"
        assert user["plan_name"] == "Pro Demo"
        assert user["is_demo"] is True

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["id"] == user["id"]
