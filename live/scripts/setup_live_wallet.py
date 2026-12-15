#!/usr/bin/env python3
"""Interactive SSH setup CLI for Polymarket CLOB V2 Live Wallet (Vault + pUSD Wrap + V2 Approvals + L2).

Run directly by the wallet owner over SSH on equicore-server:
    python3 /root/live_bots/scripts/setup_live_wallet.py

Read-only verification mode (no private key prompt, no on-chain writes):
    python3 /root/live_bots/scripts/setup_live_wallet.py --check-only

CLOB V2 migration mode using already-initialized Vault key (wraps USDC.e -> pUSD 1:1 with $1 canary,
grants pUSD + CTF V2/V3 allowances, refreshes CLOB balance/allowance cache):
    python3 /root/live_bots/scripts/setup_live_wallet.py --migrate-v2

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
import base64
import getpass
import hashlib
import hmac
import importlib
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
# Constants (Polygon Mainnet — Chain ID 137, Polymarket CLOB V2 / pUSD)
# ---------------------------------------------------------------------------
POLYGON_CHAIN_ID = 137
DEFAULT_EXPECTED_WALLET = "0x5515e4eaedfc468649111dc530bd47f16ade944e"
DEFAULT_DOCKER_IMAGE = "live_bots-live_poly_copy"

USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
PUSD_CONTRACT = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
COLLATERAL_ONRAMP_CONTRACT = "0x93070a847efEf7F70739046A929D47a521F5B8ee"
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
POSITION_MANAGER_CONTRACT = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
DEPOSIT_WALLET_FACTORY = "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07"
DEPOSIT_WALLET_BEACON = "0x7A18EDfe055488A3128f01F563e5B479D92ffc3a"
RELAYER_URL = "https://relayer-v2.polymarket.com"

POLYMARKET_SPENDERS: tuple[tuple[str, str], ...] = (
    ("CTF Exchange V2", "0xE111180000d2663C0091e4f400237545B87B996B"),
    ("NegRisk CTF Exchange V2", "0xe2222d279d744050d28e00520010520000310F59"),
    ("Exchange V3", "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"),
    ("NegRisk Adapter", "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"),
)

# Exact Polymarket CLOB V2 Deposit Wallet trading contracts (per Polymarket/py-sdk)
DEPOSIT_WALLET_ERC20_APPROVALS: tuple[tuple[str, str], ...] = (
    ("CTFExchangeV2", "0xE111180000d2663C0091e4f400237545B87B996B"),
    ("NegRiskCtfExchangeV2", "0xe2222d279d744050d28e00520010520000310F59"),
    ("ExchangeV3", "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"),
    ("CollateralAdapter", "0xAdA100Db00Ca00073811820692005400218FcE1f"),
    ("NegRiskCollateralAdapter", "0xadA2005600Dec949baf300f4C6120000bDB6eAab"),
    ("ProtocolV2Router", "0x12121212006e4CD160D18e3f00711DA5c3372600"),
)
DEPOSIT_WALLET_ERC1155_APPROVALS: tuple[tuple[str, str, str], ...] = (
    ("CTF->CTFExchangeV2", CTF_CONTRACT, "0xE111180000d2663C0091e4f400237545B87B996B"),
    ("CTF->NegRiskCtfExchangeV2", CTF_CONTRACT, "0xe2222d279d744050d28e00520010520000310F59"),
    ("CTF->CollateralAdapter", CTF_CONTRACT, "0xAdA100Db00Ca00073811820692005400218FcE1f"),
    ("CTF->NegRiskCollateralAdapter", CTF_CONTRACT, "0xadA2005600Dec949baf300f4C6120000bDB6eAab"),
    ("CTF->AutoRedeemOperator", CTF_CONTRACT, "0xa1200000d0002264C9a1698e001292D00E1b00af"),
    ("CTF->BinaryModule", CTF_CONTRACT, "0x1000008dD9001B968442c1000017eaE6E0dA00Ba"),
    ("CTF->NegRiskModule", CTF_CONTRACT, "0x200000900045e3B6259600682756002200028933"),
    ("PosMgr->ProtocolV2Router", POSITION_MANAGER_CONTRACT, "0x12121212006e4CD160D18e3f00711DA5c3372600"),
    ("PosMgr->ExchangeV3", POSITION_MANAGER_CONTRACT, "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"),
    ("PosMgr->AutoRedeemOperator", POSITION_MANAGER_CONTRACT, "0xa1200000d0002264C9a1698e001292D00E1b00af"),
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
MIN_ALLOWANCE_RAW = 1_000_000 * 10**6  # $1,000,000 collateral threshold
MIN_POL_GAS = 0.05
POLYGON_MIN_PRIORITY_FEE_WEI = 35 * 10**9  # 35 Gwei (above Polygon PoS 25-30 Gwei floor)
CANARY_WRAP_RAW = 1_000_000  # $1.00 canary wrap before wrapping remaining USDC.e

ETH_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
HEX_PK_RE = re.compile(r"^[0-9a-fA-F]{64}$")


# ---------------------------------------------------------------------------
# Auto-reexec inside live_bots-live_poly_copy Docker image if host lacks deps
# ---------------------------------------------------------------------------
def _deps_available() -> bool:
    for mod in ("cryptography", "httpx", "eth_account"):
        try:
            __import__(mod)
        except ImportError:
            return False
    for sdk in ("py_clob_client_v2", "py_clob_client"):
        try:
            __import__(sdk)
            return True
        except ImportError:
            continue
    return False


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


def encode_wrap(asset: str, to: str, amount: int) -> str:
    """ABI calldata for CollateralOnramp.wrap(address _asset, address _to, uint256 _amount) -> selector 0x62355638."""
    return "0x62355638" + pad_address(asset) + pad_address(to) + pad_uint256(amount)


def encode_transfer(to: str, amount: int) -> str:
    """ABI calldata for ERC-20 transfer(address to, uint256 amount) -> selector 0xa9059cbb."""
    return "0xa9059cbb" + pad_address(to) + pad_uint256(amount)


def encode_predict_deposit_wallet(eoa_address: str) -> str:
    """ABI calldata for DepositWalletFactory.predictWalletAddress(bytes32 _id) -> selector 0x04f1d3c7."""
    return "0x04f1d3c7" + pad_address(eoa_address)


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
    funder_address: str = "",
    signature_type: int | None = None,
) -> None:
    """Save Fernet-encrypted CLOB L2 credentials to secrets/clob_credentials.json.enc AND users.db."""
    eff_sig_type = (
        int(signature_type)
        if signature_type is not None
        else (3 if funder_address and funder_address.lower() != wallet_address.lower() else 0)
    )
    payload_dict: dict[str, Any] = {
        "wallet_address": wallet_address.lower(),
        "api_key": api_key,
        "api_secret": api_secret,
        "api_passphrase": api_passphrase,
        "signature_type": eff_sig_type,
        "updated_at": utc_now_iso(),
    }
    if funder_address:
        payload_dict["funder_address"] = funder_address.lower()
    payload_json = json.dumps(payload_dict, ensure_ascii=False)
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
        pusd_raw = int(
            self._call("eth_call", [{"to": PUSD_CONTRACT, "data": encode_balance_of(addr)}, "latest"]),
            16,
        )
        onramp_allow_raw = int(
            self._call(
                "eth_call",
                [{"to": USDC_E_CONTRACT, "data": encode_allowance(addr, COLLATERAL_ONRAMP_CONTRACT)}, "latest"],
            ),
            16,
        )
        spenders: dict[str, dict[str, Any]] = {}
        all_ok = True
        for name, spender in POLYMARKET_SPENDERS:
            pusd_allow_raw = int(
                self._call(
                    "eth_call",
                    [{"to": PUSD_CONTRACT, "data": encode_allowance(addr, spender)}, "latest"],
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
            pusd_ok = pusd_allow_raw >= MIN_ALLOWANCE_RAW
            if not (pusd_ok and ctf_ok):
                all_ok = False
            spenders[name] = {
                "address": spender,
                "pusd_allowance_raw": pusd_allow_raw,
                "pusd_allowance_usd": round(min(pusd_allow_raw / 1e6, 1e12), 2),
                "pusd_ok": pusd_ok,
                "ctf_approved": ctf_ok,
            }
        return {
            "rpc_url": self.active_rpc,
            "pol_balance": round(pol_wei / 1e18, 6),
            "usdc_e_raw": usdc_raw,
            "usdc_e_balance": round(usdc_raw / 1e6, 2),
            "usdc_e_exact": usdc_raw / 1e6,
            "pusd_raw": pusd_raw,
            "pusd_balance": round(pusd_raw / 1e6, 2),
            "pusd_exact": pusd_raw / 1e6,
            "onramp_allowance_raw": onramp_allow_raw,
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
            gas_limit = max(65_000, int(est_gas * 1.35))
        except Exception:
            gas_limit = 160_000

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


def wrap_usdce_to_pusd_with_canary(
    *,
    rpc: PolygonRpcClient,
    wallet_address: str,
    private_key: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Wrap any available USDC.e 1:1 into pUSD via CollateralOnramp (using a $1.00 canary tx first)."""
    usdc_raw = int(state["usdc_e_raw"])
    if usdc_raw <= 0:
        print("  [OK] USDC.e баланс = 0 — оборачивание в pUSD не требуется.")
        return state

    if state["pol_balance"] < MIN_POL_GAS:
        raise RuntimeError(f"Недостаточно POL для газа: {state['pol_balance']:.6f} POL < {MIN_POL_GAS} POL")

    if int(state["onramp_allowance_raw"]) < usdc_raw:
        rpc.send_contract_tx(
            from_address=wallet_address,
            private_key=private_key,
            to_contract=USDC_E_CONTRACT,
            calldata=encode_approve(COLLATERAL_ONRAMP_CONTRACT, MAX_UINT256),
            label="USDC.e approve -> CollateralOnramp",
        )

    # Canary $1.00 wrap first when wrapping > $1.00 to confirm exact 1:1 mint before wrapping full amount
    if usdc_raw > CANARY_WRAP_RAW:
        pusd_before = int(state["pusd_raw"])
        rpc.send_contract_tx(
            from_address=wallet_address,
            private_key=private_key,
            to_contract=COLLATERAL_ONRAMP_CONTRACT,
            calldata=encode_wrap(USDC_E_CONTRACT, wallet_address, CANARY_WRAP_RAW),
            label="Canary wrap $1.00 USDC.e -> pUSD",
        )
        mid_state = rpc.read_wallet_state(wallet_address)
        delta_pusd = int(mid_state["pusd_raw"]) - pusd_before
        if delta_pusd != CANARY_WRAP_RAW:
            raise RuntimeError(
                f"Canary wrap mismatch: expected +{CANARY_WRAP_RAW} pUSD, got +{delta_pusd}! Aborting remaining wrap."
            )
        print("    [OK] Canary wrap 1:1 подтверждён (+1.000000 pUSD). Оборачиваем остаток...")
        rem_raw = int(mid_state["usdc_e_raw"])
        if rem_raw > 0:
            rpc.send_contract_tx(
                from_address=wallet_address,
                private_key=private_key,
                to_contract=COLLATERAL_ONRAMP_CONTRACT,
                calldata=encode_wrap(USDC_E_CONTRACT, wallet_address, rem_raw),
                label=f"Wrap ${rem_raw / 1e6:.2f} USDC.e -> pUSD",
            )
    else:
        rpc.send_contract_tx(
            from_address=wallet_address,
            private_key=private_key,
            to_contract=COLLATERAL_ONRAMP_CONTRACT,
            calldata=encode_wrap(USDC_E_CONTRACT, wallet_address, usdc_raw),
            label=f"Wrap ${usdc_raw / 1e6:.2f} USDC.e -> pUSD",
        )

    return rpc.read_wallet_state(wallet_address)


def approve_v2_spenders(
    *,
    rpc: PolygonRpcClient,
    wallet_address: str,
    private_key: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Grant pUSD approve and CTF setApprovalForAll for all 4 Polymarket CLOB V2/V3 contracts."""
    if state["all_allowances_ok"]:
        print("  [OK] Все V2/V3 разрешения (pUSD + CTF) уже активны — транзакции не требуются.")
        return state

    if state["pol_balance"] < MIN_POL_GAS:
        raise RuntimeError(f"Недостаточно POL для газа: {state['pol_balance']:.6f} POL < {MIN_POL_GAS} POL")

    print("\n  Отправка недостающих V2/V3 on-chain разрешений на Polygon PoS:")
    for name, spender in POLYMARKET_SPENDERS:
        sp_info = state["spenders"][name]
        if not sp_info["pusd_ok"]:
            rpc.send_contract_tx(
                from_address=wallet_address,
                private_key=private_key,
                to_contract=PUSD_CONTRACT,
                calldata=encode_approve(spender, MAX_UINT256),
                label=f"pUSD approve -> {name}",
            )
        if not sp_info["ctf_approved"]:
            rpc.send_contract_tx(
                from_address=wallet_address,
                private_key=private_key,
                to_contract=CTF_CONTRACT,
                calldata=encode_set_approval_for_all(spender, True),
                label=f"CTF setApprovalForAll -> {name}",
            )
    return rpc.read_wallet_state(wallet_address)


# ---------------------------------------------------------------------------
# Geoblock & CLOB V2 Client helpers (strictly via poly-riga proxy)
# ---------------------------------------------------------------------------
def check_geoblock_via_proxy(proxy_url: str) -> dict[str, Any]:
    import httpx

    if not proxy_url:
        raise RuntimeError("POLY_PROXY_URL не найден (проверьте /root/sim_bots/.proxy.env).")
    with httpx.Client(proxy=proxy_url, timeout=15.0, follow_redirects=True) as client:
        resp = client.get(GEOBLOCK_URL, headers={"Accept": "application/json", "User-Agent": "PolyHubSetup/2.0"})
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

    os.environ["HTTP_PROXY"] = proxy_url
    os.environ["HTTPS_PROXY"] = proxy_url
    for mod_name in ("py_clob_client_v2.http_helpers.helpers", "py_clob_client.http_helpers.helpers"):
        try:
            clob_helpers = importlib.import_module(mod_name)
            clob_helpers._http_client = httpx.Client(
                http2=True,
                proxy=proxy_url,
                timeout=httpx.Timeout(20.0, connect=10.0),
            )
        except Exception:
            continue


def _import_clob_sdk():
    try:
        from py_clob_client_v2 import ApiCreds, AssetType, BalanceAllowanceParams, ClobClient

        return ClobClient, ApiCreds, AssetType, BalanceAllowanceParams, "v2"
    except ImportError:
        from py_clob_client.client import ClobClient
        from py_clob_client.clob_types import ApiCreds, AssetType, BalanceAllowanceParams

        return ClobClient, ApiCreds, AssetType, BalanceAllowanceParams, "v1"


def _build_relayer_builder_headers(
    builder_creds: dict[str, str],
    method: str,
    path: str,
    body: str | None = None,
) -> dict[str, str]:
    ts = str(int(time.time()))
    msg = ts + method.upper() + path + (body or "")
    sec_bytes = base64.urlsafe_b64decode(builder_creds["secret"])
    sig = base64.urlsafe_b64encode(
        hmac.new(sec_bytes, msg.encode("utf-8"), hashlib.sha256).digest()
    ).decode("utf-8")
    return {
        "POLY_BUILDER_API_KEY": builder_creds["key"],
        "POLY_BUILDER_PASSPHRASE": builder_creds["passphrase"],
        "POLY_BUILDER_SIGNATURE": sig,
        "POLY_BUILDER_TIMESTAMP": ts,
        "Content-Type": "application/json",
    }


def load_builder_creds(*, fernet: Any, secrets_dir: Path) -> dict[str, str] | None:
    bfile = secrets_dir / "builder_credentials.json.enc"
    if not bfile.exists():
        return None
    raw = fernet.decrypt(bfile.read_bytes().strip()).decode("utf-8")
    data = json.loads(raw)
    if isinstance(data, dict) and data.get("key") and data.get("secret") and data.get("passphrase"):
        return {
            "key": str(data["key"]),
            "secret": str(data["secret"]),
            "passphrase": str(data["passphrase"]),
        }
    return None


def predict_deposit_wallet_address(rpc: PolygonRpcClient, eoa_address: str) -> str:
    res = rpc._call(
        "eth_call",
        [{"to": DEPOSIT_WALLET_FACTORY, "data": encode_predict_deposit_wallet(eoa_address)}, "latest"],
    )
    if not isinstance(res, str) or len(res) < 42:
        raise RuntimeError(f"Failed to predict Deposit Wallet address: {res}")
    return ("0x" + res[-40:]).lower()


def read_deposit_wallet_owner(rpc: PolygonRpcClient, deposit_wallet: str) -> tuple[bool, str]:
    code = str(rpc._call("eth_getCode", [deposit_wallet, "latest"]) or "0x")
    if len(code) <= 2:
        return False, ""
    owner_hex = str(rpc._call("eth_call", [{"to": deposit_wallet, "data": "0x8da5cb5b"}, "latest"]) or "")
    if len(owner_hex) < 42:
        return True, ""
    return True, ("0x" + owner_hex[-40:]).lower()


def submit_deposit_wallet_batch(
    *,
    rpc: PolygonRpcClient,
    private_key: str,
    eoa_address: str,
    deposit_wallet: str,
    builder_creds: dict[str, str],
    proxy_url: str,
    calls: list[tuple[str, int, str]],
    metadata: str,
) -> str:
    """Sign an EIP-712 DepositWallet Batch and submit gaslessly through Polymarket Relayer V2."""
    import httpx
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils import to_checksum_address

    acct = Account.from_key(private_key)
    eoa_cs = to_checksum_address(eoa_address)
    dep_cs = to_checksum_address(deposit_wallet)
    factory_cs = to_checksum_address(DEPOSIT_WALLET_FACTORY)

    with httpx.Client(proxy=proxy_url, timeout=25.0) as hc:
        r_nonce = hc.get(f"{RELAYER_URL}/nonce?address={eoa_cs}&type=WALLET")
        r_nonce.raise_for_status()
        relayer_nonce = int(r_nonce.json()["nonce"])
        # nonce() selector = 0xaffed0e0
        onchain_nonce = int(
            str(rpc._call("eth_call", [{"to": dep_cs, "data": "0xaffed0e0"}, "latest"]) or "0x0"),
            16,
        )
        nonce_int = max(relayer_nonce, onchain_nonce)
        deadline_int = int(time.time()) + 600
        typed = {
            "domain": {
                "chainId": POLYGON_CHAIN_ID,
                "name": "DepositWallet",
                "verifyingContract": dep_cs,
                "version": "1",
            },
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "Batch": [
                    {"name": "wallet", "type": "address"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                    {"name": "calls", "type": "Call[]"},
                ],
                "Call": [
                    {"name": "target", "type": "address"},
                    {"name": "value", "type": "uint256"},
                    {"name": "data", "type": "bytes"},
                ],
            },
            "primaryType": "Batch",
            "message": {
                "wallet": dep_cs,
                "nonce": nonce_int,
                "deadline": deadline_int,
                "calls": [
                    {
                        "target": to_checksum_address(t),
                        "value": int(v),
                        "data": bytes.fromhex(d.removeprefix("0x")),
                    }
                    for t, v, d in calls
                ],
            },
        }
        sig = "0x" + acct.sign_message(encode_typed_data(full_message=typed)).signature.hex()
        payload = {
            "type": "WALLET",
            "from": eoa_cs,
            "to": factory_cs,
            "nonce": str(nonce_int),
            "signature": sig,
            "metadata": metadata,
            "depositWalletParams": {
                "depositWallet": dep_cs,
                "deadline": str(deadline_int),
                "calls": [
                    {"target": to_checksum_address(t), "value": str(v), "data": d}
                    for t, v, d in calls
                ],
            },
        }
        body_str = json.dumps(payload, separators=(",", ":"))
        hdrs = _build_relayer_builder_headers(builder_creds, "POST", "/submit", body_str)
        r_sub = hc.post(f"{RELAYER_URL}/submit", content=body_str, headers=hdrs)
        r_sub.raise_for_status()
        sub = r_sub.json()
        tx_id = sub.get("transactionID") or sub.get("transaction_id")
        tx_hash = str(sub.get("transactionHash") or "")
        for _ in range(45):
            time.sleep(2.0)
            rows = hc.get(f"{RELAYER_URL}/transaction?id={tx_id}").json()
            st = rows[0].get("state") if isinstance(rows, list) and rows else str(rows)
            tx_hash = str((rows[0].get("transactionHash") if isinstance(rows, list) and rows else tx_hash) or tx_hash)
            if st in ("STATE_CONFIRMED", "STATE_MINED"):
                return tx_hash
            if st in ("STATE_FAILED", "STATE_INVALID"):
                raise RuntimeError(f"Relayer transaction failed ({st}): {tx_id}")
        raise RuntimeError(f"Relayer timeout waiting for transaction {tx_id}")


def derive_and_verify_clob_l2(
    *,
    private_key: str,
    proxy_url: str,
    existing_creds: tuple[str, str, str] | None = None,
    derive_new: bool = True,
    refresh_allowance: bool = True,
    funder_address: str = "",
    signature_type: int = 0,
) -> tuple[str, str, str, dict[str, Any]]:
    ClobClient, ApiCreds, AssetType, BalanceAllowanceParams, sdk_ver = _import_clob_sdk()

    configure_py_clob_proxy(proxy_url)
    kwargs: dict[str, Any] = {
        "host": CLOB_HOST,
        "key": private_key,
        "chain_id": POLYGON_CHAIN_ID,
        "signature_type": int(signature_type),
    }
    if funder_address:
        try:
            from eth_utils import to_checksum_address

            kwargs["funder"] = to_checksum_address(funder_address)
        except Exception:
            kwargs["funder"] = funder_address
    client = ClobClient(**kwargs)

    if derive_new or existing_creds is None:
        derive_fn = getattr(client, "create_or_derive_api_key", None) or getattr(
            client, "create_or_derive_api_creds"
        )
        creds = derive_fn()
        api_key = str(creds.api_key).strip()
        api_secret = str(creds.api_secret).strip()
        api_passphrase = str(creds.api_passphrase).strip()
    else:
        api_key, api_secret, api_passphrase = existing_creds
        creds = ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase)

    client.set_api_creds(creds)

    bal_params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=int(signature_type))
    if refresh_allowance:
        try:
            client.update_balance_allowance(bal_params)
        except Exception as exc:
            print(f"    [WARN] update_balance_allowance warning: {type(exc).__name__}")

    bal_resp = client.get_balance_allowance(bal_params)
    orders_fn = getattr(client, "get_open_orders", None) or getattr(client, "get_orders")
    orders_resp = orders_fn()
    orders_count = len(orders_resp) if isinstance(orders_resp, list) else 0

    raw_bal = str((bal_resp or {}).get("balance") or "0").strip()
    clob_bal_usd = round(float(raw_bal), 2) if "." in raw_bal else round(int(raw_bal or "0") / 1e6, 2)
    allowances_map = (bal_resp or {}).get("allowances") or {}
    nonzero_cnt = 0
    if isinstance(allowances_map, dict):
        for v in allowances_map.values():
            try:
                if int(str(v or "0").strip()) > 0:
                    nonzero_cnt += 1
            except (ValueError, TypeError):
                continue

    verify_info = {
        "sdk_version": sdk_ver,
        "clob_balance_usd": clob_bal_usd,
        "clob_allowances_count": len(allowances_map) if isinstance(allowances_map, dict) else 0,
        "clob_allowances_nonzero": nonzero_cnt,
        "open_orders_count": orders_count,
    }
    return api_key, api_secret, api_passphrase, verify_info


def _print_onchain_report(state: dict[str, Any]) -> None:
    print(f"  RPC:      {state['rpc_url']}")
    print(f"  POL:      {state['pol_balance']:.6f} POL (газ: {'OK' if state['pol_balance'] >= MIN_POL_GAS else 'LOW'})")
    print(f"  pUSD:     ${state['pusd_balance']:.2f} (точно: {state['pusd_exact']:.6f})  [CLOB V2 collateral]")
    print(f"  USDC.e:   ${state['usdc_e_balance']:.2f} (точно: {state['usdc_e_exact']:.6f})")
    for name, info in state["spenders"].items():
        u_tag = "OK (unlimited)" if info["pusd_ok"] else f"MISSING (${info['pusd_allowance_usd']:.2f})"
        c_tag = "OK" if info["ctf_approved"] else "MISSING"
        print(f"  {name:24s} | pUSD approve: {u_tag:18s} | CTF setApprovalForAll: {c_tag}")


# ---------------------------------------------------------------------------
# Main CLI Flow
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    _maybe_reexec_in_docker()

    parser = argparse.ArgumentParser(
        description="Интерактивная настройка Live-кошелька Polymarket CLOB V2 (Vault + pUSD + Approvals + L2)"
    )
    parser.add_argument(
        "--expected-address",
        default=None,
        help="Ожидаемый EOA-адрес кошелька (по умолчанию берётся из PolyHub users.db).",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Только read-only проверка Vault, прокси, on-chain pUSD/USDC.e/allowances и CLOB V2 L2.",
    )
    parser.add_argument(
        "--migrate-v2",
        action="store_true",
        help="Миграция уже настроенного Vault-кошелька на CLOB V2 (wrap USDC.e -> pUSD 1:1 + V2/V3 approve + CLOB refresh).",
    )
    parser.add_argument(
        "--skip-approvals",
        action="store_true",
        help="Пропустить отправку on-chain транзакций (только Vault + L2 + проверка).",
    )
    parser.add_argument(
        "--withdraw-to-eoa",
        default=None,
        metavar="AMOUNT_USD|all",
        help="Вывести указанную сумму pUSD (или 'all') из Polymarket Deposit Wallet обратно на EOA (gasless через Relayer V2).",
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

    mode_label = (
        "CHECK-ONLY (read-only)"
        if args.check_only
        else ("МИГРАЦИЯ CLOB V2 (pUSD + V2/V3 approve из Vault)" if args.migrate_v2 else "ИНТЕРАКТИВНАЯ НАСТРОЙКА V2")
    )
    print("=" * 74)
    print("  PolyHub Live Wallet Setup (CLOB V2 / pUSD) — Vault + Wrap + Approvals")
    print("=" * 74)
    print(f"  Ожидаемый кошелёк: {expected_addr}")
    print(f"  Vault key:         {vault_key_path}")
    print(f"  Secrets dir:       {secrets_dir}")
    print(f"  Режим:             {mode_label}")
    print("=" * 74)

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

    repo_root = Path("/app") if Path("/app/shared/clob_executor.py").exists() else Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from shared.clob_executor import load_live_credentials

    if args.withdraw_to_eoa is not None:
        creds = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        if not creds.has_private_key:
            print("[ERROR] Приватный ключ в Vault не найден.", file=sys.stderr)
            return 1
        builder_creds = load_builder_creds(fernet=fernet, secrets_dir=secrets_dir)
        if builder_creds is None:
            print("[ERROR] Builder API ключ (builder_credentials.json.enc) не найден в Vault.", file=sys.stderr)
            return 1
        dep_addr = (creds.funder_address or predict_deposit_wallet_address(rpc, expected_addr)).lower()
        deployed, dep_owner = read_deposit_wallet_owner(rpc, dep_addr)
        if not deployed or dep_owner != expected_addr:
            print(f"[ERROR] Deposit Wallet {dep_addr} не подтверждён (deployed={deployed}, owner={dep_owner}).", file=sys.stderr)
            return 1
        dep_state = rpc.read_wallet_state(dep_addr)
        dep_raw = int(dep_state["pusd_raw"])
        raw_arg = str(args.withdraw_to_eoa).strip().lower()
        if raw_arg == "all":
            withdraw_raw = dep_raw
        else:
            withdraw_raw = int(round(float(raw_arg) * 1e6))
        if withdraw_raw <= 0 or withdraw_raw > dep_raw:
            print(
                f"[ERROR] Некорректная сумма вывода: запрошено {withdraw_raw/1e6:.6f} pUSD, доступно {dep_raw/1e6:.6f} pUSD.",
                file=sys.stderr,
            )
            return 1
        print(f"Вывод ${withdraw_raw/1e6:.6f} pUSD из Deposit Wallet {dep_addr} -> EOA {expected_addr} (gasless Relayer V2)...")
        tx_hash = submit_deposit_wallet_batch(
            rpc=rpc,
            private_key=creds.private_key,
            eoa_address=expected_addr,
            deposit_wallet=dep_addr,
            builder_creds=builder_creds,
            proxy_url=proxy_url,
            calls=[(PUSD_CONTRACT, 0, encode_transfer(expected_addr, withdraw_raw))],
            metadata=f"Withdraw ${withdraw_raw/1e6:.2f} pUSD to EOA",
        )
        eoa_after = rpc.read_wallet_state(expected_addr)
        dep_after = rpc.read_wallet_state(dep_addr)
        print(f"  [OK] Подтверждено: https://polygonscan.com/tx/{tx_hash}")
        print(f"  EOA pUSD:            ${eoa_after['pusd_balance']:.2f} ({eoa_after['pusd_exact']:.6f})")
        print(f"  Deposit Wallet pUSD: ${dep_after['pusd_balance']:.2f} ({dep_after['pusd_exact']:.6f})")
        return 0

    if args.check_only:
        creds = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        dep_addr = (creds.funder_address or predict_deposit_wallet_address(rpc, expected_addr)).lower()
        dep_deployed, dep_owner = read_deposit_wallet_owner(rpc, dep_addr)
        print("[4/5] Загрузка секретов из Vault (read-only):")
        print(f"  wallet_address:  {creds.wallet_address or 'none'}")
        print(f"  funder_address:  {creds.funder_address or dep_addr} (deployed={dep_deployed}, owner_match={dep_owner == expected_addr})")
        print(f"  signature_type:  {creds.signature_type}")
        print(f"  has_private_key: {creds.has_private_key}")
        print(f"  has_l2_creds:    {creds.has_l2_credentials} (api_key={mask_api_key(creds.api_key) or 'none'})")
        print(f"  proxy:           {mask_proxy_url(creds.proxy_url) or 'none'}")
        print(f"  source:          {creds.source}")
        if dep_deployed:
            dep_state = rpc.read_wallet_state(dep_addr)
            print(f"  Deposit pUSD:    ${dep_state['pusd_balance']:.2f} ({dep_state['pusd_exact']:.6f})")
        if creds.has_private_key and creds.has_l2_credentials:
            _, _, _, vinfo = derive_and_verify_clob_l2(
                private_key=creds.private_key,
                proxy_url=proxy_url,
                existing_creds=(creds.api_key, creds.api_secret, creds.api_passphrase),
                derive_new=False,
                refresh_allowance=False,
                funder_address=creds.funder_address,
                signature_type=creds.signature_type,
            )
            print(
                f"[5/5] Аутентифицированная проверка CLOB ({vinfo['sdk_version']}, sig_type={creds.signature_type}): OK | "
                f"balance=${vinfo['clob_balance_usd']:.2f} | "
                f"allowances_nonzero={vinfo['clob_allowances_nonzero']}/{vinfo['clob_allowances_count']} | "
                f"open_orders={vinfo['open_orders_count']}"
            )
        else:
            print("[5/5] Аутентифицированная проверка CLOB: пропущена (Vault ещё не инициализирован).")
        return 0

    from eth_account import Account

    existing_l2: tuple[str, str, str] | None = None
    if args.migrate_v2:
        creds = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        if not creds.has_private_key:
            print("[ERROR] Приватный ключ в Vault не найден — запустите без --migrate-v2.", file=sys.stderr)
            return 1
        private_key = normalize_private_key(creds.private_key)
        if creds.has_l2_credentials:
            existing_l2 = (creds.api_key, creds.api_secret, creds.api_passphrase)
    else:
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
            f"[ERROR] Адрес из ключа ({derived_addr}) НЕ совпадает с ожидаемым ({expected_addr})!",
            file=sys.stderr,
        )
        private_key = ""
        return 1
    print(f"  [OK] Приватный ключ подтверждён для адреса {derived_addr}.")

    try:
        if not args.migrate_v2:
            enc_pk = fernet.encrypt(private_key.encode("utf-8")).decode("ascii")
            pk_file = secrets_dir / "wallet_private_key.enc"
            write_secret_file_0600(pk_file, enc_pk)
            if fernet.decrypt(pk_file.read_text(encoding="utf-8").strip().encode("ascii")).decode("utf-8") != private_key:
                raise RuntimeError("Ошибка проверки расшифровки wallet_private_key.enc")
            print(f"  [OK] Приватный ключ зашифрован в {pk_file} (права 0600).")

        state_cur = onchain_before
        if not args.skip_approvals:
            state_cur = wrap_usdce_to_pusd_with_canary(
                rpc=rpc,
                wallet_address=derived_addr,
                private_key=private_key,
                state=state_cur,
            )
            state_cur = approve_v2_spenders(
                rpc=rpc,
                wallet_address=derived_addr,
                private_key=private_key,
                state=state_cur,
            )

        onchain_after = rpc.read_wallet_state(derived_addr)
        if not onchain_after["all_allowances_ok"] and not args.skip_approvals:
            raise RuntimeError("После отправки V2/V3 approve не все разрешения подтвердились on-chain!")

        print(f"\n[4/5] Проверка L2 CLOB V2 и сброс кэша balance/allowance через {mask_proxy_url(proxy_url)}...")
        api_key, api_secret, api_passphrase, vinfo = derive_and_verify_clob_l2(
            private_key=private_key,
            proxy_url=proxy_url,
            existing_creds=existing_l2,
            derive_new=(existing_l2 is None),
            refresh_allowance=True,
        )
        if not args.migrate_v2 or existing_l2 is None:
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

        reloaded = load_live_credentials(
            vault_db_path=vault_db_path,
            vault_key_path=vault_key_path,
            secrets_dir=secrets_dir,
            proxy_env_path=proxy_env_path,
        )
        if not (reloaded.has_private_key and reloaded.has_l2_credentials):
            raise RuntimeError("Повторная загрузка секретов через ClobExecutor не прошла!")

        print("\n" + "=" * 74)
        print(f"[5/5] ФИНАЛЬНЫЙ ОТЧЁТ ПРОВЕРКИ CLOB V2 (без секретов, sdk={vinfo['sdk_version']})")
        print("=" * 74)
        print(f"  Кошелёк EOA:        {derived_addr}")
        print(f"  Geoblock (прокси):  {geo['country']} {geo_tag} (ip={geo['ip']}, proxy={mask_proxy_url(proxy_url)})")
        print(
            f"  On-chain балансы:   ${onchain_after['pusd_balance']:.2f} pUSD | "
            f"${onchain_after['usdc_e_balance']:.2f} USDC.e | {onchain_after['pol_balance']:.4f} POL"
        )
        print(
            f"  On-chain approvals: {'OK (8/8: pUSD + CTF для всех 4 V2/V3 контрактов)' if onchain_after['all_allowances_ok'] else 'INCOMPLETE'}"
        )
        print(f"  Vault + L2 creds:   OK (api_key={mask_api_key(api_key)}, source={reloaded.source})")
        print(
            f"  CLOB balance/allow: OK (CLOB balance=${vinfo['clob_balance_usd']:.2f}, "
            f"nonzero_allowances={vinfo['clob_allowances_nonzero']}/{vinfo['clob_allowances_count']})"
        )
        print(f"  CLOB open_orders:   OK (open_orders={vinfo['open_orders_count']})")
        print("=" * 74)
        return 0
    finally:
        private_key = ""


if __name__ == "__main__":
    raise SystemExit(main())
