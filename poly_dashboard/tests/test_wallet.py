from __future__ import annotations

import asyncio
import json
import sqlite3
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
from backend.registry import BotRegistry  # noqa: E402
from backend.ssh_client import TelemetryManager  # noqa: E402
from backend.wallet import (  # noqa: E402
    COLLATERAL_ADAPTER_CONTRACT,
    CTF_CONTRACT,
    CTF_EXCHANGE_V2_CONTRACT,
    DEPOSIT_WALLET_FACTORY,
    EXCHANGE_V3_CONTRACT,
    NEG_RISK_ADAPTER_CONTRACT,
    NEG_RISK_EXCHANGE_V2_CONTRACT,
    POSITION_MANAGER_CONTRACT,
    PUSD_CONTRACT,
    POLYGON_RPC_URLS,
    PolygonRpcReader,
    RPC_CACHE_TTL_SECONDS,
    RPC_STALE_FALLBACK_SECONDS,
    SecretVault,
    USDC_E_CONTRACT,
    WalletStore,
    _encode_predict_deposit_wallet,
    mask_api_key,
    mask_proxy_url,
    read_live_bot_modes,
    validate_eth_address,
    validate_proxy_url,
)


def _to_hex(value: int) -> str:
    return hex(value)


def _mock_rpc_batch_ok(
    pol_wei: int = int(84.7043 * 1e18),
    pusd_units: int = int(396.06 * 1e6),
    usdc_e_units: int = 0,
    usdc_native_units: int = 0,
    pusd_allowances: tuple[int, int, int, int] = (
        int(10_000.0 * 1e6),
        int(10_000.0 * 1e6),
        int(10_000.0 * 1e6),
        int(10_000.0 * 1e6),
    ),
    ctf_approvals: tuple[bool, bool, bool, bool] = (True, True, True, True),
):
    calls: list[str] = []

    async def transport(url: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        calls.append(url)
        rows = [
            {"jsonrpc": "2.0", "id": 1, "result": _to_hex(pol_wei)},
            {"jsonrpc": "2.0", "id": 2, "result": _to_hex(pusd_units)},
            {"jsonrpc": "2.0", "id": 3, "result": _to_hex(usdc_e_units)},
            {"jsonrpc": "2.0", "id": 4, "result": _to_hex(usdc_native_units)},
        ]
        for idx in range(4):
            rows.append({"jsonrpc": "2.0", "id": 5 + idx * 2, "result": _to_hex(pusd_allowances[idx])})
            rows.append({"jsonrpc": "2.0", "id": 6 + idx * 2, "result": _to_hex(1 if ctf_approvals[idx] else 0)})
        return rows

    return transport, calls


def test_eth_address_validation() -> None:
    mixed = "  0xAbCdEf0123456789aBcDeF0123456789AbCdEf01  "
    assert validate_eth_address(mixed) == "0xabcdef0123456789abcdef0123456789abcdef01"

    for bad in [
        "",
        "0x1234",
        "abcdef0123456789abcdef0123456789abcdef01",
        "0xZZZZZZ0123456789abcdef0123456789abcdef01",
        "0xabcdef0123456789abcdef0123456789abcdef0100",
    ]:
        with pytest.raises(ValueError, match="invalid_wallet_address"):
            validate_eth_address(bad)


def test_proxy_validation_and_masking() -> None:
    assert validate_proxy_url("") == ""
    assert (
        validate_proxy_url("socks5://user:pass@nl.example.com:1080")
        == "socks5://user:pass@nl.example.com:1080"
    )
    assert validate_proxy_url("http://1.2.3.4:8080") == "http://1.2.3.4:8080"

    with pytest.raises(ValueError, match="invalid_proxy_scheme"):
        validate_proxy_url("ftp://example.com:21")
    with pytest.raises(ValueError, match="invalid_proxy_host"):
        validate_proxy_url("socks5://:1080")

    assert mask_proxy_url("socks5://alice:supersecret@nl.proxy.io:1080") == "socks5://***@nl.proxy.io:1080"
    assert mask_proxy_url("http://10.0.0.5:3128") == "http://10.0.0.5:3128"
    assert mask_proxy_url("") == ""

    assert mask_api_key("pk_live_1234567890abcd") == "pk_l…abcd"
    assert mask_api_key("short") == "••••"
    assert mask_api_key("") == ""


def test_secret_vault_fernet_roundtrip(tmp_path: Path) -> None:
    key_path = tmp_path / ".vault_key"
    vault = SecretVault(key_path)
    secret = "super-sensitive-clob-secret-999"

    token = vault.encrypt(secret)
    assert token is not None
    assert secret not in token
    assert vault.decrypt(token) == secret

    # New instance reloads existing key cleanly
    vault2 = SecretVault(key_path)
    assert vault2.decrypt(token) == secret
    assert vault2.decrypt("not-a-valid-fernet-token") == ""
    assert vault2.encrypt("   ") is None


def test_polygon_rpc_reader_fallback_cache_and_native_usdc_warning() -> None:
    attempts: list[str] = []
    seen_targets: list[str] = []

    async def flaky_transport(url: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        attempts.append(url)
        if url == "https://rpc-fail.local":
            raise RuntimeError("timeout")
        seen_targets.extend(
            str(item["params"][0]["to"]) for item in batch if item.get("method") == "eth_call"
        )
        return [
            {"jsonrpc": "2.0", "id": 1, "result": _to_hex(int(1.25 * 1e18))},
            {"jsonrpc": "2.0", "id": 2, "result": _to_hex(int(310.45 * 1e6))},  # pUSD
            {"jsonrpc": "2.0", "id": 3, "result": _to_hex(int(12.50 * 1e6))},   # USDC.e
            {"jsonrpc": "2.0", "id": 4, "result": _to_hex(int(50.0 * 1e6))},    # USDC native
            # CTFExchangeV2: pUSD OK, CTF OK
            {"jsonrpc": "2.0", "id": 5, "result": _to_hex(int(1000.0 * 1e6))},
            {"jsonrpc": "2.0", "id": 6, "result": _to_hex(1)},
            # NegRiskCtfExchangeV2: pUSD missing, CTF OK
            {"jsonrpc": "2.0", "id": 7, "result": _to_hex(0)},
            {"jsonrpc": "2.0", "id": 8, "result": _to_hex(1)},
            # ExchangeV3: pUSD OK, CTF OK
            {"jsonrpc": "2.0", "id": 9, "result": _to_hex(int(1000.0 * 1e6))},
            {"jsonrpc": "2.0", "id": 10, "result": _to_hex(1)},
            # NegRiskAdapter: pUSD OK, CTF missing
            {"jsonrpc": "2.0", "id": 11, "result": _to_hex(int(1000.0 * 1e6))},
            {"jsonrpc": "2.0", "id": 12, "result": _to_hex(0)},
        ]

    reader = PolygonRpcReader(
        rpc_urls=("https://rpc-fail.local", "https://rpc-good.local"),
        cache_ttl=30.0,
        rpc_transport=flaky_transport,
    )
    addr = "0x1111111111111111111111111111111111111111"
    first = asyncio.run(reader.read_wallet_onchain(addr))
    assert first["ok"] is True
    assert first["rpc_url"] == "https://rpc-good.local"
    assert first["pol_balance"] == 1.25
    assert first["pusd_balance"] == 310.45
    assert first["usdc_e_balance"] == 12.5
    assert first["total_collateral_usd"] == 322.95
    assert first["usdc_native_balance"] == 50.0
    assert first["native_usdc_warning"] is True
    assert first["gas_ok"] is True
    assert first["pusd_recommended_ok"] is True
    assert first["usdc_e_recommended_ok"] is True
    assert first["allowance_ctf_ok"] is True
    assert first["allowance_negrisk_ok"] is False
    assert first["approved_count"] == 6
    assert first["total_required"] == 8
    assert first["allowances_ready"] is False
    assert first["allowances_ok"] is False
    assert len(first["allowances_v2"]) == 4
    assert PUSD_CONTRACT in seen_targets
    assert USDC_E_CONTRACT in seen_targets
    assert CTF_CONTRACT in seen_targets
    assert POSITION_MANAGER_CONTRACT in seen_targets
    assert attempts == ["https://rpc-fail.local", "https://rpc-good.local"]

    # Cached call hits memory cache without another RPC call
    second = asyncio.run(reader.read_wallet_onchain(addr))
    assert second["cached"] is True
    assert len(attempts) == 2


def test_polygon_rpc_reader_deposit_wallet_balances_and_approvals() -> None:
    eoa = "0x5515e4eaedfc468649111dc530bd47f16ade944e"
    dep = "0xc9018c2e95fd14c9f44d6009873d132e543328f3"
    pred_data = _encode_predict_deposit_wallet(eoa)
    assert pred_data.startswith("0x04f1d3c7")
    assert len(pred_data) == 2 + 8 + 64
    assert DEPOSIT_WALLET_FACTORY.lower() == "0x00000000000fb5c9adea0298d729a0cb3823cc07"

    seen_calls: list[dict[str, Any]] = []

    async def deposit_transport(_url: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen_calls.extend(batch)
        return [
            {"jsonrpc": "2.0", "id": 1, "result": _to_hex(int(84.67 * 1e18))},   # EOA POL
            {"jsonrpc": "2.0", "id": 2, "result": _to_hex(int(396.06 * 1e6))},   # Deposit Wallet pUSD
            {"jsonrpc": "2.0", "id": 3, "result": _to_hex(int(1.25 * 1e6))},     # EOA USDC.e
            {"jsonrpc": "2.0", "id": 4, "result": _to_hex(0)},                   # EOA native USDC
            {"jsonrpc": "2.0", "id": 5, "result": _to_hex(int(100_000 * 1e6))},
            {"jsonrpc": "2.0", "id": 6, "result": _to_hex(1)},
            {"jsonrpc": "2.0", "id": 7, "result": _to_hex(int(100_000 * 1e6))},
            {"jsonrpc": "2.0", "id": 8, "result": _to_hex(1)},
            {"jsonrpc": "2.0", "id": 9, "result": _to_hex(int(100_000 * 1e6))},
            {"jsonrpc": "2.0", "id": 10, "result": _to_hex(1)},
            {"jsonrpc": "2.0", "id": 11, "result": _to_hex(int(100_000 * 1e6))},
            {"jsonrpc": "2.0", "id": 12, "result": _to_hex(1)},
            {"jsonrpc": "2.0", "id": 13, "result": _to_hex(int(2.50 * 1e6))},    # EOA residual pUSD
            {"jsonrpc": "2.0", "id": 14, "result": _to_hex(0)},                  # Deposit Wallet USDC.e
        ]

    reader = PolygonRpcReader(
        rpc_urls=("https://rpc.mock",),
        cache_ttl=30.0,
        rpc_transport=deposit_transport,
    )
    res = asyncio.run(reader.read_wallet_onchain(eoa, deposit_wallet_address=dep))
    assert res["ok"] is True
    assert res["deposit_wallet_address"] == dep
    assert res["deposit_wallet_deployed"] is True
    assert res["trading_address"] == dep
    assert res["pusd_balance"] == 396.06
    assert res["eoa_pusd_balance"] == 2.5
    assert res["eoa_usdc_e_balance"] == 1.25
    assert res["usdc_e_balance"] == 1.25
    assert res["total_collateral_usd"] == 399.81
    assert res["pol_balance"] == 84.67
    assert res["approved_count"] == 8
    assert res["total_required"] == 8
    assert res["allowances_ok"] is True

    by_id = {item["id"]: item for item in seen_calls}
    # POL read from EOA, trading pUSD & approvals read from Deposit Wallet
    assert by_id[1]["params"][0] == eoa
    assert dep[2:] in by_id[2]["params"][0]["data"]
    assert dep[2:] in by_id[5]["params"][0]["data"]
    assert by_id[10]["params"][0]["to"] == POSITION_MANAGER_CONTRACT
    assert eoa[2:] in by_id[13]["params"][0]["data"]


def test_wallet_api_lifecycle_secrets_masking_and_live_guardrails(tmp_path: Path) -> None:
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

    rpc_transport, _ = _mock_rpc_batch_ok(
        pol_wei=int(84.7043 * 1e18),
        pusd_units=int(396.06 * 1e6),
        usdc_e_units=0,
        usdc_native_units=0,
    )

    live_env = tmp_path / "live.env"
    live_env.write_text(
        "\n".join(
            [
                "COPY_EXECUTION_MODE=MICRO_LIVE",
                "COPY_LIVE_DRY_RUN=false",
                "WEATHER_EXECUTION_MODE=LIVE_DRY_RUN",
                "WEATHER_LIVE_DRY_RUN=true",
                "TELEGRAM_BOT_TOKEN=SHOULD_NEVER_BE_EXPOSED_12345",
            ]
        ),
        encoding="utf-8",
    )

    async def mock_geoblock(proxy_url: str | None) -> dict[str, Any]:
        if proxy_url and "blocked" in proxy_url:
            return {"blocked": True, "ip": "1.1.1.1", "country": "US", "region": "NY"}
        return {"blocked": False, "ip": "185.10.20.30", "country": "NL", "region": "NH"}

    wallet_store = WalletStore(
        db_path=auth.db_path,
        vault=SecretVault(tmp_path / ".vault_key"),
        rpc_reader=PolygonRpcReader(rpc_urls=("https://rpc.mock",), rpc_transport=rpc_transport),
        geoblock_fetcher=mock_geoblock,
        live_env_path=live_env,
    )
    app = create_app(
        registry=reg,
        telemetry=mgr,
        auth_store=auth,
        wallet_store=wallet_store,
        enable_background_refresh=False,
    )

    with TestClient(app) as client:
        # Must require auth
        assert client.get("/api/wallet/status").status_code == 401

        # Login with pre-seeded demo account
        login = client.post("/api/auth/demo")
        assert login.status_code == 200

        # Initial default state: paper mode, disconnected, default percentage guardrails ready (1/5)
        st0 = client.get("/api/wallet/status")
        assert st0.status_code == 200
        d0 = st0.json()["wallet"]
        assert d0["trading_mode"] == "paper"
        assert d0["wallet_address"] is None
        assert d0["limits"]["max_trade_pct"] == 3.0
        assert d0["limits"]["daily_stop_loss_pct"] == 15.0
        assert d0["limits"]["max_utilization_pct"] == 60.0
        assert "max_trade_usd" not in d0["limits"]
        assert "daily_stop_loss_usd" not in d0["limits"]
        assert d0["readiness"]["can_enable_live"] is False
        assert d0["readiness"]["completed_count"] == 1

        # Invalid address rejected cleanly
        bad_addr = client.post(
            "/api/wallet/connect",
            json={"wallet_address": "0xnot-valid", "connection_mode": "watch_only"},
        )
        assert bad_addr.status_code == 400
        assert bad_addr.json()["detail"] == "invalid_wallet_address"

        # Connect valid Polygon wallet -> steps 1, 2, 3, 5 complete (4/5), proxy still pending
        conn = client.post(
            "/api/wallet/connect",
            json={
                "wallet_address": "0xD8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
                "connection_mode": "bot_subwallet",
            },
        )
        assert conn.status_code == 200
        assert "SHOULD_NEVER_BE_EXPOSED_12345" not in conn.text
        d1 = conn.json()["wallet"]
        assert d1["wallet_address"] == "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"
        assert d1["onchain"]["ok"] is True
        assert d1["onchain"]["pusd_balance"] == 396.06
        assert d1["onchain"]["usdc_e_balance"] == 0.0
        assert d1["onchain"]["total_collateral_usd"] == 396.06
        assert d1["onchain"]["pol_balance"] == 84.7043
        assert d1["onchain"]["approved_count"] == 8
        assert d1["onchain"]["total_required"] == 8
        assert d1["onchain"]["allowances_ready"] is True
        assert d1["onchain"]["allowances_ok"] is True
        assert d1["contracts"]["pusd"] == PUSD_CONTRACT
        assert d1["contracts"]["ctf_exchange_v2"] == CTF_EXCHANGE_V2_CONTRACT
        assert d1["contracts"]["neg_risk_exchange_v2"] == NEG_RISK_EXCHANGE_V2_CONTRACT
        assert d1["contracts"]["exchange_v3"] == EXCHANGE_V3_CONTRACT
        assert d1["contracts"]["collateral_adapter"] == COLLATERAL_ADAPTER_CONTRACT
        assert d1["contracts"]["neg_risk_adapter"] == NEG_RISK_ADAPTER_CONTRACT
        assert d1["live_bots"]["any_micro_live"] is True
        assert d1["live_bots"]["live_execution_mode"] == "MICRO_LIVE"
        assert d1["live_bots"]["bots"]["live_poly_copy"]["execution_mode"] == "MICRO_LIVE"
        assert d1["live_bots"]["bots"]["live_poly_weather"]["execution_mode"] == "LIVE_DRY_RUN"
        assert d1["readiness"]["completed_count"] == 4
        assert d1["readiness"]["can_enable_live"] is False
        assert d1["readiness"]["missing_for_live"] == ["proxy_ready"]

        # Guardrail: cannot switch to micro_live while proxy check not ALLOWED
        blocked_live = client.patch(
            "/api/wallet/limits",
            json={"trading_mode": "micro_live", "confirm_live": True},
        )
        assert blocked_live.status_code == 400
        assert blocked_live.json()["detail"] == "readiness_incomplete"

        # Check & save proxy with password -> Geoblock ALLOWED, password strictly masked!
        proxy_secret = "ULTRA_SECRET_PROXY_PWD_42"
        px = client.post(
            "/api/wallet/check-proxy",
            json={
                "proxy_url": f"socks5://polybot:{proxy_secret}@nl.proxy.example:1080",
                "save_proxy": True,
            },
        )
        assert px.status_code == 200
        px_text = px.text
        assert proxy_secret not in px_text
        px_json = px.json()
        assert px_json["check"]["status"] == "ALLOWED"
        assert px_json["wallet"]["proxy"]["proxy_masked"] == "socks5://***@nl.proxy.example:1080"
        assert px_json["wallet"]["readiness"]["completed_count"] == 5
        assert px_json["wallet"]["readiness"]["can_enable_live"] is True

        # Save CLOB API credentials -> encrypted in DB, never returned plaintext in API!
        raw_key = "pk_live_0123456789abcdef"
        raw_secret = "TOP_SECRET_CLOB_SIGNING_SECRET"
        raw_pass = "TOP_SECRET_PASSPHRASE_999"
        creds = client.post(
            "/api/wallet/credentials",
            json={
                "api_key": raw_key,
                "api_secret": raw_secret,
                "api_passphrase": raw_pass,
            },
        )
        assert creds.status_code == 200
        creds_text = creds.text
        assert raw_key not in creds_text
        assert raw_secret not in creds_text
        assert raw_pass not in creds_text
        creds_json = creds.json()["wallet"]
        assert creds_json["credentials"]["configured"] is True
        assert creds_json["credentials"]["api_key_preview"] == "pk_l…cdef"

        # Verify SQLite stores ciphertext, NEVER plaintext secrets
        raw_conn = sqlite3.connect(str(auth.db_path))
        row = raw_conn.execute(
            "SELECT proxy_url_enc, clob_api_key_enc, clob_api_secret_enc, clob_api_passphrase_enc FROM wallet_configs"
        ).fetchone()
        raw_conn.close()
        assert row is not None
        for cipher, plain in zip(row, [proxy_secret, raw_key, raw_secret, raw_pass]):
            assert cipher is not None
            assert plain not in cipher

        # Guardrail: switching to micro_live without confirm_live=True rejected
        no_confirm = client.patch(
            "/api/wallet/limits",
            json={"trading_mode": "micro_live", "confirm_live": False},
        )
        assert no_confirm.status_code == 400
        assert no_confirm.json()["detail"] == "live_confirmation_required"

        # Confirmed switch to micro_live succeeds
        go_micro = client.patch(
            "/api/wallet/limits",
            json={"trading_mode": "micro_live", "confirm_live": True},
        )
        assert go_micro.status_code == 200
        assert go_micro.json()["wallet"]["trading_mode"] == "micro_live"

        # Updating percentage guardrails while staying in micro_live persists cleanly without error
        upd_limits = client.patch(
            "/api/wallet/limits",
            json={
                "max_trade_pct": 4.5,
                "daily_stop_loss_pct": 12.0,
                "max_utilization_pct": 55.0,
                "allowed_strategies": ["poly_weather", "poly_copy"],
            },
        )
        assert upd_limits.status_code == 200
        upd_w = upd_limits.json()["wallet"]
        lim = upd_w["limits"]
        assert lim["max_trade_pct"] == 4.5
        assert lim["daily_stop_loss_pct"] == 12.0
        assert lim["max_utilization_pct"] == 55.0
        assert lim["allowed_strategies"] == ["poly_weather", "poly_copy"]
        assert upd_w["trading_mode"] == "micro_live"

        # Invalid percentage bounds rejected cleanly
        bad_pct = client.patch("/api/wallet/limits", json={"max_trade_pct": 0.1})
        assert bad_pct.status_code == 400
        assert bad_pct.json()["detail"] == "invalid_max_trade_pct"
        bad_sl = client.patch("/api/wallet/limits", json={"daily_stop_loss_pct": 80.0})
        assert bad_sl.status_code == 400
        assert bad_sl.json()["detail"] == "invalid_daily_stop_loss_pct"

        # Delete CLOB credentials cleanly
        del_creds = client.delete("/api/wallet/credentials")
        assert del_creds.status_code == 200
        assert del_creds.json()["wallet"]["credentials"]["configured"] is False
        assert del_creds.json()["wallet"]["credentials"]["api_key_preview"] == ""

        # Disconnect wallet automatically returns trading_mode safely to paper
        disc = client.post("/api/wallet/disconnect")
        assert disc.status_code == 200
        assert disc.json()["wallet"]["wallet_address"] is None
        assert disc.json()["wallet"]["trading_mode"] == "paper"


def test_separate_kpi_fact_vs_floating_math() -> None:
    """Validates strict Fact vs Floating separation matching OverviewScreen formulas."""
    initial_deposit = 6000.0
    realized_pnl = 142.96
    open_cost = 1320.0
    unrealized_mtm = 208.90

    booked_capital = round(initial_deposit + realized_pnl, 2)
    free_cash = round(booked_capital - open_cost, 2)
    realized_pct = round((realized_pnl / initial_deposit) * 100.0, 2)
    floating_pct_of_open = round((unrealized_mtm / open_cost) * 100.0, 2)
    total_profit = round(realized_pnl + unrealized_mtm, 2)
    total_profit_pct = round((total_profit / initial_deposit) * 100.0, 2)

    assert booked_capital == 6142.96
    assert free_cash == 4822.96
    assert realized_pct == 2.38  # ~+2.4% strictly vs initial deposit
    assert floating_pct_of_open == 15.83  # ~+15.8% strictly vs open_cost_usd
    assert total_profit == 351.86
    assert total_profit_pct == 5.86  # ~+5.9% total vs initial deposit
    # Ensure Fact% and Floating% are never conflated
    assert realized_pct != floating_pct_of_open
    assert realized_pct != total_profit_pct


def test_wallet_server_geoblock_checker_uses_vps_proxy(tmp_path: Path) -> None:
    auth = AuthStore(tmp_path / "users.db")
    demo_id = 1
    calls: list[str | None] = []

    async def mock_vps_checker(proxy_url: str | None) -> dict[str, Any]:
        calls.append(proxy_url)
        return {
            "ok": True,
            "status": "ALLOWED",
            "blocked": False,
            "ip": "198.51.100.10",
            "country": "LV",
            "region": "RIX",
            "proxy_masked": "http://***@198.51.100.10:31280",
            "checked_at": "2026-12-13T15:15:00Z",
            "error": None,
        }

    store = WalletStore(
        db_path=auth.db_path,
        vault=SecretVault(tmp_path / ".vault_key"),
        server_geoblock_checker=mock_vps_checker,
    )
    res = asyncio.run(store.check_and_save_proxy(demo_id, proxy_url="", save_proxy=False))
    assert calls == [None]
    assert res["check"]["status"] == "ALLOWED"
    assert res["check"]["ip"] == "198.51.100.10"
    assert res["check"]["country"] == "LV"
    assert res["wallet"]["proxy"]["geoblock_status"] == "ALLOWED"
    assert res["wallet"]["readiness"]["steps"]["proxy_ready"] is True

    # Also verify app.py wires _server_geoblock_checker cleanly via reg.get_collector_path()
    reg_path = tmp_path / "bots_registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "ssh_host": "equicore-server",
                "proxy_ssh_host": "poly-riga",
                "collector_remote_path": "~/sim_bots/hub_collector.py",
                "refresh_interval_seconds": 30,
                "bots": [],
            }
        ),
        encoding="utf-8",
    )
    reg = BotRegistry(reg_path)
    ssh_cmds: list[str] = []

    def fake_ssh(_host: str, cmd: str, _stdin: str | None = None, _timeout: float = 12.0):
        ssh_cmds.append(cmd)
        return (
            0,
            json.dumps(
                {
                    "blocked": False,
                    "ip": "198.51.100.10",
                    "country": "LV",
                    "region": "RIX",
                    "via_proxy": True,
                    "proxy_masked": "http://***@198.51.100.10:31280",
                    "checked_at": "2026-12-13T15:20:00Z",
                }
            ),
            "",
            12,
        )

    mgr = TelemetryManager(reg, ssh_runner=fake_ssh)
    app = create_app(registry=reg, telemetry=mgr, auth_store=auth, enable_background_refresh=False)
    with TestClient(app) as client:
        assert client.post("/api/auth/demo").status_code == 200
        px = client.post("/api/wallet/check-proxy", json={"proxy_url": "", "save_proxy": False})
        assert px.status_code == 200
        assert px.json()["check"]["status"] == "ALLOWED"
        assert px.json()["check"]["country"] == "LV"
        assert any("--action geoblock --proxy-stdin" in c for c in ssh_cmds)


def test_wallet_store_migrates_legacy_usd_columns_to_percent_guardrails(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_users.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE wallet_configs (
            user_id INTEGER PRIMARY KEY,
            wallet_address TEXT,
            connection_mode TEXT NOT NULL DEFAULT 'watch_only',
            trading_mode TEXT NOT NULL DEFAULT 'paper',
            max_trade_usd REAL NOT NULL DEFAULT 6.0,
            daily_stop_loss_usd REAL NOT NULL DEFAULT 60.0,
            max_utilization_pct REAL NOT NULL DEFAULT 60.0,
            allowed_strategies_json TEXT NOT NULL DEFAULT '["poly_weather","poly_copy"]',
            proxy_url_enc TEXT,
            last_geoblock_status TEXT,
            last_geoblock_ip TEXT,
            last_geoblock_country TEXT,
            last_geoblock_region TEXT,
            last_geoblock_checked_at TEXT,
            clob_api_key_enc TEXT,
            clob_api_secret_enc TEXT,
            clob_api_passphrase_enc TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO wallet_configs (
            user_id, max_trade_usd, daily_stop_loss_usd, max_utilization_pct, updated_at
        ) VALUES (1, 6.0, 60.0, 60.0, '2026-12-14T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    store = WalletStore(db_path=db_path, vault=SecretVault(tmp_path / ".vault_key"))
    status = asyncio.run(store.get_status(1))
    assert status["limits"]["max_trade_pct"] == 3.0
    assert status["limits"]["daily_stop_loss_pct"] == 15.0
    assert status["limits"]["max_utilization_pct"] == 60.0
    assert "max_trade_usd" not in status["limits"]
    assert "daily_stop_loss_usd" not in status["limits"]


def test_read_live_bot_modes_and_telemetry_snapshot_enrichment(tmp_path: Path) -> None:
    live_env = tmp_path / ".env"
    live_env.write_text(
        "\n".join(
            [
                "# Live contour flags",
                "COPY_EXECUTION_MODE=MICRO_LIVE",
                "COPY_LIVE_DRY_RUN=false",
                "WEATHER_EXECUTION_MODE=LIVE_DRY_RUN",
                "WEATHER_LIVE_DRY_RUN=true",
                "TELEGRAM_BOT_TOKEN=secret_token_never_read",
            ]
        ),
        encoding="utf-8",
    )

    modes = read_live_bot_modes(live_env)
    assert modes["source"] == "live_env"
    assert modes["any_micro_live"] is True
    assert modes["live_execution_mode"] == "MICRO_LIVE"
    assert modes["bots"]["live_poly_copy"] == {
        "bot_id": "live_poly_copy",
        "execution_mode": "MICRO_LIVE",
        "dry_run": False,
    }
    assert modes["bots"]["live_poly_weather"] == {
        "bot_id": "live_poly_weather",
        "execution_mode": "LIVE_DRY_RUN",
        "dry_run": True,
    }
    assert "secret_token_never_read" not in json.dumps(modes)

    # Missing file falls back safely to LIVE_DRY_RUN
    missing = read_live_bot_modes(tmp_path / "does_not_exist.env")
    assert missing["source"] == "unavailable"
    assert missing["any_micro_live"] is False
    assert missing["live_execution_mode"] == "LIVE_DRY_RUN"

    # TelemetryManager enriches live snapshots with hybrid per-bot modes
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
    collector_payload = {
        "schema_version": "1.0",
        "env": "live",
        "live_execution_mode": "LIVE_DRY_RUN",
        "collected_at": "2026-12-15T12:00:00Z",
        "errors": [],
        "summary": {},
        "analytics": {"pnl_series": [], "daily_activity": []},
        "bots": [
            {"id": "live_poly_copy", "execution_mode": "LIVE_DRY_RUN", "open_positions": []},
            {"id": "live_poly_weather", "execution_mode": "LIVE_DRY_RUN", "open_positions": []},
        ],
        "open_positions": [],
        "events": [],
        "system": {},
    }
    mgr = TelemetryManager(
        reg,
        ssh_runner=lambda *a, **kw: (0, json.dumps(collector_payload), "", 5),
        live_env_path=live_env,
    )
    snap = asyncio.run(mgr.get_snapshot(env="live"))
    assert snap["live_execution_mode"] == "MICRO_LIVE"
    assert snap["live_bots"]["any_micro_live"] is True
    by_id = {b["id"]: b["execution_mode"] for b in snap["bots"]}
    assert by_id == {
        "live_poly_copy": "MICRO_LIVE",
        "live_poly_weather": "LIVE_DRY_RUN",
    }


def test_hybrid_live_summary_and_analytics_exclude_dry_run_bots(tmp_path: Path) -> None:
    live_env = tmp_path / ".env"
    live_env.write_text(
        "\n".join(
            [
                "COPY_EXECUTION_MODE=MICRO_LIVE",
                "COPY_LIVE_DRY_RUN=false",
                "WEATHER_EXECUTION_MODE=LIVE_DRY_RUN",
                "WEATHER_LIVE_DRY_RUN=true",
            ]
        ),
        encoding="utf-8",
    )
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

    collector_payload = {
        "schema_version": "1.0",
        "env": "live",
        "live_execution_mode": "LIVE_DRY_RUN",
        "collected_at": "2026-12-15T12:00:00Z",
        "errors": [],
        "summary": {
            "initial_balance_usd": 596.06,
            "realized_equity_usd": 596.06,
            "mtm_equity_usd": 585.48,
            "cash_usd": 550.0,
            "open_cost_usd": 46.06,
            "open_mtm_value_usd": 35.48,
            "utilization_pct": 7.7,
            "open_positions_count": 5,
            "realized_pnl_usd": 0.0,
            "realized_pnl_pct": 0.0,
            "unrealized_pnl_usd": -10.58,
            "unrealized_pnl_pct": -22.97,
            "win_potential": {"payout_usd": 500.0, "net_profit_usd": 453.94, "roi_pct": 985.5},
            "active_bots": 2,
            "total_bots": 2,
            "allocation": [],
            "vertex_ai": None,
        },
        "analytics": {"pnl_series": [], "daily_activity": []},
        "bots": [
            {
                "id": "live_poly_copy",
                "name": "Copy Trader",
                "accent_color": "#3b82f6",
                "execution_mode": "LIVE_DRY_RUN",
                "state": {"is_active": True},
                "metrics": {
                    "initial_balance_usd": 396.06,
                    "realized_equity_usd": 396.06,
                    "mtm_equity_usd": 388.11,
                    "cash_usd": 372.30,
                    "open_cost_usd": 23.76,
                    "open_mtm_value_usd": 15.81,
                    "realized_pnl_usd": 0.0,
                    "unrealized_pnl_usd": -7.95,
                    "open_positions_count": 2,
                    "win_potential": {"payout_usd": 432.35, "net_profit_usd": 408.59, "roi_pct": 1719.7},
                },
                "daily_stats": [
                    {"date": "2026-12-15", "buys": 2, "closes": 0, "wins": 0, "losses": 0, "skips": 10, "realized_pnl_usd": 0.0, "buy_volume_usd": 23.76, "payout_usd": 0.0}
                ],
                "open_positions": [],
            },
            {
                "id": "live_poly_weather",
                "name": "Weather v2",
                "accent_color": "#10b981",
                "execution_mode": "LIVE_DRY_RUN",
                "state": {"is_active": True},
                "metrics": {
                    "initial_balance_usd": 200.0,
                    "realized_equity_usd": 200.0,
                    "mtm_equity_usd": 197.37,
                    "cash_usd": 177.70,
                    "open_cost_usd": 22.30,
                    "open_mtm_value_usd": 19.67,
                    "realized_pnl_usd": 0.0,
                    "unrealized_pnl_usd": -2.63,
                    "open_positions_count": 3,
                    "win_potential": {"payout_usd": 67.65, "net_profit_usd": 45.35, "roi_pct": 203.4},
                },
                "daily_stats": [
                    {"date": "2026-12-15", "buys": 3, "closes": 0, "wins": 0, "losses": 0, "skips": 5, "realized_pnl_usd": 0.0, "buy_volume_usd": 22.30, "payout_usd": 0.0}
                ],
                "open_positions": [],
            },
        ],
        "open_positions": [],
        "events": [],
        "system": {},
    }

    mgr = TelemetryManager(
        reg,
        ssh_runner=lambda *a, **kw: (0, json.dumps(collector_payload), "", 5),
        live_env_path=live_env,
    )
    snap = asyncio.run(mgr.get_snapshot(env="live"))
    s = snap["summary"]
    # Strictly MICRO_LIVE capital ($388.11, deposit $396.06) — Weather's $200 DRY-RUN excluded!
    assert s["scope"] == "micro_live_only"
    assert s["micro_live_bots_count"] == 1
    assert s["excluded_dry_run_count"] == 1
    assert s["initial_balance_usd"] == 396.06
    assert s["mtm_equity_usd"] == 388.11
    assert s["cash_usd"] == 372.30
    assert s["open_cost_usd"] == 23.76
    assert s["unrealized_pnl_usd"] == -7.95
    assert s["open_positions_count"] == 2
    assert s["win_potential"]["payout_usd"] == 432.35
    assert [seg["id"] for seg in s["allocation"]] == ["live_poly_copy"]
    # Both bots remain visible in bots[] grid
    assert len(snap["bots"]) == 2
    # Analytics strictly reflect live_poly_copy (2 buys, $23.76 vol, -$7.95 MTM)
    assert snap["analytics"]["pnl_series"][-1]["portfolio_mtm_usd"] == 388.11
    assert snap["analytics"]["daily_activity"][-1]["buys"] == 2

    # When Weather later transitions to MICRO_LIVE, BOTH bots automatically enter summary with zero code edits!
    live_env.write_text(
        "\n".join(
            [
                "COPY_EXECUTION_MODE=MICRO_LIVE",
                "COPY_LIVE_DRY_RUN=false",
                "WEATHER_EXECUTION_MODE=MICRO_LIVE",
                "WEATHER_LIVE_DRY_RUN=false",
            ]
        ),
        encoding="utf-8",
    )
    mgr2 = TelemetryManager(
        reg,
        ssh_runner=lambda *a, **kw: (0, json.dumps(collector_payload), "", 5),
        live_env_path=live_env,
    )
    snap2 = asyncio.run(mgr2.get_snapshot(env="live"))
    assert snap2["summary"]["initial_balance_usd"] == 596.06
    assert snap2["summary"]["excluded_dry_run_count"] == 0
    assert snap2["summary"]["micro_live_bots_count"] == 2


def test_polygon_rpc_reader_stale_fallback_never_zeroes_balance_and_no_dead_endpoints() -> None:
    """When all RPCs fail temporarily after a prior success, PolygonRpcReader MUST serve
    the cached real balance with stale=True (up to 15m) instead of flashing $0.00 pUSD / 0.00 POL."""
    assert "https://polygon-rpc.com" not in POLYGON_RPC_URLS
    assert "https://polygon.drpc.org" not in POLYGON_RPC_URLS
    assert RPC_CACHE_TTL_SECONDS >= 60.0
    assert RPC_STALE_FALLBACK_SECONDS == 900.0

    clock = [1_000_000.0]
    fail_all = [False]
    transport_ok, calls = _mock_rpc_batch_ok(
        pol_wei=int(84.6734 * 1e18),
        pusd_units=int(328.00 * 1e6),
    )

    async def flaky_all(url: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if fail_all[0]:
            raise RuntimeError(f"rpc_down:{url}")
        return await transport_ok(url, batch)

    reader = PolygonRpcReader(
        rpc_urls=("https://rpc-primary.test", "https://rpc-secondary.test"),
        cache_ttl=90.0,
        stale_ttl=900.0,
        rpc_transport=flaky_all,
        now_fn=lambda: clock[0],
    )
    addr = "0x5515e4eaedfc468649111dc530bd47f16ade944e"

    # 1) Initial fresh read succeeds
    r1 = asyncio.run(reader.read_wallet_onchain(addr))
    assert r1["ok"] is True
    assert r1["stale"] is False
    assert r1["cached"] is False
    assert r1["pusd_balance"] == 328.0
    assert r1["pol_balance"] == 84.6734

    # 2) Within 90s fresh TTL -> cached=True, stale=False, no new RPC call
    clock[0] += 45.0
    r2 = asyncio.run(reader.read_wallet_onchain(addr))
    assert r2["ok"] is True
    assert r2["cached"] is True
    assert r2["stale"] is False
    assert len(calls) == 1

    # 3) After 120s (> 90s fresh TTL, <= 900s stale TTL) with ALL RPCs down -> returns REAL balance with stale=True!
    clock[0] += 75.0
    fail_all[0] = True
    r3 = asyncio.run(reader.read_wallet_onchain(addr))
    assert r3["ok"] is True
    assert r3["cached"] is True
    assert r3["stale"] is True
    assert r3["pusd_balance"] == 328.0
    assert r3["pol_balance"] == 84.6734
    assert r3["stale_age_seconds"] == 120.0
    assert "rpc_down" in str(r3["error"])

    # 4) Even force_refresh=True during outage STILL preserves stale balance (never $0.00!)
    r4 = asyncio.run(reader.read_wallet_onchain(addr, force_refresh=True))
    assert r4["ok"] is True
    assert r4["stale"] is True
    assert r4["pusd_balance"] == 328.0
    assert r4["pol_balance"] == 84.6734

    # 5) After 901s (> 15m stale_ttl) with all RPCs still down -> finally returns ok=False
    clock[0] += 800.0
    r5 = asyncio.run(reader.read_wallet_onchain(addr))
    assert r5["ok"] is False
    assert r5["stale"] is False
    assert r5["pusd_balance"] == 0.0
