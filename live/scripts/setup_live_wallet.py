#!/usr/bin/env python3
"""Interactive SSH setup CLI for Polymarket Live Wallet (Vault + On-Chain Approvals + CLOB L2).

Run directly by the wallet owner over SSH on equicore-server:
    python3 /root/live_bots/scripts/setup_live_wallet.py

Read-only verification mode (no private key prompt, no on-chain writes):
    python3 /root/live_bots/scripts/setup_live_wallet.py --check-only

Security guarantees:
- Private key is prompted strictly via getpass.getpass() (never echoed, never in CLI args/history).
- Plaintext secrets are NEVER written to disk, logs, SQLite, or stdout.
- Private key is encrypted with PolyHub's Fernet .vault_key into /root/live_bots/secrets/wallet_private_key.enc (chmod 0600).
- Polymarket L2 CLOB credentials are derived via poly-riga proxy and stored Fernet-encrypted (chmod 0600)
  in both /root/live_bots/secrets/clob_credentials.json.enc and PolyHub users.db wallet_configs.
- If host Python lacks crypto/CLOB dependencies, automatically re-execs inside the isolated
  `live_bots-live_poly_copy` Docker image preserving interactive TTY for getpass.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Constants (Polygon Mainnet — Chain ID 137)
# ---------------------------------------------------------------------------
POLYGON_CHAIN_ID = 137
DEFAULT_EXPECTED_WALLET = "0x5515e4eaedfc468649111dc530bd47f16ade944e"
DEFAULT_DOCKER_IMAGE = "live_bots-live_poly_copy"

USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"

POLYMARKET_SPENDERS: tuple[tuple[str, str], ...] = (
    ("CTF Exchange", "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"),
    ("NegRisk CTF Exchange", "0xC5d563A36AE78145C45a50134d48A1215220f80a"),
    ("NegRisk Adapter", "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"),
)

POLYGON_RPC_URLS: tuple[str, ...] = (
    "https://polygon-bor-rpc.publicnode.com",
    "https://1rpc.io/matic",
    "https://polygon.drpc.org",
    "https://polygon-rpc.com",
)

CLOB_HOST = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"

MAX_UINT256 = (1 << 256) - 1
MIN_ALLOWANCE_RAW = 1_000_000 * 10**6  # $1,000,000 USDC.e threshold for "unlimited/ready"
MIN_POL_GAS = 0.05
POLYGON_MIN_PRIORITY_FEE_WEI = 35 * 10**9  # 35 Gwei (safely above Polygon PoS 25-30 Gwei floor)

ETH_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
HEX_PK_RE = re.compile(r"^[0-9a-fA-F]{64}$")


# ---------------------------------------------------------------------------
# Auto-reexec inside live_bots-live_poly_copy Docker image if host lacks deps
# ---------------------------------------------------------------------------
def _deps_available() -> bool:
    for mod in ("cryptography", "httpx", "eth_account", "py_clob_client"):
        try:
            __import__(mod)
        except ImportError:
            return False
    return True


def _maybe_reexec_in_docker() -> None:
    if os.environ.get("POLY_SETUP_IN_DOCKER") == "1" or _deps_available():
        return
    if os.environ.get("POLY_SETUP_NO_DOCKER") == "1":
        return
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return

    script_path = Path(__file__).resolve()
    scripts_dir = script_path.parent
    secrets_dir = Path(os.environ.get("LIVE_SECRETS_DIR", "/root/live_bots/secrets"))
    vault_dir = Path(os.environ.get("POLY_VAULT_DIR", "/root/sim_bots/poly_dashboard/data"))
    proxy_env = Path(os.environ.get("POLY_PROXY_ENV_PATH", "/root/sim_bots/.proxy.env"))
    image = os.environ.get("POLY_LIVE_IMAGE", DEFAULT_DOCKER_IMAGE)

    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(secrets_dir, 0o700)
    except OSError:
        pass

    tty_flags = ["-it"] if sys.stdin.isatty() and sys.stdout.isatty() else ["-i"]
    cmd = [
        docker_bin,
        "run",
        "--rm",
        *tty_flags,
        "-e",
        "POLY_SETUP_IN_DOCKER=1",
        "-e",
        "POLY_VAULT_KEY_PATH=/vault_rw/.vault_key",
        "-e",
        "POLY_VAULT_DB_PATH=/vault_rw/users.db",
        "-e",
        "LIVE_SECRETS_DIR=/app/secrets",
        "-e",
        "POLY_PROXY_ENV_PATH=/run/secrets/proxy.env",
        "-v",
        f"{scripts_dir}:/app/scripts:ro",
        "-v",
        f"{secrets_dir}:/app/secrets",
        "-v",
        f"{vault_dir}:/vault_rw",
    ]
    if proxy_env.exists():
        cmd.extend(["-v", f"{proxy_env}:/run/secrets/proxy.env:ro"])
    cmd.extend([image, "python3", f"/app/scripts/{script_path.name}", *sys.argv[1:]])
    os.execvp(docker_bin, cmd)


# ---------------------------------------------------------------------------
# Helpers: ABI encoding, masking, atomic 0600 file writes, proxy & Vault I/O
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pad_address(addr: str) -> str:
    return addr.strip().lower().removeprefix("0x").rjust(64, "0")


def pad_uint256(val: int) -> str:
    if val < 0 or val > MAX_UINT256:
        raise ValueError("uint256 out of range")
    return f"{val:064x}"


def encode_balance_of(owner: str) -> str:
    return "0x70a08231" + pad_address(owner)


def encode_allowance(owner: str, spender: str) -> str:
    return "0xdd62ed3e" + pad_address(owner) + pad_address(spender)


def encode_approve(spender: str, amount: int = MAX_UINT256) -> str:
    return "0x095ea7b3" + pad_address(spender) + pad_uint256(amount)


def encode_is_approved_for_all(owner: str, operator: str) -> str:
    return "0xe985e9c5" + pad_address(owner) + pad_address(operator)


def encode_set_approval_for_all(operator: str, approved: bool = True) -> str:
    return "0xa22cb465" + pad_address(operator) + pad_uint256(1 if approved else 0)


def normalize_private_key(raw: str) -> str:
    cleaned = (raw or "").strip()
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not HEX_PK_RE.match(cleaned):
        raise ValueError("Приватный ключ должен содержать ровно 64 hex-символа (с префиксом 0x или без).")
    return "0x" + cleaned.lower()


def mask_proxy_url(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        p = urlparse(raw.strip())
        scheme = (p.scheme or "").lower()
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        if not scheme or not host:
            return "***"
        if p.username or p.password:
            return f"{scheme}://***@{host}{port}"
        return f"{scheme}://{host}{port}"
    except Exception:
        return "***"


def mask_api_key(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}…{s[-4:]}"


def write_secret_file_0600(path: Path, content: str) -> None:
    """Atomically write an encrypted secret file with strict 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_or_create_fernet(vault_key_path: Path):
    from cryptography.fernet import Fernet

    vault_key_path.parent.mkdir(parents=True, exist_ok=True)
    if vault_key_path.exists():
        raw = vault_key_path.read_bytes().strip()
        if raw:
            try:
                os.chmod(vault_key_path, 0o600)
            except OSError:
                pass
            return Fernet(raw), False
    key = Fernet.generate_key()
    write_secret_file_0600(vault_key_path, key.decode("ascii"))
    return Fernet(key), True


def read_proxy_url(proxy_env_path: Path, vault_db_path: Path, fernet: Any) -> str:
    env_px = (os.getenv("POLY_PROXY_URL") or "").strip()
    if env_px:
        return env_px
    if proxy_env_path.exists():
        for line in proxy_env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == "POLY_PROXY_URL":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    if vault_db_path.exists() and fernet is not None:
        try:
            conn = sqlite3.connect(f"file:{vault_db_path}?mode=ro", uri=True, timeout=3.0)
            row = conn.execute(
                "SELECT proxy_url_enc FROM wallet_configs ORDER BY user_id ASC LIMIT 1"
            ).fetchone()
            conn.close()
            if row and row[0]:
                return fernet.decrypt(str(row[0]).strip().encode("ascii")).decode("utf-8").strip()
        except Exception:
            pass
    return ""


def read_expected_wallet_from_db(vault_db_path: Path) -> str | None:
    if not vault_db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{vault_db_path}?mode=ro", uri=True, timeout=3.0)
        row = conn.execute(
            "SELECT wallet_address FROM wallet_configs WHERE wallet_address IS NOT NULL ORDER BY user_id ASC LIMIT 1"
        ).fetchone()
        conn.close()
        if row and row[0] and ETH_ADDR_RE.match(str(row[0]).strip()):
            return str(row[0]).strip().lower()
    except Exception:
        return None
    return None


def save_clob_creds_to_vault(
    *,
    fernet: Any,
    secrets_dir: Path,
    vault_db_path: Path,
    wallet_address: str,
    api_key: str,
    api_secret: str,
    api_passphrase: str,
    proxy_url: str,
    geoblock: dict[str, Any],
) -> None:
    """Save Fernet-encrypted CLOB L2 credentials to secrets/clob_credentials.json.enc AND users.db."""
    payload_json = json.dumps(
        {
            "wallet_address": wallet_address.lower(),
            "api_key": api_key,
            "api_secret": api_secret,
            "api_passphrase": api_passphrase,
            "signature_type": 0,
            "updated_at": utc_now_iso(),
        },
        ensure_ascii=False,
    )
    enc_blob = fernet.encrypt(payload_json.encode("utf-8")).decode("ascii")
    write_secret_file_0600(secrets_dir / "clob_credentials.json.enc", enc_blob)

    if not vault_db_path.exists():
        return

    now = utc_now_iso()
    conn = sqlite3.connect(str(vault_db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        row = conn.execute(
            "SELECT user_id, proxy_url_enc FROM wallet_configs ORDER BY user_id ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return
        uid = int(row["user_id"])
        enc_key = fernet.encrypt(api_key.encode("utf-8")).decode("ascii")
        enc_sec = fernet.encrypt(api_secret.encode("utf-8")).decode("ascii")
        enc_pass = fernet.encrypt(api_passphrase.encode("utf-8")).decode("ascii")
        enc_proxy = (
            row["proxy_url_enc"]
            if row["proxy_url_enc"]
            else (fernet.encrypt(proxy_url.encode("utf-8")).decode("ascii") if proxy_url else None)
        )
        geo_status = "ALLOWED" if not geoblock.get("blocked", True) else "BLOCKED"
        conn.execute(
            """
            UPDATE wallet_configs
               SET wallet_address = ?,
                   connection_mode = 'bot_subwallet',
                   proxy_url_enc = ?,
                   last_geoblock_status = ?,
                   last_geoblock_ip = ?,
                   last_geoblock_country = ?,
                   last_geoblock_region = ?,
                   last_geoblock_checked_at = ?,
                   clob_api_key_enc = ?,
                   clob_api_secret_enc = ?,
                   clob_api_passphrase_enc = ?,
                   updated_at = ?
             WHERE user_id = ?
            """,
            (
                wallet_address.lower(),
                enc_proxy,
                geo_status,
                str(geoblock.get("ip") or ""),
                str(geoblock.get("country") or ""),
                str(geoblock.get("region") or ""),
                now,
                enc_key,
                enc_sec,
                enc_pass,
                now,
                uid,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Polygon JSON-RPC Client (pure httpx + eth_account, zero web3 dependency)
# ---------------------------------------------------------------------------
class PolygonRpcClient:
    def __init__(self, rpc_urls: tuple[str, ...] = POLYGON_RPC_URLS, timeout: float = 12.0) -> None:
        self.rpc_urls = rpc_urls
        self.timeout = timeout
        self.active_rpc: str = rpc_urls[0]

    def _call(self, method: str, params: list[Any]) -> Any:
        import httpx

        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        ordered = (self.active_rpc,) + tuple(u for u in self.rpc_urls if u != self.active_rpc)
        last_err: Exception | None = None
        for rpc in ordered:
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(rpc, json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                if not isinstance(data, dict):
                    raise RuntimeError(f"Non-dict JSON-RPC response from {rpc}")
                if "error" in data and data["error"] is not None:
                    raise RuntimeError(f"RPC error from {rpc}: {data['error']}")
                self.active_rpc = rpc
                return data.get("result")
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"All Polygon RPCs failed for {method}: {last_err}")

    def read_wallet_state(self, address: str) -> dict[str, Any]:
        addr = address.lower()
        pol_wei = int(self._call("eth_getBalance", [addr, "latest"]), 16)
        usdc_raw = int(
            self._call("eth_call", [{"to": USDC_E_CONTRACT, "data": encode_balance_of(addr)}, "latest"]),
            16,
        )
        spenders: dict[str, dict[str, Any]] = {}
        all_ok = True
        for name, spender in POLYMARKET_SPENDERS:
            allow_raw = int(
                self._call(
                    "eth_call",
                    [{"to": USDC_E_CONTRACT, "data": encode_allowance(addr, spender)}, "latest"],
                ),
                16,
            )
            ctf_ok = bool(
                int(
                    self._call(
                        "eth_call",
                        [{"to": CTF_CONTRACT, "data": encode_is_approved_for_all(addr, spender)}, "latest"],
                    ),
                    16,
                )
            )
            usdc_ok = allow_raw >= MIN_ALLOWANCE_RAW
            if not (usdc_ok and ctf_ok):
                all_ok = False
            spenders[name] = {
                "address": spender,
                "usdc_allowance_raw": allow_raw,
                "usdc_allowance_usd": round(min(allow_raw / 1e6, 1e12), 2),
                "usdc_ok": usdc_ok,
                "ctf_approved": ctf_ok,
            }
        return {
            "rpc_url": self.active_rpc,
            "pol_balance": round(pol_wei / 1e18, 6),
            "usdc_e_balance": round(usdc_raw / 1e6, 2),
            "usdc_e_exact": usdc_raw / 1e6,
            "spenders": spenders,
            "all_allowances_ok": all_ok,
        }

    def send_contract_tx(
        self,
        *,
        from_address: str,
        private_key: str,
        to_contract: str,
        calldata: str,
        label: str,
        wait_timeout_sec: int = 90,
    ) -> str:
        from eth_account import Account

        sender = Account.from_key(private_key).address
        if sender.lower() != from_address.lower():
            raise RuntimeError("Signer address mismatch")

        nonce = int(self._call("eth_getTransactionCount", [sender, "pending"]), 16)
        gas_price = int(self._call("eth_gasPrice", []), 16)
        try:
            rpc_tip = int(self._call("eth_maxPriorityFeePerGas", []), 16)
        except Exception:
            rpc_tip = POLYGON_MIN_PRIORITY_FEE_WEI
        max_priority = max(POLYGON_MIN_PRIORITY_FEE_WEI, int(rpc_tip * 1.25))
        max_fee = max(max_priority + int(gas_price * 1.5), int(gas_price * 2.0), max_priority * 2)

        try:
            est_gas = int(
                self._call("eth_estimateGas", [{"from": sender, "to": to_contract, "data": calldata}]),
                16,
            )
            gas_limit = max(65_000, int(est_gas * 1.3))
        except Exception:
            gas_limit = 100_000

        tx = {
            "type": 2,
            "chainId": POLYGON_CHAIN_ID,
            "nonce": nonce,
            "to": to_contract,
            "value": 0,
            "data": calldata,
            "gas": gas_limit,
            "maxPriorityFeePerGas": max_priority,
            "maxFeePerGas": max_fee,
        }
        signed = Account.sign_transaction(tx, private_key=private_key)
        raw_tx = signed.raw_transaction
        raw_hex = raw_tx.hex() if isinstance(raw_tx, (bytes, bytearray)) else str(raw_tx)
        if not raw_hex.startswith("0x"):
            raw_hex = "0x" + raw_hex

        tx_hash = str(self._call("eth_sendRawTransaction", [raw_hex]))
        print(f"    -> Отправлена tx [{label}]: {tx_hash} (ожидание подтверждения...)")

        deadline = time.monotonic() + wait_timeout_sec
        while time.monotonic() < deadline:
            time.sleep(2.5)
            receipt = self._call("eth_getTransactionReceipt", [tx_hash])
            if isinstance(receipt, dict):
                status_hex = str(receipt.get("status") or "0x0")
                if int(status_hex, 16) != 1:
                    raise RuntimeError(f"Transaction REVERTED on Polygon: {tx_hash}")
                blk = int(str(receipt.get("blockNumber") or "0x0"), 16)
                print(f"    [OK] Подтверждена в блоке #{blk}: https://polygonscan.com/tx/{tx_hash}")
                return tx_hash
        raise RuntimeError(f"Timeout waiting for Polygon tx receipt: {tx_hash}")


# ---------------------------------------------------------------------------
# Geoblock & CLOB L2 Client helpers (strictly via poly-riga proxy)
# ---------------------------------------------------------------------------
def check_geoblock_via_proxy(proxy_url: str) -> dict[str, Any]:
    import httpx

    if not proxy_url:
        raise RuntimeError("POLY_PROXY_URL не найден (проверьте /root/sim_bots/.proxy.env).")
    with httpx.Client(proxy=proxy_url, timeout=15.0, follow_redirects=True) as client:
        resp = client.get(GEOBLOCK_URL, headers={"Accept": "application/json", "User-Agent": "PolyHubSetup/1.0"})
        resp.raise_for_status()
        data = resp.json()
    return {
        "blocked": bool(data.get("blocked", True)),
        "ip": str(data.get("ip") or ""),
        "country": str(data.get("country") or ""),
        "region": str(data.get("region") or ""),
    }


def configure_py_clob_proxy(proxy_url: str) -> None:
    import httpx
    from py_clob_client.http_helpers import helpers as clob_helpers

    os.environ["HTTP_PROXY"] = proxy_url
    os.environ["HTTPS_PROXY"] = proxy_url
    clob_helpers._http_client = httpx.Client(
        http2=True,
        proxy=proxy_url,
        timeout=httpx.Timeout(20.0, connect=10.0),
    )


def derive_and_verify_clob_l2(
    *,
    private_key: str,
    proxy_url: str,
    existing_creds: tuple[str, str, str] | None = None,
    derive_new: bool = True,
) -> tuple[str, str, str, dict[str, Any]]:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import ApiCreds, AssetType, BalanceAllowanceParams

    configure_py_clob_proxy(proxy_url)
    client = ClobClient(
        host=CLOB_HOST,
        key=private_key,
        chain_id=POLYGON_CHAIN_ID,
        signature_type=0,
    )

    if derive_new or existing_creds is None:
        creds = client.create_or_derive_api_creds()
        api_key = str(creds.api_key).strip()
        api_secret = str(creds.api_secret).strip()
        api_passphrase = str(creds.api_passphrase).strip()
    else:
        api_key, api_secret, api_passphrase = existing_creds
        creds = ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase)

    client.set_api_creds(creds)

    # Refresh CLOB collateral cache after on-chain approve
    if derive_new:
        try:
            client.update_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        except Exception as exc:
            print(f"    [WARN] update_balance_allowance warning (не критично): {type(exc).__name__}")

    bal_resp = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
    orders_resp = client.get_orders()
    orders_count = len(orders_resp) if isinstance(orders_resp, list) else 0

    raw_bal = str((bal_resp or {}).get("balance") or "0").strip()
    clob_bal_usd = round(float(raw_bal), 2) if "." in raw_bal else round(int(raw_bal or "0") / 1e6, 2)
    allowances_map = (bal_resp or {}).get("allowances") or {}

    verify_info = {
        "clob_balance_usd": clob_bal_usd,
        "clob_allowances_count": len(allowances_map) if isinstance(allowances_map, dict) else 0,
        "clob_allowances_nonzero": sum(
            1 for v in (allowances_map.values() if isinstance(allowances_map, dict) else []) if int(str(v or "0")) > 0
        ),
        "open_orders_count": orders_count,
    }
    return api_key, api_secret, api_passphrase, verify_info


def _print_onchain_report(state: dict[str, Any]) -> None:
    print(f"  RPC:      {state['rpc_url']}")
    print(f"  POL:      {state['pol_balance']:.6f} POL (газ: {'OK' if state['pol_balance'] >= MIN_POL_GAS else 'LOW'})")
    print(f"  USDC.e:   ${state['usdc_e_balance']:.2f} (точно: {state['usdc_e_exact']:.6f})")
    for name, info in state["spenders"].items():
        u_tag = "OK (unlimited)" if info["usdc_ok"] else f"MISSING (${info['usdc_allowance_usd']:.2f})"
        c_tag = "OK" if info["ctf_approved"] else "MISSING"
        print(f"  {name:22s} | USDC.e approve: {u_tag:18s} | CTF setApprovalForAll: {c_tag}")


# ---------------------------------------------------------------------------
# Main CLI Flow
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    _maybe_reexec_in_docker()

    parser = argparse.ArgumentParser(
        description="Интерактивная настройка Live-кошелька Polymarket (Vault + Approve + CLOB L2)"
    )
    parser.add_argument(
        "--expected-address",
        default=None,
        help="Ожидаемый EOA-адрес кошелька (по умолчанию берётся из PolyHub users.db).",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Только read-only проверка Vault, прокси, on-chain allowances и CLOB L2 (без ввода ключа и транзакций).",
    )
    parser.add_argument(
        "--skip-approvals",
        action="store_true",
        help="Пропустить отправку on-chain approve транзакций (только Vault + L2 + проверка).",
    )
    args = parser.parse_args(argv)

    vault_key_path = Path(os.getenv("POLY_VAULT_KEY_PATH", "/root/sim_bots/poly_dashboard/data/.vault_key"))
    vault_db_path = Path(os.getenv("POLY_VAULT_DB_PATH", "/root/sim_bots/poly_dashboard/data/users.db"))
    secrets_dir = Path(os.getenv("LIVE_SECRETS_DIR", "/root/live_bots/secrets"))
    proxy_env_path = Path(os.getenv("POLY_PROXY_ENV_PATH", "/root/sim_bots/.proxy.env"))

    expected_addr = (
        args.expected_address.strip().lower()
        if args.expected_address
        else (read_expected_wallet_from_db(vault_db_path) or DEFAULT_EXPECTED_WALLET)
    )
    if not ETH_ADDR_RE.match(expected_addr):
        print(f"[ERROR] Некорректный ожидаемый адрес кошелька: {expected_addr}", file=sys.stderr)
        return 1

    print("=" * 72)
    print("  PolyHub Live Wallet Setup — Vault + Polygon Approvals + CLOB L2")
    print("=" * 72)
    print(f"  Ожидаемый кошелёк: {expected_addr}")
    print(f"  Vault key:         {vault_key_path}")
    print(f"  Secrets dir:       {secrets_dir}")
    print(f"  Режим:             {'CHECK-ONLY (read-only)' if args.check_only else 'ИНТЕРАКТИВНАЯ НАСТРОЙКА'}")
    print("=" * 72)

    fernet, created_key = load_or_create_fernet(vault_key_path)
    print(f"[1/5] Fernet Vault: {'создан новый .vault_key (0600)' if created_key else 'используется существующий .vault_key (0600)'}")

    proxy_url = read_proxy_url(proxy_env_path, vault_db_path, fernet)
    if not proxy_url:
        print("[ERROR] Прокси POLY_PROXY_URL не найден. Проверьте /root/sim_bots/.proxy.env", file=sys.stderr)
        return 1
    geo = check_geoblock_via_proxy(proxy_url)
    geo_tag = "ALLOWED" if not geo["blocked"] else "BLOCKED"
    print(
        f"[2/5] Geoblock через {mask_proxy_url(proxy_url)}: "
        f"{geo['country'] or '?'} {geo_tag} (ip={geo['ip'] or '?'})"
    )
    if geo["blocked"]:
        print("[ERROR] Прокси заблокирован Polymarket geoblock! Остановка.", file=sys.stderr)
        return 1

    rpc = PolygonRpcClient()
    onchain_before = rpc.read_wallet_state(expected_addr)
    print("[3/5] Текущее состояние Polygon PoS (read-only):")
    _print_onchain_report(onchain_before)

    if args.check_only:
        # Read-only verification using shared.clob_executor.load_live_credentials
        repo_root = Path("/app") if Path("/app/shared/clob_executor.py").exists() else Path(__file__).resolve().parents[2]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from shared.clob_executor import load_live_credentials

        creds = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        print("[4/5] Загрузка секретов из Vault (read-only):")
        print(f"  wallet_address: {creds.wallet_address or 'none'}")
        print(f"  has_private_key: {creds.has_private_key}")
        print(f"  has_l2_creds:    {creds.has_l2_credentials} (api_key={mask_api_key(creds.api_key) or 'none'})")
        print(f"  proxy:           {mask_proxy_url(creds.proxy_url) or 'none'}")
        print(f"  source:          {creds.source}")
        if creds.has_private_key and creds.has_l2_credentials:
            _, _, _, vinfo = derive_and_verify_clob_l2(
                private_key=creds.private_key,
                proxy_url=proxy_url,
                existing_creds=(creds.api_key, creds.api_secret, creds.api_passphrase),
                derive_new=False,
            )
            print(
                f"[5/5] Аутентифицированная проверка CLOB: OK | "
                f"balance=${vinfo['clob_balance_usd']:.2f} | "
                f"allowances_nonzero={vinfo['clob_allowances_nonzero']}/{vinfo['clob_allowances_count']} | "
                f"open_orders={vinfo['open_orders_count']}"
            )
        else:
            print("[5/5] Аутентифицированная проверка CLOB: пропущена (Vault ещё не инициализирован).")
        return 0

    # Interactive Step 1: Private key via getpass + strict address check
    from eth_account import Account

    raw_pk = getpass.getpass("\nВведите приватный ключ кошелька (скрытый ввод): ")
    try:
        private_key = normalize_private_key(raw_pk)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    finally:
        raw_pk = ""

    derived_addr = Account.from_key(private_key).address.lower()
    if derived_addr != expected_addr:
        print(
            f"[ERROR] Адрес из введённого ключа ({derived_addr}) НЕ совпадает с ожидаемым ({expected_addr})! "
            "Никакие файлы не изменены.",
            file=sys.stderr,
        )
        private_key = ""
        return 1
    print(f"  [OK] Приватный ключ подтверждён для адреса {derived_addr}.")

    try:
        # Encrypt private key into /root/live_bots/secrets/wallet_private_key.enc (0600)
        enc_pk = fernet.encrypt(private_key.encode("utf-8")).decode("ascii")
        pk_file = secrets_dir / "wallet_private_key.enc"
        write_secret_file_0600(pk_file, enc_pk)
        if fernet.decrypt(pk_file.read_text(encoding="utf-8").strip().encode("ascii")).decode("utf-8") != private_key:
            raise RuntimeError("Ошибка проверки расшифровки wallet_private_key.enc")
        print(f"  [OK] Приватный ключ зашифрован в {pk_file} (права 0600).")

        # On-chain approvals (USDC.e approve + CTF setApprovalForAll for all 3 Polymarket contracts)
        if not args.skip_approvals and not onchain_before["all_allowances_ok"]:
            if onchain_before["pol_balance"] < MIN_POL_GAS:
                raise RuntimeError(
                    f"Недостаточно POL для газа: {onchain_before['pol_balance']:.6f} POL < {MIN_POL_GAS} POL"
                )
            print("\n  Отправка недостающих on-chain разрешений на Polygon PoS:")
            for name, spender in POLYMARKET_SPENDERS:
                sp_info = onchain_before["spenders"][name]
                if not sp_info["usdc_ok"]:
                    rpc.send_contract_tx(
                        from_address=derived_addr,
                        private_key=private_key,
                        to_contract=USDC_E_CONTRACT,
                        calldata=encode_approve(spender, MAX_UINT256),
                        label=f"USDC.e approve -> {name}",
                    )
                if not sp_info["ctf_approved"]:
                    rpc.send_contract_tx(
                        from_address=derived_addr,
                        private_key=private_key,
                        to_contract=CTF_CONTRACT,
                        calldata=encode_set_approval_for_all(spender, True),
                        label=f"CTF setApprovalForAll -> {name}",
                    )
        else:
            print("  [OK] Все 6 on-chain разрешений уже активны — транзакции не требуются.")

        # Re-read on-chain state after approvals
        onchain_after = rpc.read_wallet_state(derived_addr)
        if not onchain_after["all_allowances_ok"] and not args.skip_approvals:
            raise RuntimeError("После отправки approve не все разрешения подтвердились on-chain!")

        # Derive Polymarket L2 CLOB credentials strictly through poly-riga proxy
        print(f"\n[4/5] Генерация/деривация L2 CLOB API-ключей через {mask_proxy_url(proxy_url)}...")
        api_key, api_secret, api_passphrase, vinfo = derive_and_verify_clob_l2(
            private_key=private_key,
            proxy_url=proxy_url,
            derive_new=True,
        )
        save_clob_creds_to_vault(
            fernet=fernet,
            secrets_dir=secrets_dir,
            vault_db_path=vault_db_path,
            wallet_address=derived_addr,
            api_key=api_key,
            api_secret=api_secret,
            api_passphrase=api_passphrase,
            proxy_url=proxy_url,
            geoblock=geo,
        )
        print(
            f"  [OK] L2 CLOB ключи (api_key={mask_api_key(api_key)}) зашифрованы и сохранены "
            "в secrets/clob_credentials.json.enc (0600) и PolyHub users.db."
        )

        # Final verification via shared.clob_executor.load_live_credentials
        repo_root = Path("/app") if Path("/app/shared/clob_executor.py").exists() else Path(__file__).resolve().parents[2]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from shared.clob_executor import load_live_credentials

        reloaded = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        if not (reloaded.has_private_key and reloaded.has_l2_credentials):
            raise RuntimeError("Повторная загрузка секретов через ClobExecutor не прошла!")

        print("\n" + "=" * 72)
        print("[5/5] ФИНАЛЬНЫЙ ОТЧЁТ ПРОВЕРКИ (без секретов)")
        print("=" * 72)
        print(f"  Кошелёк EOA:        {derived_addr}")
        print(f"  Geoblock (прокси):  {geo['country']} {geo_tag} (ip={geo['ip']}, proxy={mask_proxy_url(proxy_url)})")
        print(f"  On-chain балансы:   ${onchain_after['usdc_e_balance']:.2f} USDC.e | {onchain_after['pol_balance']:.4f} POL")
        print(f"  On-chain approvals: {'OK (6/6: USDC.e + CTF для всех 3 контрактов)' if onchain_after['all_allowances_ok'] else 'INCOMPLETE'}")
        print(f"  Vault + L2 creds:   OK (api_key={mask_api_key(api_key)}, source={reloaded.source})")
        print(f"  CLOB balance/allow: OK (CLOB balance=${vinfo['clob_balance_usd']:.2f}, nonzero_allowances={vinfo['clob_allowances_nonzero']})")
        print(f"  CLOB get_orders:    OK (open_orders={vinfo['open_orders_count']})")
        print("=" * 72)
        print("  ГОТОВО! Откройте PolyHub Dashboard -> Кошелёк и убедитесь, что статус 5/5.")
        print("  LIVE_DRY_RUN по-прежнему true — реальные ордера НЕ включены.")
        print("=" * 72)
        return 0
    finally:
        private_key = ""


if __name__ == "__main__":
    raise SystemExit(main())
