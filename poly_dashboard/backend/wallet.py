from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .auth import DEFAULT_USERS_DB_PATH
from .registry import BASE_DIR, is_bot_hidden, parse_hidden_bots

logger = logging.getLogger("poly_dashboard.wallet")

DEFAULT_VAULT_KEY_PATH = BASE_DIR / "data" / ".vault_key"
DEFAULT_LIVE_ENV_PATH = Path(os.getenv("POLYHUB_LIVE_ENV_PATH", "/root/live_bots/.env"))

# Polygon Mainnet (Chain ID 137 / 0x89) read-only Polymarket CLOB V2 contract addresses
POLYGON_CHAIN_ID = 137
POLYGON_CHAIN_ID_HEX = "0x89"
PUSD_CONTRACT = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_NATIVE_CONTRACT = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
POSITION_MANAGER_CONTRACT = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
DEPOSIT_WALLET_FACTORY = "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07"

# Polymarket CLOB V2/V3 exchange & adapter spenders (8/8 approvals = 4x pUSD + 4x ERC-1155)
CTF_EXCHANGE_V2_CONTRACT = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE_V2_CONTRACT = "0xe2222d279d744050d28e00520010520000310F59"
EXCHANGE_V3_CONTRACT = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
COLLATERAL_ADAPTER_CONTRACT = "0xAdA100Db00Ca00073811820692005400218FcE1f"
NEG_RISK_ADAPTER_CONTRACT = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"

# Backwards-compatible aliases
CTF_EXCHANGE_CONTRACT = CTF_EXCHANGE_V2_CONTRACT
NEG_RISK_EXCHANGE_CONTRACT = NEG_RISK_EXCHANGE_V2_CONTRACT

# (key, label, spender_addr, erc1155_token_addr)
V2_EXCHANGE_SPENDERS: tuple[tuple[str, str, str, str], ...] = (
    ("ctf_exchange_v2", "CTFExchangeV2", CTF_EXCHANGE_V2_CONTRACT, CTF_CONTRACT),
    ("neg_risk_exchange_v2", "NegRiskCtfExchangeV2", NEG_RISK_EXCHANGE_V2_CONTRACT, CTF_CONTRACT),
    ("exchange_v3", "ExchangeV3", EXCHANGE_V3_CONTRACT, POSITION_MANAGER_CONTRACT),
    ("collateral_adapter", "CollateralAdapter", COLLATERAL_ADAPTER_CONTRACT, CTF_CONTRACT),
)

POLYGON_RPC_URLS = (
    "https://rpc-mainnet.matic.quiknode.pro",
    "https://polygon.gateway.tenderly.co",
    "https://137.rpc.thirdweb.com",
    "https://polygon.rpc.thirdweb.com",
)

GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
RPC_CACHE_TTL_SECONDS = 90.0
RPC_STALE_FALLBACK_SECONDS = 900.0
MIN_RECOMMENDED_USDC_E = 200.0
MIN_RECOMMENDED_POL_GAS = 0.5
MIN_ALLOWANCE_USD = 100.0

ETH_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
ALLOWED_CONNECTION_MODES = {"metamask", "watch_only", "bot_subwallet"}
ALLOWED_TRADING_MODES = {"paper", "micro_live", "live"}
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
DEFAULT_ALLOWED_STRATEGIES = ["poly_weather", "poly_copy", "poly_crypto", "poly_sport"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_eth_address(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not ETH_ADDRESS_RE.match(cleaned):
        raise ValueError("invalid_wallet_address")
    return "0x" + cleaned[2:].lower()


def validate_proxy_url(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise ValueError("invalid_proxy_scheme")
    if not parsed.hostname:
        raise ValueError("invalid_proxy_host")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise ValueError("invalid_proxy_port")
    return cleaned


def mask_proxy_url(raw: str | None) -> str:
    """Masks user:password credentials in proxy URLs before returning to UI."""
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        if not scheme or not host:
            return "***"
        if parsed.username or parsed.password:
            return f"{scheme}://***@{host}{port}"
        return f"{scheme}://{host}{port}"
    except Exception:
        return "***"


def mask_api_key(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}…{s[-4:]}"


def _pad_address_word(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(64, "0")


def _encode_balance_of(owner: str) -> str:
    # balanceOf(address) selector: 0x70a08231
    return "0x70a08231" + _pad_address_word(owner)


def _encode_allowance(owner: str, spender: str) -> str:
    # allowance(address,address) selector: 0xdd62ed3e
    return "0xdd62ed3e" + _pad_address_word(owner) + _pad_address_word(spender)


def _encode_is_approved_for_all(owner: str, operator: str) -> str:
    # ERC-1155 isApprovedForAll(address,address) selector: 0xe985e9c5
    return "0xe985e9c5" + _pad_address_word(owner) + _pad_address_word(operator)


def _encode_predict_deposit_wallet(eoa: str) -> str:
    # DepositWalletFactory.predictWalletAddress(bytes32 _id) selector: 0x04f1d3c7
    return "0x04f1d3c7" + _pad_address_word(eoa)


def _decode_address_hex(val: Any) -> str:
    if not isinstance(val, str) or not val.startswith("0x") or len(val) < 42:
        return ""
    candidate = "0x" + val[-40:].lower()
    if candidate == "0x" + "0" * 40:
        return ""
    return candidate


def _parse_env_bool(raw: str | None, default: bool = True) -> bool:
    if raw is None:
        return default
    val = raw.strip().strip('"').strip("'").lower()
    if val in ("false", "0", "no", "off"):
        return False
    if val in ("true", "1", "yes", "on"):
        return True
    return default


def read_live_bot_modes(
    env_path: Path | str | None = None,
    hidden_bots: frozenset[str] | Iterable[str] | str | None = None,
) -> dict[str, Any]:
    """Read-only parser for non-secret Live bot execution mode flags from /root/live_bots/.env."""
    path = Path(env_path) if env_path is not None else DEFAULT_LIVE_ENV_PATH
    hidden_set = (
        hidden_bots
        if isinstance(hidden_bots, frozenset)
        else parse_hidden_bots(hidden_bots)
    )
    allowed_keys = {
        "COPY_EXECUTION_MODE",
        "COPY_LIVE_DRY_RUN",
        "WEATHER_EXECUTION_MODE",
        "WEATHER_LIVE_DRY_RUN",
        "LIVE_DRY_RUN",
    }
    parsed: dict[str, str] = {}
    source = "unavailable"
    try:
        if path.is_file():
            source = "live_env"
            for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key in allowed_keys:
                    parsed[key] = val.strip().strip('"').strip("'")
    except OSError as exc:
        logger.debug("Could not read live env %s: %s", path, exc)

    fallback_dry = _parse_env_bool(parsed.get("LIVE_DRY_RUN"), default=True)

    def _resolve_bot_mode(exec_key: str, dry_key: str) -> tuple[str, bool]:
        dry_run = _parse_env_bool(parsed.get(dry_key), default=fallback_dry)
        raw_exec = (parsed.get(exec_key) or "").strip().upper()
        if not dry_run:
            mode = raw_exec if raw_exec in ("MICRO_LIVE", "LIVE") else "MICRO_LIVE"
            return mode, False
        return "LIVE_DRY_RUN", True

    copy_mode, copy_dry = _resolve_bot_mode("COPY_EXECUTION_MODE", "COPY_LIVE_DRY_RUN")
    weather_mode, weather_dry = _resolve_bot_mode("WEATHER_EXECUTION_MODE", "WEATHER_LIVE_DRY_RUN")

    all_bots_map = {
        "live_poly_copy": {
            "bot_id": "live_poly_copy",
            "module_type": "poly_copy",
            "execution_mode": copy_mode,
            "dry_run": copy_dry,
        },
        "live_poly_weather": {
            "bot_id": "live_poly_weather",
            "module_type": "poly_weather",
            "execution_mode": weather_mode,
            "dry_run": weather_dry,
        },
    }
    bots_map = {
        bid: {
            "bot_id": item["bot_id"],
            "execution_mode": item["execution_mode"],
            "dry_run": item["dry_run"],
        }
        for bid, item in all_bots_map.items()
        if not is_bot_hidden({"id": bid, "module_type": item["module_type"]}, hidden_set)
    }
    any_micro_live = any(not item["dry_run"] for item in bots_map.values())
    live_execution_mode = "MICRO_LIVE" if any_micro_live else "LIVE_DRY_RUN"
    return {
        "source": source,
        "live_execution_mode": live_execution_mode,
        "any_micro_live": any_micro_live,
        "bots": bots_map,
    }


def _hex_to_int(val: Any) -> int:
    if not isinstance(val, str) or not val.startswith("0x"):
        return 0
    raw = val[2:].strip()
    if not raw:
        return 0
    try:
        return int(raw, 16)
    except ValueError:
        return 0


class SecretVault:
    """Fernet symmetric encryption backed by a local .vault_key file inside poly_dashboard/data/."""

    def __init__(self, key_path: Path | str = DEFAULT_VAULT_KEY_PATH) -> None:
        self.key_path = Path(key_path)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self) -> bytes:
        if self.key_path.exists():
            raw = self.key_path.read_bytes().strip()
            if raw:
                return raw
        key = Fernet.generate_key()
        self.key_path.write_bytes(key)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return key

    def encrypt(self, plaintext: str | None) -> str | None:
        if plaintext is None:
            return None
        s = plaintext.strip()
        if not s:
            return None
        return self._fernet.encrypt(s.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str | None) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return ""


class PolygonRpcReader:
    """Read-only Polygon JSON-RPC reader with verified keyless RPCs, single-call execution,
    fresh TTL cache (90s), and stale-fallback cache (up to 15m) so UI never flashes $0.00."""

    def __init__(
        self,
        rpc_urls: tuple[str, ...] = POLYGON_RPC_URLS,
        cache_ttl: float = RPC_CACHE_TTL_SECONDS,
        stale_ttl: float = RPC_STALE_FALLBACK_SECONDS,
        rpc_transport: Callable[[str, list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.rpc_urls = rpc_urls
        self.cache_ttl = cache_ttl
        self.stale_ttl = max(cache_ttl, stale_ttl)
        self._rpc_transport = rpc_transport
        self._now_fn = now_fn or time.time
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def _post_batch(self, url: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._rpc_transport is not None:
            return await self._rpc_transport(url, batch)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "PolyHub/1.0",
        }
        sem = asyncio.Semaphore(3)
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.5, connect=4.0)) as client:
            async def _send_one(item: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    last_exc: Exception | None = None
                    for attempt in range(2):
                        try:
                            resp = await client.post(url, json=item, headers=headers)
                            if resp.status_code == 429 and attempt == 0:
                                await asyncio.sleep(0.45)
                                continue
                            resp.raise_for_status()
                            data = resp.json()
                            if not isinstance(data, dict):
                                raise ValueError("Unexpected JSON-RPC single response")
                            return data
                        except Exception as exc:
                            last_exc = exc
                            if attempt == 0 and isinstance(exc, httpx.TimeoutException):
                                await asyncio.sleep(0.2)
                                continue
                            raise
                    raise last_exc or RuntimeError("RPC single call failed")

            return list(await asyncio.gather(*(_send_one(req) for req in batch)))

    async def _discover_deposit_wallet(self, rpc_url: str, eoa: str) -> tuple[str | None, bool, bool]:
        """Resolve Polymarket Deposit Wallet address & on-chain owner match for an EOA (read-only)."""
        pred_batch = [
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "eth_call",
                "params": [{"to": DEPOSIT_WALLET_FACTORY, "data": _encode_predict_deposit_wallet(eoa)}, "latest"],
            }
        ]
        pred_rows = await self._post_batch(rpc_url, pred_batch)
        pred_item = next((r for r in pred_rows if isinstance(r, dict) and r.get("id") == 101), None)
        if not pred_item or "error" in pred_item:
            return None, False, False
        dep_addr = _decode_address_hex(pred_item.get("result"))
        if not dep_addr:
            return None, False, False

        check_batch = [
            {"jsonrpc": "2.0", "id": 102, "method": "eth_getCode", "params": [dep_addr, "latest"]},
            {"jsonrpc": "2.0", "id": 103, "method": "eth_call", "params": [{"to": dep_addr, "data": "0x8da5cb5b"}, "latest"]},
        ]
        check_rows = await self._post_batch(rpc_url, check_batch)
        by_id = {int(r.get("id", -1)): r for r in check_rows if isinstance(r, dict)}
        code = str((by_id.get(102) or {}).get("result") or "0x")
        deployed = len(code) > 2
        if not deployed:
            return dep_addr, False, False
        owner_addr = _decode_address_hex((by_id.get(103) or {}).get("result"))
        return dep_addr, True, (owner_addr == eoa.lower())

    async def read_wallet_onchain(
        self,
        address: str,
        force_refresh: bool = False,
        deposit_wallet_address: str | None = None,
    ) -> dict[str, Any]:
        norm = validate_eth_address(address)
        explicit_dep = validate_eth_address(deposit_wallet_address) if deposit_wallet_address else None
        cache_key = f"{norm}:{explicit_dep or ''}"
        now = self._now_fn()
        cached = self._cache.get(cache_key)
        if not force_refresh and cached is not None and (now - cached[0]) < self.cache_ttl:
            return {**cached[1], "cached": True, "stale": False}

        total_required = len(V2_EXCHANGE_SPENDERS) * 2
        last_err: str | None = None
        for rpc_url in self.rpc_urls:
            try:
                dep_addr: str | None = explicit_dep
                dep_deployed = bool(explicit_dep)
                dep_owner_match = bool(explicit_dep)
                if explicit_dep is None and self._rpc_transport is None:
                    try:
                        dep_addr, dep_deployed, dep_owner_match = await self._discover_deposit_wallet(rpc_url, norm)
                    except Exception as disc_exc:
                        logger.debug("Deposit wallet discovery skipped on %s: %s", rpc_url, disc_exc)
                        dep_addr, dep_deployed, dep_owner_match = None, False, False

                trading_addr = dep_addr if (dep_addr and dep_deployed) else norm
                using_deposit_wallet = bool(dep_addr and dep_deployed and trading_addr != norm)

                batch: list[dict[str, Any]] = [
                    {"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance", "params": [norm, "latest"]},
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "eth_call",
                        "params": [{"to": PUSD_CONTRACT, "data": _encode_balance_of(trading_addr)}, "latest"],
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "eth_call",
                        "params": [{"to": USDC_E_CONTRACT, "data": _encode_balance_of(norm)}, "latest"],
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "eth_call",
                        "params": [{"to": USDC_NATIVE_CONTRACT, "data": _encode_balance_of(norm)}, "latest"],
                    },
                ]
                for idx, (_key, _label, spender_addr, erc1155_token) in enumerate(V2_EXCHANGE_SPENDERS):
                    batch.append(
                        {
                            "jsonrpc": "2.0",
                            "id": 5 + idx * 2,
                            "method": "eth_call",
                            "params": [
                                {"to": PUSD_CONTRACT, "data": _encode_allowance(trading_addr, spender_addr)},
                                "latest",
                            ],
                        }
                    )
                    batch.append(
                        {
                            "jsonrpc": "2.0",
                            "id": 6 + idx * 2,
                            "method": "eth_call",
                            "params": [
                                {"to": erc1155_token, "data": _encode_is_approved_for_all(trading_addr, spender_addr)},
                                "latest",
                            ],
                        }
                    )

                if using_deposit_wallet:
                    batch.append(
                        {
                            "jsonrpc": "2.0",
                            "id": 13,
                            "method": "eth_call",
                            "params": [{"to": PUSD_CONTRACT, "data": _encode_balance_of(norm)}, "latest"],
                        }
                    )
                    batch.append(
                        {
                            "jsonrpc": "2.0",
                            "id": 14,
                            "method": "eth_call",
                            "params": [{"to": USDC_E_CONTRACT, "data": _encode_balance_of(trading_addr)}, "latest"],
                        }
                    )

                required_ids = tuple(item["id"] for item in batch)
                rows = await self._post_batch(rpc_url, batch)
                by_id = {int(item.get("id", -1)): item for item in rows if isinstance(item, dict)}
                if not all(k in by_id for k in required_ids):
                    raise ValueError("Incomplete JSON-RPC batch response")
                if any("error" in by_id[k] for k in required_ids):
                    first_err = next(by_id[k]["error"] for k in required_ids if "error" in by_id[k])
                    raise ValueError(f"RPC error: {first_err}")

                pol_wei = _hex_to_int(by_id[1].get("result"))
                pusd_raw = _hex_to_int(by_id[2].get("result"))
                eoa_usdc_e_raw = _hex_to_int(by_id[3].get("result"))
                usdc_native_raw = _hex_to_int(by_id[4].get("result"))
                eoa_pusd_raw = _hex_to_int(by_id[13].get("result")) if using_deposit_wallet else pusd_raw
                dep_usdc_e_raw = _hex_to_int(by_id[14].get("result")) if using_deposit_wallet else 0

                pol_balance = round(pol_wei / 1e18, 4)
                pusd_balance = round(pusd_raw / 1e6, 2)
                eoa_pusd_balance = round(eoa_pusd_raw / 1e6, 2)
                eoa_usdc_e_balance = round(eoa_usdc_e_raw / 1e6, 2)
                usdc_e_balance = round((eoa_usdc_e_raw + dep_usdc_e_raw) / 1e6, 2)
                total_collateral_usd = round(
                    pusd_balance + (eoa_pusd_balance if using_deposit_wallet else 0.0) + usdc_e_balance,
                    2,
                )
                usdc_native_balance = round(usdc_native_raw / 1e6, 2)

                allowances_v2: list[dict[str, Any]] = []
                approved_count = 0
                for idx, (key, label, spender_addr, _erc1155_token) in enumerate(V2_EXCHANGE_SPENDERS):
                    allow_raw = _hex_to_int(by_id[5 + idx * 2].get("result"))
                    ctf_approved = _hex_to_int(by_id[6 + idx * 2].get("result")) != 0
                    allow_usd = round(min(allow_raw / 1e6, 1e12), 2)
                    pusd_ok = allow_usd >= MIN_ALLOWANCE_USD
                    if pusd_ok:
                        approved_count += 1
                    if ctf_approved:
                        approved_count += 1
                    allowances_v2.append(
                        {
                            "key": key,
                            "label": label,
                            "address": spender_addr,
                            "pusd_allowance_usd": allow_usd,
                            "pusd_ok": pusd_ok,
                            "ctf_approved": ctf_approved,
                            "ready": pusd_ok and ctf_approved,
                        }
                    )

                by_key = {item["key"]: item for item in allowances_v2}
                allowance_ctf_usd = float(by_key["ctf_exchange_v2"]["pusd_allowance_usd"])
                allowance_negrisk_usd = float(by_key["neg_risk_exchange_v2"]["pusd_allowance_usd"])
                allowance_ctf_ok = bool(
                    by_key["ctf_exchange_v2"]["ready"] and by_key["exchange_v3"]["ready"]
                )
                allowance_negrisk_ok = bool(
                    by_key["neg_risk_exchange_v2"]["ready"] and by_key["collateral_adapter"]["ready"]
                )
                allowances_ok = approved_count == total_required
                collateral_recommended_ok = total_collateral_usd >= MIN_RECOMMENDED_USDC_E

                payload = {
                    "ok": True,
                    "rpc_url": rpc_url,
                    "chain_id": POLYGON_CHAIN_ID,
                    "checked_at": utc_now_iso(),
                    "cached": False,
                    "stale": False,
                    "deposit_wallet_address": dep_addr,
                    "deposit_wallet_deployed": dep_deployed,
                    "deposit_wallet_owner_match": dep_owner_match,
                    "trading_address": trading_addr,
                    "pol_balance": pol_balance,
                    "pusd_balance": pusd_balance,
                    "eoa_pusd_balance": eoa_pusd_balance,
                    "eoa_usdc_e_balance": eoa_usdc_e_balance,
                    "usdc_e_balance": usdc_e_balance,
                    "total_collateral_usd": total_collateral_usd,
                    "usdc_native_balance": usdc_native_balance,
                    "native_usdc_warning": usdc_native_balance >= 0.5,
                    "gas_ok": pol_balance >= MIN_RECOMMENDED_POL_GAS,
                    "pusd_recommended_ok": collateral_recommended_ok,
                    "usdc_e_recommended_ok": collateral_recommended_ok,
                    "allowance_ctf_usd": allowance_ctf_usd,
                    "allowance_negrisk_usd": allowance_negrisk_usd,
                    "allowance_ctf_ok": allowance_ctf_ok,
                    "allowance_negrisk_ok": allowance_negrisk_ok,
                    "approved_count": approved_count,
                    "total_required": total_required,
                    "allowances_ready": allowances_ok,
                    "allowances_ok": allowances_ok,
                    "allowances_v2": allowances_v2,
                    "error": None,
                }
                self._cache[cache_key] = (now, payload)
                return payload
            except Exception as exc:
                last_err = str(exc)
                logger.warning("Polygon RPC %s failed for %s: %s", rpc_url, norm, exc)
                continue

        # Stale-fallback cache: preserve last verified on-chain balances up to stale_ttl (15m)
        # so transient public RPC hiccups NEVER flash $0.00 pUSD / 0.00 POL in the UI!
        if cached is not None and (now - cached[0]) <= self.stale_ttl:
            stale_age = round(max(0.0, now - cached[0]), 1)
            logger.warning(
                "All Polygon RPCs failed for %s (%s); serving stale cached balance (age=%.1fs)",
                norm,
                last_err,
                stale_age,
            )
            return {
                **cached[1],
                "ok": True,
                "cached": True,
                "stale": True,
                "stale_age_seconds": stale_age,
                "error": last_err or "Polygon RPC unreachable (stale cache)",
            }

        return {
            "ok": False,
            "rpc_url": None,
            "chain_id": POLYGON_CHAIN_ID,
            "checked_at": utc_now_iso(),
            "cached": False,
            "stale": False,
            "deposit_wallet_address": explicit_dep,
            "deposit_wallet_deployed": False,
            "deposit_wallet_owner_match": False,
            "trading_address": norm,
            "pol_balance": 0.0,
            "pusd_balance": 0.0,
            "eoa_pusd_balance": 0.0,
            "eoa_usdc_e_balance": 0.0,
            "usdc_e_balance": 0.0,
            "total_collateral_usd": 0.0,
            "usdc_native_balance": 0.0,
            "native_usdc_warning": False,
            "gas_ok": False,
            "pusd_recommended_ok": False,
            "usdc_e_recommended_ok": False,
            "allowance_ctf_usd": 0.0,
            "allowance_negrisk_usd": 0.0,
            "allowance_ctf_ok": False,
            "allowance_negrisk_ok": False,
            "approved_count": 0,
            "total_required": total_required,
            "allowances_ready": False,
            "allowances_ok": False,
            "allowances_v2": [],
            "error": last_err or "Polygon RPC unreachable",
        }


async def check_polymarket_geoblock(
    proxy_url: str | None = None,
    *,
    geoblock_fetcher: Callable[[str | None], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Queries https://polymarket.com/api/geoblock directly or through an HTTP/SOCKS5 proxy."""
    checked_at = utc_now_iso()
    try:
        if geoblock_fetcher is not None:
            data = await geoblock_fetcher(proxy_url)
        else:
            client_kwargs: dict[str, Any] = {"timeout": 10.0, "follow_redirects": True}
            if proxy_url:
                client_kwargs["proxy"] = proxy_url
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(
                    GEOBLOCK_URL,
                    headers={"Accept": "application/json", "User-Agent": "PolyHub/1.0"},
                )
                resp.raise_for_status()
                data = resp.json()

        blocked = bool(data.get("blocked", True))
        return {
            "ok": True,
            "status": "BLOCKED" if blocked else "ALLOWED",
            "blocked": blocked,
            "ip": str(data.get("ip") or ""),
            "country": str(data.get("country") or ""),
            "region": str(data.get("region") or ""),
            "proxy_masked": mask_proxy_url(proxy_url),
            "checked_at": checked_at,
            "error": None,
        }
    except Exception as exc:
        err_msg = str(exc)
        if proxy_url:
            err_msg = err_msg.replace(proxy_url, mask_proxy_url(proxy_url))
        return {
            "ok": False,
            "status": "ERROR",
            "blocked": True,
            "ip": "",
            "country": "",
            "region": "",
            "proxy_masked": mask_proxy_url(proxy_url),
            "checked_at": checked_at,
            "error": err_msg[:240],
        }


class WalletStore:
    """Encrypted SQLite store for user Polygon wallet config, proxy, CLOB creds, and risk limits."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_USERS_DB_PATH,
        vault: SecretVault | None = None,
        rpc_reader: PolygonRpcReader | None = None,
        geoblock_fetcher: Callable[[str | None], Awaitable[dict[str, Any]]] | None = None,
        server_geoblock_checker: Callable[[str | None], Awaitable[dict[str, Any]]] | None = None,
        live_env_path: Path | str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.vault = vault or SecretVault(self.db_path.parent / ".vault_key")
        self.rpc_reader = rpc_reader or PolygonRpcReader()
        self._geoblock_fetcher = geoblock_fetcher
        self._server_geoblock_checker = server_geoblock_checker
        self.live_env_path = Path(live_env_path) if live_env_path is not None else DEFAULT_LIVE_ENV_PATH
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS wallet_configs (
                    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    wallet_address TEXT,
                    connection_mode TEXT NOT NULL DEFAULT 'watch_only',
                    trading_mode TEXT NOT NULL DEFAULT 'paper',
                    max_trade_usd REAL NOT NULL DEFAULT 15.0,
                    daily_stop_loss_usd REAL NOT NULL DEFAULT 50.0,
                    max_trade_pct REAL NOT NULL DEFAULT 3.0,
                    daily_stop_loss_pct REAL NOT NULL DEFAULT 15.0,
                    max_utilization_pct REAL NOT NULL DEFAULT 60.0,
                    allowed_strategies_json TEXT NOT NULL DEFAULT '["poly_weather","poly_copy","poly_crypto"]',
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
                );
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(wallet_configs)").fetchall()}
            if "max_trade_pct" not in cols:
                conn.execute("ALTER TABLE wallet_configs ADD COLUMN max_trade_pct REAL NOT NULL DEFAULT 3.0;")
            if "daily_stop_loss_pct" not in cols:
                conn.execute("ALTER TABLE wallet_configs ADD COLUMN daily_stop_loss_pct REAL NOT NULL DEFAULT 15.0;")
            conn.commit()
        finally:
            conn.close()

    def _ensure_row(self, conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM wallet_configs WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO wallet_configs (user_id, updated_at) VALUES (?, ?)
                """,
                (user_id, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM wallet_configs WHERE user_id = ?", (user_id,)).fetchone()
        assert row is not None
        return row

    def _parse_strategies(self, raw_json: str | None) -> list[str]:
        try:
            parsed = json.loads(raw_json or "[]")
            if isinstance(parsed, list):
                return [str(x) for x in parsed if isinstance(x, str) and x.strip()]
        except Exception:
            pass
        return list(DEFAULT_ALLOWED_STRATEGIES)

    def _build_readiness(
        self,
        row: sqlite3.Row,
        onchain: dict[str, Any] | None,
    ) -> dict[str, Any]:
        wallet_connected = bool(row["wallet_address"])
        pusd = float((onchain or {}).get("pusd_balance") or 0.0)
        usdc_e = float((onchain or {}).get("usdc_e_balance") or 0.0)
        total_collateral = float((onchain or {}).get("total_collateral_usd") or (pusd + usdc_e))
        pol = float((onchain or {}).get("pol_balance") or 0.0)
        balances_ready = bool(
            wallet_connected
            and (onchain or {}).get("ok")
            and total_collateral >= MIN_RECOMMENDED_USDC_E
            and pol >= MIN_RECOMMENDED_POL_GAS
        )
        allowances_ready = bool(wallet_connected and (onchain or {}).get("allowances_ok"))
        proxy_ready = str(row["last_geoblock_status"] or "").upper() == "ALLOWED"
        strategies = self._parse_strategies(row["allowed_strategies_json"])
        limits_ready = bool(
            float(row["max_trade_pct"]) > 0
            and float(row["daily_stop_loss_pct"]) > 0
            and float(row["max_utilization_pct"]) > 0
            and len(strategies) > 0
        )

        steps = [
            {"id": "wallet_connected", "done": wallet_connected},
            {"id": "balances_ready", "done": balances_ready},
            {"id": "allowances_ready", "done": allowances_ready},
            {"id": "proxy_ready", "done": proxy_ready},
            {"id": "limits_ready", "done": limits_ready},
        ]
        completed = sum(1 for s in steps if s["done"])
        can_enable_live = wallet_connected and balances_ready and allowances_ready and proxy_ready

        missing = [s["id"] for s in steps[:4] if not s["done"]]
        return {
            "completed_count": completed,
            "total_count": len(steps),
            "progress_pct": round((completed / len(steps)) * 100),
            "can_enable_live": can_enable_live,
            "missing_for_live": missing,
            "steps": {s["id"]: s["done"] for s in steps},
        }

    def _serialize(self, row: sqlite3.Row, onchain: dict[str, Any] | None) -> dict[str, Any]:
        proxy_plain = self.vault.decrypt(row["proxy_url_enc"])
        api_key_plain = self.vault.decrypt(row["clob_api_key_enc"])
        has_secret = bool(self.vault.decrypt(row["clob_api_secret_enc"]))
        has_passphrase = bool(self.vault.decrypt(row["clob_api_passphrase_enc"]))
        has_clob_credentials = bool(api_key_plain and has_secret and has_passphrase)

        readiness = self._build_readiness(row, onchain)
        live_bots = read_live_bot_modes(self.live_env_path)

        return {
            "wallet_address": row["wallet_address"],
            "connection_mode": str(row["connection_mode"] or "watch_only"),
            "trading_mode": str(row["trading_mode"] or "paper"),
            "onchain": onchain,
            "live_bots": live_bots,
            "proxy": {
                "configured": bool(proxy_plain),
                "proxy_masked": mask_proxy_url(proxy_plain),
                "geoblock_status": row["last_geoblock_status"],
                "ip": row["last_geoblock_ip"] or "",
                "country": row["last_geoblock_country"] or "",
                "region": row["last_geoblock_region"] or "",
                "checked_at": row["last_geoblock_checked_at"],
            },
            "limits": {
                "max_trade_pct": round(float(row["max_trade_pct"]), 2),
                "daily_stop_loss_pct": round(float(row["daily_stop_loss_pct"]), 1),
                "max_utilization_pct": round(float(row["max_utilization_pct"]), 1),
                "allowed_strategies": self._parse_strategies(row["allowed_strategies_json"]),
            },
            "credentials": {
                "configured": has_clob_credentials,
                "api_key_preview": mask_api_key(api_key_plain) if has_clob_credentials else "",
            },
            "readiness": readiness,
            "contracts": {
                "chain_id": POLYGON_CHAIN_ID,
                "chain_id_hex": POLYGON_CHAIN_ID_HEX,
                "pusd": PUSD_CONTRACT,
                "usdc_e": USDC_E_CONTRACT,
                "usdc_native": USDC_NATIVE_CONTRACT,
                "ctf": CTF_CONTRACT,
                "position_manager": POSITION_MANAGER_CONTRACT,
                "deposit_wallet_factory": DEPOSIT_WALLET_FACTORY,
                "ctf_exchange": CTF_EXCHANGE_V2_CONTRACT,
                "neg_risk_exchange": NEG_RISK_EXCHANGE_V2_CONTRACT,
                "ctf_exchange_v2": CTF_EXCHANGE_V2_CONTRACT,
                "neg_risk_exchange_v2": NEG_RISK_EXCHANGE_V2_CONTRACT,
                "exchange_v3": EXCHANGE_V3_CONTRACT,
                "collateral_adapter": COLLATERAL_ADAPTER_CONTRACT,
                "neg_risk_adapter": NEG_RISK_ADAPTER_CONTRACT,
                "min_recommended_pusd": MIN_RECOMMENDED_USDC_E,
                "min_recommended_usdc_e": MIN_RECOMMENDED_USDC_E,
                "min_recommended_pol": MIN_RECOMMENDED_POL_GAS,
            },
            "updated_at": str(row["updated_at"]),
        }

    async def get_status(self, user_id: int, force_refresh: bool = False) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = self._ensure_row(conn, user_id)
            addr = row["wallet_address"]
        finally:
            conn.close()

        onchain: dict[str, Any] | None = None
        if addr:
            onchain = await self.rpc_reader.read_wallet_onchain(addr, force_refresh=force_refresh)

        conn = self._connect()
        try:
            row = self._ensure_row(conn, user_id)
            return self._serialize(row, onchain)
        finally:
            conn.close()

    async def connect_wallet(
        self,
        user_id: int,
        *,
        wallet_address: str,
        connection_mode: str = "watch_only",
    ) -> dict[str, Any]:
        norm = validate_eth_address(wallet_address)
        mode = (connection_mode or "watch_only").strip().lower()
        if mode not in ALLOWED_CONNECTION_MODES:
            raise ValueError("invalid_connection_mode")

        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            conn.execute(
                """
                UPDATE wallet_configs
                   SET wallet_address = ?, connection_mode = ?, updated_at = ?
                 WHERE user_id = ?
                """,
                (norm, mode, now, user_id),
            )
            conn.commit()
        finally:
            conn.close()

        return await self.get_status(user_id, force_refresh=True)

    async def disconnect_wallet(self, user_id: int) -> dict[str, Any]:
        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            conn.execute(
                """
                UPDATE wallet_configs
                   SET wallet_address = NULL,
                       connection_mode = 'watch_only',
                       trading_mode = 'paper',
                       updated_at = ?
                 WHERE user_id = ?
                """,
                (now, user_id),
            )
            conn.commit()
        finally:
            conn.close()
        return await self.get_status(user_id, force_refresh=False)

    async def check_and_save_proxy(
        self,
        user_id: int,
        *,
        proxy_url: str | None = None,
        save_proxy: bool = True,
        clear_proxy: bool = False,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = self._ensure_row(conn, user_id)
            existing_proxy = self.vault.decrypt(row["proxy_url_enc"])
        finally:
            conn.close()

        if clear_proxy:
            effective_proxy = ""
        elif proxy_url is not None and proxy_url.strip():
            effective_proxy = validate_proxy_url(proxy_url)
        else:
            effective_proxy = existing_proxy

        if self._geoblock_fetcher is not None:
            check_res = await check_polymarket_geoblock(
                effective_proxy or None,
                geoblock_fetcher=self._geoblock_fetcher,
            )
        elif not effective_proxy and not clear_proxy and self._server_geoblock_checker is not None:
            # Prefer VPS-side preflight check (uses /root/sim_bots/.proxy.env when configured on equicore-server)
            check_res = await self._server_geoblock_checker(None)
            if not check_res.get("ok"):
                check_res = await check_polymarket_geoblock(None)
        else:
            check_res = await check_polymarket_geoblock(effective_proxy or None)
            if effective_proxy and not check_res.get("ok") and self._server_geoblock_checker is not None:
                # Private VPS proxies allowlisted strictly for equicore-server IP must be checked from VPS
                vps_res = await self._server_geoblock_checker(effective_proxy)
                if vps_res.get("ok"):
                    check_res = vps_res

        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            if clear_proxy:
                conn.execute(
                    """
                    UPDATE wallet_configs
                       SET proxy_url_enc = NULL,
                           last_geoblock_status = ?,
                           last_geoblock_ip = ?,
                           last_geoblock_country = ?,
                           last_geoblock_region = ?,
                           last_geoblock_checked_at = ?,
                           updated_at = ?
                     WHERE user_id = ?
                    """,
                    (
                        check_res["status"],
                        check_res["ip"],
                        check_res["country"],
                        check_res["region"],
                        check_res["checked_at"],
                        now,
                        user_id,
                    ),
                )
            elif save_proxy and proxy_url is not None and proxy_url.strip():
                conn.execute(
                    """
                    UPDATE wallet_configs
                       SET proxy_url_enc = ?,
                           last_geoblock_status = ?,
                           last_geoblock_ip = ?,
                           last_geoblock_country = ?,
                           last_geoblock_region = ?,
                           last_geoblock_checked_at = ?,
                           updated_at = ?
                     WHERE user_id = ?
                    """,
                    (
                        self.vault.encrypt(effective_proxy),
                        check_res["status"],
                        check_res["ip"],
                        check_res["country"],
                        check_res["region"],
                        check_res["checked_at"],
                        now,
                        user_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE wallet_configs
                       SET last_geoblock_status = ?,
                           last_geoblock_ip = ?,
                           last_geoblock_country = ?,
                           last_geoblock_region = ?,
                           last_geoblock_checked_at = ?,
                           updated_at = ?
                     WHERE user_id = ?
                    """,
                    (
                        check_res["status"],
                        check_res["ip"],
                        check_res["country"],
                        check_res["region"],
                        check_res["checked_at"],
                        now,
                        user_id,
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        status = await self.get_status(user_id, force_refresh=False)
        return {
            "ok": True,
            "check": check_res,
            "wallet": status,
        }

    async def update_limits_and_mode(
        self,
        user_id: int,
        *,
        max_trade_pct: float | None = None,
        daily_stop_loss_pct: float | None = None,
        max_utilization_pct: float | None = None,
        allowed_strategies: list[str] | None = None,
        trading_mode: str | None = None,
        confirm_live: bool = False,
    ) -> dict[str, Any]:
        current_status = await self.get_status(user_id, force_refresh=False)
        cur_limits = current_status["limits"]

        new_max_trade_pct = cur_limits["max_trade_pct"] if max_trade_pct is None else float(max_trade_pct)
        new_stop_loss_pct = (
            cur_limits["daily_stop_loss_pct"] if daily_stop_loss_pct is None else float(daily_stop_loss_pct)
        )
        new_util = (
            cur_limits["max_utilization_pct"] if max_utilization_pct is None else float(max_utilization_pct)
        )
        new_strats = (
            cur_limits["allowed_strategies"]
            if allowed_strategies is None
            else [str(s).strip() for s in allowed_strategies if str(s).strip()]
        )
        new_mode = current_status["trading_mode"] if trading_mode is None else trading_mode.strip().lower()

        if not (0.5 <= new_max_trade_pct <= 25.0):
            raise ValueError("invalid_max_trade_pct")
        if not (1.0 <= new_stop_loss_pct <= 50.0):
            raise ValueError("invalid_daily_stop_loss_pct")
        if not (5.0 <= new_util <= 100.0):
            raise ValueError("invalid_max_utilization_pct")
        if new_mode not in ALLOWED_TRADING_MODES:
            raise ValueError("invalid_trading_mode")

        # Strict safety guardrail before switching out of Paper Mode (or escalating to Full Live)
        switching_to_live = new_mode in ("micro_live", "live") and new_mode != current_status["trading_mode"]
        if switching_to_live:
            if not current_status["readiness"]["can_enable_live"]:
                raise PermissionError("readiness_incomplete")
            if not confirm_live:
                raise PermissionError("live_confirmation_required")

        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            conn.execute(
                """
                UPDATE wallet_configs
                   SET max_trade_pct = ?,
                       daily_stop_loss_pct = ?,
                       max_utilization_pct = ?,
                       allowed_strategies_json = ?,
                       trading_mode = ?,
                       updated_at = ?
                 WHERE user_id = ?
                """,
                (
                    round(new_max_trade_pct, 2),
                    round(new_stop_loss_pct, 1),
                    round(new_util, 1),
                    json.dumps(new_strats, ensure_ascii=False),
                    new_mode,
                    now,
                    user_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        return await self.get_status(user_id, force_refresh=False)

    async def save_clob_credentials(
        self,
        user_id: int,
        *,
        api_key: str,
        api_secret: str,
        api_passphrase: str,
    ) -> dict[str, Any]:
        k = (api_key or "").strip()
        s = (api_secret or "").strip()
        p = (api_passphrase or "").strip()
        if not k or not s or not p:
            raise ValueError("credentials_incomplete")

        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            conn.execute(
                """
                UPDATE wallet_configs
                   SET clob_api_key_enc = ?,
                       clob_api_secret_enc = ?,
                       clob_api_passphrase_enc = ?,
                       updated_at = ?
                 WHERE user_id = ?
                """,
                (
                    self.vault.encrypt(k),
                    self.vault.encrypt(s),
                    self.vault.encrypt(p),
                    now,
                    user_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return await self.get_status(user_id, force_refresh=False)

    async def delete_clob_credentials(self, user_id: int) -> dict[str, Any]:
        now = utc_now_iso()
        conn = self._connect()
        try:
            self._ensure_row(conn, user_id)
            conn.execute(
                """
                UPDATE wallet_configs
                   SET clob_api_key_enc = NULL,
                       clob_api_secret_enc = NULL,
                       clob_api_passphrase_enc = NULL,
                       updated_at = ?
                 WHERE user_id = ?
                """,
                (now, user_id),
            )
            conn.commit()
        finally:
            conn.close()
        return await self.get_status(user_id, force_refresh=False)
