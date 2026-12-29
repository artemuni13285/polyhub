"""Unified Polymarket CLOB order executor for isolated Live bots (`live_poly_copy`, `live_poly_weather`).

Safety architecture:
- Defaults strictly to `LIVE_DRY_RUN` whenever `LIVE_DRY_RUN=true` (default) OR `EXECUTION_MODE != MICRO_LIVE`.
- In `LIVE_DRY_RUN`, validates tick size, Polymarket CLOB minimum (`>= 5` shares, `>= $1`), USD guardrails,
  and proxy routing, constructs the full CLOB payload (and verifies local EIP-712 signing if a private key
  is loaded in memory), and logs `DRY_RUN_ORDER_VALIDATED` — **NEVER sending `POST /order`**.
- In `MICRO_LIVE`, signs and submits `FOK`/`FAK` limit orders via `py-clob-client` routed strictly through
  `POLY_PROXY_URL` (`poly-riga`), reconciles fills, reads on-chain/CLOB `USDC.e` balance, and triggers
  Kill-Switch auto-pause on `5` consecutive CLOB errors or proxy/geoblock failure.
- Integrates read-only with the existing Fernet `SecretVault` from `poly_dashboard/backend/wallet.py`
  plus `chmod 600` files under `/root/live_bots/secrets/`. Secrets live strictly in memory and are NEVER
  written to logs, SQLite, or returned in payloads.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - cryptography is installed in live & dashboard images
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]

logger = logging.getLogger("poly_live.clob_executor")

CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
POLYGON_CHAIN_ID = 137
PUSD_CONTRACT = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDC_E_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
DEPOSIT_WALLET_FACTORY = "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07"
POLYGON_RPC_URLS = (
    "https://polygon-bor-rpc.publicnode.com",
    "https://1rpc.io/matic",
    "https://polygon.drpc.org",
    "https://polygon-rpc.com",
)

MIN_CLOB_SHARES = 5.0
MIN_CLOB_ORDER_USD = 1.0
DEFAULT_TICK_SIZE = 0.01
ALLOWED_ORDER_TYPES = frozenset({"FOK", "FAK"})
ALLOWED_SIDES = frozenset({"BUY", "SELL"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_checksum_address(addr: str) -> str:
    cleaned = (addr or "").strip()
    if not cleaned:
        return ""
    try:
        from eth_utils import to_checksum_address  # type: ignore[import-not-found]

        return str(to_checksum_address(cleaned))
    except Exception:
        return cleaned


def resolve_exchange_order_version(
    book_version: Any = None,
    explicit_version: int | None = None,
) -> int | None:
    """Map Polymarket CLOB /book market version to py-clob-client-v2 exchange signing version.

    - Legacy CTF V1 tokens (/book version absent or 'v1') trade on Exchange V2 -> version=2.
    - Modern PositionManager V2 tokens (/book version 'v2') trade on Exchange V3 -> version=3.
    """
    if explicit_version in (1, 2, 3):
        return int(explicit_version)
    if book_version is None:
        return None
    raw = str(book_version).strip().lower()
    if not raw or raw in ("v1", "1"):
        return 2
    if raw in ("v2", "2", "v3", "3"):
        return 3
    return None


def mask_proxy_url(raw: str | None) -> str:
    """Mask user:password credentials in proxy URLs before logging or returning."""
    if not raw:
        return ""
    try:
        parsed = urlparse(raw.strip())
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        if not scheme or not host:
            return "***"
        if parsed.username or parsed.password:
            return f"{scheme}://***@{host}{port}"
        return f"{scheme}://{host}{port}"
    except Exception:
        return "***"


def _parse_bool_env(raw: str | None, default: bool) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    low = str(raw).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def resolve_execution_mode(
    config_mode: str | None = None,
    *,
    env_mode: str | None = None,
    live_dry_run_env: str | None = None,
) -> str:
    """Resolve effective execution mode with fail-safe LIVE_DRY_RUN dominance.

    Returns one of: ``PAPER``, ``LIVE_DRY_RUN``, ``MICRO_LIVE``.
    """
    raw_mode = (
        env_mode
        if env_mode is not None
        else os.getenv("EXECUTION_MODE", config_mode or "PAPER")
    )
    mode = str(raw_mode or "PAPER").strip().upper()
    if mode in ("LIVE", "MICRO-LIVE", "MICROLIVE"):
        mode = "MICRO_LIVE"
    elif mode in ("DRY_RUN", "DRY-RUN", "LIVE-DRY-RUN"):
        mode = "LIVE_DRY_RUN"
    elif mode not in ("PAPER", "LIVE_DRY_RUN", "MICRO_LIVE"):
        mode = "LIVE_DRY_RUN"

    if mode == "PAPER":
        # Even if config says PAPER, explicit LIVE_DRY_RUN env does not force live unless mode is live.
        return "PAPER"

    # Fail-safe default for live modes: LIVE_DRY_RUN defaults to True!
    raw_dry = live_dry_run_env if live_dry_run_env is not None else os.getenv("LIVE_DRY_RUN", "true")
    dry_flag = _parse_bool_env(raw_dry, default=True)
    if dry_flag:
        return "LIVE_DRY_RUN"
    return "MICRO_LIVE"


def snap_price_to_tick(price: float, tick_size: float = DEFAULT_TICK_SIZE, side: str = "BUY") -> float:
    """Round price to a valid Polymarket CLOB tick within [tick_size, 1 - tick_size]."""
    if tick_size <= 0 or tick_size >= 0.5:
        tick_size = DEFAULT_TICK_SIZE
    d_tick = Decimal(str(tick_size))
    d_price = Decimal(str(price))
    rounding = ROUND_HALF_UP if side.upper() == "BUY" else ROUND_DOWN
    snapped = (d_price / d_tick).quantize(Decimal("1"), rounding=rounding) * d_tick
    lo = d_tick
    hi = Decimal("1") - d_tick
    if snapped < lo:
        snapped = lo
    elif snapped > hi:
        snapped = hi
    return float(snapped)


def calc_clob_taker_fee_usd(
    price: float,
    shares: float,
    *,
    rate: float | None = None,
    exponent: float = 1.0,
    fee_rate_bps: int | None = None,
) -> float:
    """Compute Polymarket CLOB V2/V3 taker fee in USDC.

    Polymarket V2/V3 fee schedule formula:
      ``fee_usdc = rate * (p * (1 - p)) ** exponent * shares``
    where ``rate`` is ``0.01`` for crypto_fees_v2 (default) and ``0.05`` for sports_fees_v3
    (published in Gamma ``feeSchedule.rate``). Note: CLOB ``/fee-rate`` returns the signed max
    cap ``base_fee=1000`` bps (not the effective multiplier), so only explicit rates or
    ``0 < fee_rate_bps < 1000`` override the ``0.01`` baseline.
    """
    p = float(price or 0.0)
    sh = float(shares or 0.0)
    if p <= 0.0 or p >= 1.0 or sh <= 0.0:
        return 0.0
    if rate is not None:
        eff_rate = max(0.0, float(rate))
    elif fee_rate_bps is not None and 0 < int(fee_rate_bps) < 1000:
        eff_rate = float(fee_rate_bps) / 10_000.0
    else:
        eff_rate = 0.01
    if eff_rate <= 0.0:
        return 0.0
    exp = max(0.5, float(exponent or 1.0))
    return round(eff_rate * ((p * (1.0 - p)) ** exp) * sh, 6)


def is_insufficient_balance_error(err_msg: str) -> bool:
    """Detect CLOB balance / allowance failures that must NEVER be masked as SKIP_FOK_UNFILLED."""
    low = str(err_msg or "").lower()
    return (
        "not enough balance" in low
        or "not enough allowance" in low
        or "insufficient balance" in low
        or "insufficient allowance" in low
        or "balance / allowance" in low
        or "balance/allowance" in low
    )


def is_fok_unfilled_error(err_msg: str) -> bool:
    """Detect genuine FOK/FAK liquidity miss (explicitly excluding balance/allowance errors)."""
    if is_insufficient_balance_error(err_msg):
        return False
    low = str(err_msg or "").lower()
    return (
        "couldn't be fully filled" in low
        or "could not be fully filled" in low
        or "fully filled or killed" in low
        or "fully filled" in low
        or "not enough liquidity" in low
        or "no match" in low
        or ("fok" in low and ("killed" in low or "fill" in low))
    )


def _extract_clob_fee_usd(payload: Any) -> float | None:
    """Extract explicit fee in USDC from a CLOB order/trade payload if present."""
    if not isinstance(payload, dict):
        return None
    for key in ("fee_usdc", "fee_usd", "entry_fees_usdc", "fee_amount", "fee_paid", "fee"):
        val = payload.get(key)
        if val is not None and str(val).strip() != "":
            try:
                fval = float(val)
                if math.isfinite(fval) and fval >= 0.0:
                    return round(fval, 6)
            except (TypeError, ValueError):
                continue
    assoc = payload.get("associate_trades")
    if isinstance(assoc, list) and assoc:
        fee_sum = 0.0
        found = False
        for tr in assoc:
            if isinstance(tr, dict):
                f = _extract_clob_fee_usd(tr)
                if f is not None:
                    fee_sum += f
                    found = True
        if found:
            return round(fee_sum, 6)
    return None


class SecretVaultReader:
    """Read-only compatible reader for PolyHub's Fernet SecretVault (.vault_key)."""

    def __init__(self, key_path: Path | str) -> None:
        self.key_path = Path(key_path)
        self._fernet: Any = None
        if Fernet is not None and self.key_path.exists():
            raw = self.key_path.read_bytes().strip()
            if raw:
                self._fernet = Fernet(raw)

    @property
    def available(self) -> bool:
        return self._fernet is not None

    def decrypt(self, ciphertext: str | None) -> str:
        if not ciphertext or self._fernet is None:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.strip().encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, Exception):
            return ""


@dataclass(slots=True)
class LiveCredentials:
    """In-memory credentials for CLOB execution. Never serialize or print secrets."""

    wallet_address: str = ""
    private_key: str = ""
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""
    proxy_url: str = ""
    signature_type: int = 0
    funder_address: str = ""
    source: str = "none"

    @property
    def has_private_key(self) -> bool:
        pk = self.private_key.strip().removeprefix("0x")
        return len(pk) == 64 and all(c in "0123456789abcdefABCDEF" for c in pk)

    @property
    def has_l2_credentials(self) -> bool:
        return bool(self.api_key.strip() and self.api_secret.strip() and self.api_passphrase.strip())

    def __repr__(self) -> str:
        return (
            f"LiveCredentials(wallet={self.wallet_address[:10] + '…' if self.wallet_address else 'none'}, "
            f"funder={self.funder_address[:10] + '…' if self.funder_address else 'none'}, "
            f"sig_type={self.signature_type}, "
            f"has_pk={self.has_private_key}, has_l2={self.has_l2_credentials}, "
            f"proxy={mask_proxy_url(self.proxy_url) or 'none'}, source={self.source})"
        )


def _read_proxy_env_file(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == "POLY_PROXY_URL":
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def load_live_credentials(
    *,
    vault_db_path: str | Path | None = None,
    vault_key_path: str | Path | None = None,
    live_vault_key_path: str | Path | None = None,
    secrets_dir: str | Path | None = None,
    proxy_env_path: str | Path | None = None,
) -> LiveCredentials:
    """Load Live credentials strictly in memory from isolated .live_vault_key + chmod-600 secrets dir + .proxy.env.

    Security invariants (P0-3 / P2-8):
    - Encrypted live secrets (`wallet_private_key.enc`, `clob_credentials.json.enc`) are decrypted
      EXCLUSIVELY with the dedicated live vault key (`/root/live_bots/secrets/.live_vault_key`),
      which is never mounted into `poly_dashboard`.
    - Plaintext private key fallbacks (`wallet_private_key`, `clob_credentials.json`,
      `LIVE_WALLET_PRIVATE_KEY`) are strictly disabled.
    - Dashboard `users.db` is never used to supply live L2 secrets or proxy credentials; only non-secret
      `wallet_address` may be read as a fallback if missing from `clob_credentials.json.enc`.
    """
    _ = vault_key_path  # Deprecated/ignored for live secrets isolation (P0-3)
    creds = LiveCredentials()
    sources: list[str] = []

    sec_dir = Path(
        secrets_dir
        or os.getenv("LIVE_SECRETS_DIR")
        or "/app/secrets"
    )
    live_key_p = Path(
        live_vault_key_path
        or os.getenv("LIVE_VAULT_KEY_PATH")
        or (sec_dir / ".live_vault_key")
    )
    v_db_p = Path(
        vault_db_path
        or os.getenv("POLY_VAULT_DB_PATH")
        or "/vault_ro/users.db"
    )
    proxy_file = Path(
        proxy_env_path
        or os.getenv("POLY_PROXY_ENV_PATH")
        or "/run/secrets/proxy.env"
    )

    live_vault = SecretVaultReader(live_key_p)

    # 1. Read encrypted chmod-600 secrets strictly using the isolated live vault key (.live_vault_key).
    #    Plaintext private key / JSON fallbacks are strictly disabled (P2-8).
    if sec_dir.is_dir() and live_vault.available:
        enc_pk = sec_dir / "wallet_private_key.enc"
        if enc_pk.exists():
            try:
                dec_pk = live_vault.decrypt(enc_pk.read_text(encoding="utf-8").strip())
                if dec_pk:
                    creds.private_key = dec_pk.strip()
                    sources.append("secrets_pk_enc")
            except OSError:
                pass

        enc_clob = sec_dir / "clob_credentials.json.enc"
        if enc_clob.exists():
            try:
                raw_txt = live_vault.decrypt(enc_clob.read_text(encoding="utf-8").strip())
                if raw_txt:
                    data = json.loads(raw_txt)
                    if isinstance(data, dict):
                        if data.get("wallet_address"):
                            creds.wallet_address = str(data["wallet_address"]).strip().lower()
                        if data.get("private_key") and not creds.private_key:
                            creds.private_key = str(data["private_key"]).strip()
                        if data.get("api_key"):
                            creds.api_key = str(data["api_key"]).strip()
                        if data.get("api_secret"):
                            creds.api_secret = str(data["api_secret"]).strip()
                        if data.get("api_passphrase"):
                            creds.api_passphrase = str(data["api_passphrase"]).strip()
                        if data.get("funder_address"):
                            creds.funder_address = str(data["funder_address"]).strip().lower()
                        if data.get("signature_type") is not None:
                            creds.signature_type = int(data["signature_type"])
                        sources.append("secrets:clob_credentials.json.enc")
            except Exception as exc:
                logger.warning("Failed reading clob_credentials.json.enc: %s", type(exc).__name__)

    # 2. Read ONLY non-secret wallet_address fallback from PolyHub users.db (read-only).
    if not creds.wallet_address and v_db_p.exists():
        try:
            conn = sqlite3.connect(f"file:{v_db_p}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT wallet_address
                  FROM wallet_configs
                 ORDER BY user_id ASC
                 LIMIT 1
                """
            ).fetchone()
            conn.close()
            if row is not None and row["wallet_address"]:
                creds.wallet_address = str(row["wallet_address"]).strip().lower()
                sources.append("vault_db_addr")
        except Exception as exc:
            logger.debug("Vault address fallback skipped (%s): %s", v_db_p, exc)

    # 3. Environment variable metadata & explicit proxy mount (.proxy.env) — NO plaintext PK env fallback (P2-8).
    env_proxy = (os.getenv("POLY_PROXY_URL") or "").strip()
    if env_proxy:
        creds.proxy_url = env_proxy
        sources.append("env_proxy")
    elif not creds.proxy_url:
        file_proxy = _read_proxy_env_file(proxy_file)
        if file_proxy:
            creds.proxy_url = file_proxy
            sources.append("proxy_env_file")

    if os.getenv("LIVE_WALLET_ADDRESS"):
        creds.wallet_address = os.getenv("LIVE_WALLET_ADDRESS", "").strip().lower()
    if os.getenv("LIVE_FUNDER_ADDRESS"):
        creds.funder_address = os.getenv("LIVE_FUNDER_ADDRESS", "").strip().lower()
    if os.getenv("LIVE_SIGNATURE_TYPE"):
        try:
            creds.signature_type = int(os.getenv("LIVE_SIGNATURE_TYPE", "0").strip())
        except ValueError:
            pass
    if os.getenv("CLOB_API_KEY") and os.getenv("CLOB_API_SECRET") and os.getenv("CLOB_API_PASSPHRASE"):
        creds.api_key = os.getenv("CLOB_API_KEY", "").strip()
        creds.api_secret = os.getenv("CLOB_API_SECRET", "").strip()
        creds.api_passphrase = os.getenv("CLOB_API_PASSPHRASE", "").strip()
        sources.append("env_l2")

    creds.source = "+".join(sources) if sources else "none"
    return creds


HARD_MAX_ORDER_PCT: float = 10.0  # Absolute safety ceiling (% of equity per single live order)


@dataclass(slots=True)
class WalletSafetyGuardrails:
    """Percentage-based Wallet Safety Guardrails loaded from PolyHub wallet_configs."""

    max_trade_pct: float = 3.0  # % of bot effective_equity (e.g. 3.0 -> 3.0%)
    daily_stop_loss_pct: float = 15.0  # % daily stop-loss
    max_utilization_pct: float = 60.0  # % max capital utilization
    source: str = "default"


def resolve_effective_max_order_pct(
    guardrail_pct: float | None,
    configured_trade_pct: float | None = None,
    *,
    hard_ceiling_pct: float = HARD_MAX_ORDER_PCT,
    config_max_order_pct: float | None = None,
) -> tuple[float | None, bool]:
    """Reconcile wallet_configs.max_trade_pct with bot config trade_size_pct*100.

    Returns ``(effective_max_order_pct, conflict)``:
    - When ``guardrail_pct >= configured_trade_pct`` (healthy, e.g. 4.0% >= 3.5%),
      returns ``(min(guardrail_pct, ceiling), False)`` where ``ceiling`` also enforces
      an optional stricter bot-level ``config_max_order_pct``.
    - When ``guardrail_pct < configured_trade_pct`` (stale users.db guardrail, e.g. 3.0% < 3.5%),
      returns ``(min(configured_trade_pct, ceiling), True)`` so the caller logs an
      explicit WARNING instead of silently rejecting every conv=1.0x signal, while still
      enforcing ``ceiling`` as an absolute upper safety fuse.
    """
    ceiling = max(0.1, float(hard_ceiling_pct))
    if config_max_order_pct is not None and float(config_max_order_pct) > 0.0:
        ceiling = min(ceiling, max(0.1, float(config_max_order_pct)))
    g_pct = float(guardrail_pct) if guardrail_pct is not None and float(guardrail_pct) > 0.0 else 0.0
    c_pct = float(configured_trade_pct) if configured_trade_pct is not None and float(configured_trade_pct) > 0.0 else 0.0
    if g_pct > 0.0 and c_pct > g_pct + 1e-9:
        return round(min(c_pct, ceiling), 4), True
    if g_pct > 0.0:
        return round(min(g_pct, ceiling), 4), False
    if c_pct > 0.0:
        return round(min(c_pct, ceiling), 4), False
    return None, False


def load_wallet_guardrails(
    *,
    vault_db_path: str | Path | None = None,
) -> WalletSafetyGuardrails:
    """Read percentage-based Wallet Safety Guardrails from PolyHub users.db (read-only)."""
    v_db_p = Path(
        vault_db_path
        or os.getenv("POLY_VAULT_DB_PATH")
        or "/vault_ro/users.db"
    )
    if not v_db_p.exists():
        return WalletSafetyGuardrails()
    # On Docker `:ro` mounts (`/vault_ro:ro`), SQLite WAL mode cannot create `-shm`,
    # so `mode=ro` raises OperationalError; fall back to `mode=ro&immutable=1`.
    last_exc: Exception | None = None
    for uri in (f"file:{v_db_p}?mode=ro", f"file:{v_db_p}?mode=ro&immutable=1"):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(wallet_configs)").fetchall()}
            if "max_trade_pct" in cols and "daily_stop_loss_pct" in cols:
                row = conn.execute(
                    """
                    SELECT max_trade_pct, daily_stop_loss_pct, max_utilization_pct
                      FROM wallet_configs
                     ORDER BY user_id ASC
                     LIMIT 1
                    """
                ).fetchone()
                if row is not None:
                    return WalletSafetyGuardrails(
                        max_trade_pct=float(row["max_trade_pct"]),
                        daily_stop_loss_pct=float(row["daily_stop_loss_pct"]),
                        max_utilization_pct=float(row["max_utilization_pct"]),
                        source="vault_db",
                    )
            return WalletSafetyGuardrails()
        except sqlite3.OperationalError as exc:
            last_exc = exc
            continue
        except Exception as exc:
            last_exc = exc
            break
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    if last_exc is not None:
        logger.debug("Wallet guardrails read skipped (%s): %s", v_db_p, last_exc)
    return WalletSafetyGuardrails()


@dataclass(slots=True)
class ClobExecutorConfig:
    execution_mode: str = "LIVE_DRY_RUN"  # PAPER | LIVE_DRY_RUN | MICRO_LIVE
    proxy_url: str = ""
    require_proxy: bool = True
    min_shares: float = MIN_CLOB_SHARES
    min_order_usd: float = MIN_CLOB_ORDER_USD
    max_order_usd: float | None = None  # None = no fixed USD ceiling (pure dynamic %)
    max_order_pct: float | None = None  # Optional % of effective_equity guardrail (e.g. 3.0 -> 3.0%)
    min_order_max_equity_pct: float = 0.05  # Skip if min_order_usd > 5% of effective_equity
    default_tick_size: float = DEFAULT_TICK_SIZE
    fee_rate_bps: int = 125
    max_consecutive_errors: int = 5
    http_timeout_sec: float = 15.0
    clob_host: str = CLOB_API_BASE
    chain_id: int = POLYGON_CHAIN_ID
    reconcile_poll_delays_sec: tuple[float, ...] = (0.65, 0.85, 1.0, 1.2, 1.5)
    post_cancel_reconcile_delay_sec: float = 0.35


@dataclass(slots=True)
class OrderResult:
    ok: bool
    mode: str
    dry_run: bool
    order_id: str = ""
    status: str = ""  # DRY_RUN_VALIDATED | FILLED | PARTIAL | UNFILLED | PENDING_RECONCILE | REJECTED | ERROR
    token_id: str = ""
    side: str = ""
    order_type: str = "FOK"
    limit_price: float = 0.0
    fill_price: float = 0.0
    requested_usd: float = 0.0
    filled_usd: float = 0.0
    shares: float = 0.0
    fee_usd: float = 0.0
    signed: bool = False
    payload: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    error: str = ""
    kill_switch_triggered: bool = False
    kill_switch_reason: str = ""
    needs_reconcile: bool = False
    fee_source: str = ""


@dataclass(slots=True)
class FillReconciliation:
    ok: bool
    order_id: str
    status: str
    filled_shares: float = 0.0
    avg_fill_price: float = 0.0
    filled_usd: float = 0.0
    remaining_shares: float = 0.0
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    fee_usd: float | None = None


class ClobExecutor:
    """Unified Polymarket CLOB execution layer with strict LIVE_DRY_RUN protection and proxy routing."""

    def __init__(
        self,
        cfg: ClobExecutorConfig,
        credentials: LiveCredentials | None = None,
        *,
        clob_client: Any = None,
        geoblock_fetcher: Callable[[str | None], Awaitable[dict[str, Any]]] | None = None,
        rpc_balance_fetcher: Callable[[str], Awaitable[float | None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.credentials = credentials or LiveCredentials(proxy_url=cfg.proxy_url)
        if cfg.proxy_url and not self.credentials.proxy_url:
            self.credentials.proxy_url = cfg.proxy_url
        elif self.credentials.proxy_url and not cfg.proxy_url:
            self.cfg.proxy_url = self.credentials.proxy_url

        self._injected_clob_client = clob_client
        self._clob_client: Any = None
        self._geoblock_fetcher = geoblock_fetcher
        self._rpc_balance_fetcher = rpc_balance_fetcher

        self.consecutive_errors: int = 0
        self.kill_switch_triggered: bool = False
        self.kill_switch_reason: str = ""
        self.last_geoblock: dict[str, Any] | None = None
        self._last_geoblock_ts: float = 0.0
        self._token_order_version_cache: dict[str, int] = {}

    @property
    def mode(self) -> str:
        return self.cfg.execution_mode

    @property
    def is_dry_run(self) -> bool:
        return self.cfg.execution_mode != "MICRO_LIVE"

    @property
    def is_live_contour(self) -> bool:
        return self.cfg.execution_mode in ("LIVE_DRY_RUN", "MICRO_LIVE")

    @property
    def proxy_url(self) -> str:
        return (self.cfg.proxy_url or self.credentials.proxy_url or "").strip()

    @property
    def proxy_masked(self) -> str:
        return mask_proxy_url(self.proxy_url)

    def sync_guardrails(
        self,
        *,
        configured_trade_pct: float | None = None,
        vault_db_path: str | Path | None = None,
        guardrails: WalletSafetyGuardrails | None = None,
        hard_ceiling_pct: float = HARD_MAX_ORDER_PCT,
        config_max_order_pct: float | None = None,
    ) -> tuple[float | None, bool]:
        """Re-read wallet_configs guardrails and reconcile `cfg.max_order_pct` with config trade_size_pct.

        Returns `(effective_max_order_pct, conflict)`. Never drops the hard upper safety fuse.
        """
        g = guardrails if guardrails is not None else load_wallet_guardrails(vault_db_path=vault_db_path)
        prev = self.cfg.max_order_pct
        eff, conflict = resolve_effective_max_order_pct(
            g.max_trade_pct,
            configured_trade_pct,
            hard_ceiling_pct=hard_ceiling_pct,
            config_max_order_pct=config_max_order_pct,
        )
        self.cfg.max_order_pct = eff
        if conflict:
            logger.warning(
                "GUARDRAIL_SYNC_WARNING: wallet_configs.max_trade_pct=%.2f%% (src=%s) < config trade_size_pct=%.2f%% — "
                "using effective max_order_pct=%.2f%% (hard_ceiling=%.1f%%); update users.db wallet_configs!",
                g.max_trade_pct,
                g.source,
                float(configured_trade_pct or 0.0),
                float(eff or 0.0),
                hard_ceiling_pct,
            )
        elif prev != eff:
            logger.info(
                "Hot-sync executor guardrails (src=%s): max_order_pct=%s%% -> %s%% (trade_size_pct=%s%%)",
                g.source,
                f"{prev:.2f}" if prev is not None else "None",
                f"{eff:.2f}" if eff is not None else "None",
                f"{configured_trade_pct:.2f}" if configured_trade_pct is not None else "n/a",
            )
        return eff, conflict

    def _sanitize_error(self, err: Any) -> str:
        msg = str(err)
        for secret in (
            self.proxy_url,
            self.credentials.private_key,
            self.credentials.api_key,
            self.credentials.api_secret,
            self.credentials.api_passphrase,
        ):
            if secret and len(secret) >= 4:
                msg = msg.replace(secret, "***")
        return msg[:300]

    def _record_error(self, context: str, err_msg: str) -> tuple[bool, str]:
        self.consecutive_errors += 1
        logger.error(
            "CLOB executor error (%d/%d) [%s]: %s",
            self.consecutive_errors,
            self.cfg.max_consecutive_errors,
            context,
            err_msg,
        )
        if self.consecutive_errors >= self.cfg.max_consecutive_errors:
            self.kill_switch_triggered = True
            self.kill_switch_reason = (
                f"CLOB consecutive errors {self.consecutive_errors}/{self.cfg.max_consecutive_errors} ({context})"
            )
            return True, self.kill_switch_reason
        return False, ""

    def _record_success(self) -> None:
        self.consecutive_errors = 0

    async def check_geoblock(self, *, force: bool = False) -> dict[str, Any]:
        """Verify Polymarket geoblock status strictly through POLY_PROXY_URL."""
        now = time.monotonic()
        if not force and self.last_geoblock is not None and (now - self._last_geoblock_ts) < 300.0:
            return dict(self.last_geoblock)

        px = self.proxy_url
        if self.cfg.require_proxy and not px:
            res = {
                "ok": False,
                "blocked": True,
                "ip": "",
                "country": "",
                "region": "",
                "proxy_masked": "",
                "checked_at": utc_now_iso(),
                "error": "proxy_not_configured",
            }
            self.last_geoblock = res
            self._last_geoblock_ts = now
            return res

        try:
            if self._geoblock_fetcher is not None:
                data = await self._geoblock_fetcher(px or None)
            else:
                client_kwargs: dict[str, Any] = {
                    "timeout": httpx.Timeout(self.cfg.http_timeout_sec, connect=10.0),
                    "follow_redirects": True,
                }
                if px:
                    client_kwargs["proxy"] = px
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.get(
                        GEOBLOCK_URL,
                        headers={"Accept": "application/json", "User-Agent": "PolyHubLive/1.0"},
                    )
                    resp.raise_for_status()
                    data = resp.json()

            blocked = bool(data.get("blocked", True))
            res = {
                "ok": not blocked,
                "blocked": blocked,
                "ip": str(data.get("ip") or ""),
                "country": str(data.get("country") or ""),
                "region": str(data.get("region") or ""),
                "proxy_masked": self.proxy_masked,
                "checked_at": utc_now_iso(),
                "error": "geoblocked" if blocked else None,
            }
            self.last_geoblock = res
            self._last_geoblock_ts = now
            if blocked:
                logger.error(
                    "Geoblock BLOCKED via %s (country=%s ip=%s)",
                    self.proxy_masked or "direct",
                    res["country"],
                    res["ip"],
                )
            else:
                logger.info(
                    "Geoblock ALLOWED via %s (country=%s ip=%s)",
                    self.proxy_masked or "direct",
                    res["country"],
                    res["ip"],
                )
            return res
        except Exception as exc:
            err = self._sanitize_error(exc)
            res = {
                "ok": False,
                "blocked": True,
                "ip": "",
                "country": "",
                "region": "",
                "proxy_masked": self.proxy_masked,
                "checked_at": utc_now_iso(),
                "error": err,
            }
            self.last_geoblock = res
            self._last_geoblock_ts = now
            return res

    def _configure_py_clob_proxy(self, proxy_url: str) -> None:
        """Ensure py-clob-client-v2 / py-clob-client internal httpx client routes strictly through POLY_PROXY_URL."""
        if not proxy_url:
            return
        os.environ["HTTP_PROXY"] = proxy_url
        os.environ["HTTPS_PROXY"] = proxy_url
        for mod_name in ("py_clob_client_v2.http_helpers.helpers", "py_clob_client.http_helpers.helpers"):
            try:
                import importlib

                clob_helpers = importlib.import_module(mod_name)
                clob_helpers._http_client = httpx.Client(
                    http2=True,
                    proxy=proxy_url,
                    timeout=httpx.Timeout(self.cfg.http_timeout_sec, connect=10.0),
                )
            except Exception as exc:
                logger.debug("%s proxy patch note: %s", mod_name, self._sanitize_error(exc))

    @staticmethod
    def _import_clob_sdk() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
        """Prefer Polymarket CLOB V2 SDK (py_clob_client_v2), falling back to legacy py_clob_client."""
        try:
            from py_clob_client_v2 import (  # type: ignore[import-not-found]
                ApiCreds,
                AssetType,
                BalanceAllowanceParams,
                ClobClient,
                OpenOrderParams,
                OrderArgs,
                OrderType,
            )

            return ClobClient, ApiCreds, OrderArgs, OrderType, AssetType, BalanceAllowanceParams, OpenOrderParams
        except ImportError:
            from py_clob_client.client import ClobClient  # type: ignore[import-not-found]
            from py_clob_client.clob_types import (  # type: ignore[import-not-found]
                ApiCreds,
                AssetType,
                BalanceAllowanceParams,
                OpenOrderParams,
                OrderArgs,
                OrderType,
            )

            return ClobClient, ApiCreds, OrderArgs, OrderType, AssetType, BalanceAllowanceParams, OpenOrderParams

    def _get_or_init_clob_client(self, *, require_l2: bool = True) -> Any:
        if self._injected_clob_client is not None:
            return self._injected_clob_client
        if self._clob_client is not None:
            return self._clob_client

        try:
            ClobClient, ApiCreds, *_ = self._import_clob_sdk()
        except ImportError as exc:
            raise RuntimeError("py-clob-client-v2 is not installed") from exc

        if self.proxy_url:
            self._configure_py_clob_proxy(self.proxy_url)

        if not self.credentials.has_private_key:
            raise RuntimeError("wallet_private_key_not_configured")

        kwargs: dict[str, Any] = {
            "host": self.cfg.clob_host,
            "key": self.credentials.private_key,
            "chain_id": self.cfg.chain_id,
            "signature_type": int(self.credentials.signature_type),
        }
        if self.credentials.funder_address:
            kwargs["funder"] = _to_checksum_address(self.credentials.funder_address)

        client = ClobClient(**kwargs)
        logger.info(
            "Initialized Polymarket CLOB V2 client (sig_type=%d, funder=%s, proxy=%s)",
            int(self.credentials.signature_type),
            (self.credentials.funder_address[:10] + "…" + self.credentials.funder_address[-4:])
            if len(self.credentials.funder_address) >= 14
            else (self.credentials.funder_address or "EOA"),
            self.proxy_masked or "direct",
        )
        if self.credentials.has_l2_credentials:
            client.set_api_creds(
                ApiCreds(
                    api_key=self.credentials.api_key,
                    api_secret=self.credentials.api_secret,
                    api_passphrase=self.credentials.api_passphrase,
                )
            )
        elif require_l2:
            raise RuntimeError("clob_l2_credentials_not_configured")

        self._clob_client = client
        return client

    def _local_dry_run_sign_check(self, payload: dict[str, Any]) -> tuple[bool, str]:
        """Verify EIP-712 signing locally in LIVE_DRY_RUN without ever posting to CLOB."""
        if not self.credentials.has_private_key:
            return False, "no_private_key_loaded"

        # Prefer py-clob-client-v2 local OrderArgs signing if available (no POST /order!)
        try:
            _, _, OrderArgs, *_ = self._import_clob_sdk()

            client = self._get_or_init_clob_client(require_l2=False)
            order_args = OrderArgs(
                token_id=str(payload["token_id"]),
                price=float(payload["price"]),
                size=float(payload["size_shares"]),
                side=str(payload["side"]),
            )
            signed = client.create_order(order_args)
            if signed is not None:
                return True, "py_clob_v2_eip712_signed"
        except Exception as exc:
            logger.debug("py-clob-client local sign fallback: %s", self._sanitize_error(exc))

        # Fallback: verify EIP-712 typed-data signature via eth_account
        try:
            from eth_account import Account  # type: ignore[import-not-found]
            from eth_account.messages import encode_typed_data  # type: ignore[import-not-found]

            typed = {
                "types": {
                    "EIP712Domain": [
                        {"name": "name", "type": "string"},
                        {"name": "version", "type": "string"},
                        {"name": "chainId", "type": "uint256"},
                    ],
                    "DryRunOrder": [
                        {"name": "tokenId", "type": "string"},
                        {"name": "side", "type": "string"},
                        {"name": "priceMicro", "type": "uint256"},
                        {"name": "sharesMicro", "type": "uint256"},
                    ],
                },
                "primaryType": "DryRunOrder",
                "domain": {
                    "name": "Polymarket CTF Exchange",
                    "version": "1",
                    "chainId": int(self.cfg.chain_id),
                },
                "message": {
                    "tokenId": str(payload["token_id"]),
                    "side": str(payload["side"]),
                    "priceMicro": int(round(float(payload["price"]) * 1_000_000)),
                    "sharesMicro": int(round(float(payload["size_shares"]) * 1_000_000)),
                },
            }
            signable = encode_typed_data(full_message=typed)
            sig = Account.sign_message(signable, private_key=self.credentials.private_key)
            if getattr(sig, "signature", None):
                return True, "eth_account_eip712_signed"
        except Exception as exc:
            return False, f"sign_error:{self._sanitize_error(exc)}"

        return False, "sign_unavailable"

    async def place_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size_usd: float,
        order_type: str = "FOK",
        *,
        shares: float | None = None,
        tick_size: float | None = None,
        neg_risk: bool = False,
        book_version: str | None = None,
        order_version: int | None = None,
        market_label: str = "",
        effective_equity_usd: float | None = None,
        fee_schedule_rate: float | None = None,
        fee_schedule_exponent: float = 1.0,
    ) -> OrderResult:
        """Validate and execute (or dry-run validate) a Polymarket CLOB order."""
        mode = self.cfg.execution_mode
        dry_run = self.is_dry_run
        norm_side = str(side or "").strip().upper()
        norm_type = str(order_type or "FOK").strip().upper()
        tid = str(token_id or "").strip()

        if self.kill_switch_triggered:
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="REJECTED",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                reason="KILL_SWITCH_ACTIVE",
                error=self.kill_switch_reason,
                kill_switch_triggered=True,
                kill_switch_reason=self.kill_switch_reason,
            )

        if not tid:
            return OrderResult(
                ok=False, mode=mode, dry_run=dry_run, status="REJECTED",
                token_id=tid, side=norm_side, order_type=norm_type,
                reason="INVALID_TOKEN_ID", error="token_id is empty",
            )
        if norm_side not in ALLOWED_SIDES:
            return OrderResult(
                ok=False, mode=mode, dry_run=dry_run, status="REJECTED",
                token_id=tid, side=norm_side, order_type=norm_type,
                reason="INVALID_SIDE", error=f"unsupported side: {norm_side}",
            )
        if norm_type not in ALLOWED_ORDER_TYPES:
            return OrderResult(
                ok=False, mode=mode, dry_run=dry_run, status="REJECTED",
                token_id=tid, side=norm_side, order_type=norm_type,
                reason="INVALID_ORDER_TYPE", error=f"unsupported order_type: {norm_type}",
            )
        if not math.isfinite(price) or price <= 0.0 or price >= 1.0:
            return OrderResult(
                ok=False, mode=mode, dry_run=dry_run, status="REJECTED",
                token_id=tid, side=norm_side, order_type=norm_type,
                reason="INVALID_PRICE", error=f"price out of (0,1): {price}",
            )

        effective_tick = float(tick_size or self.cfg.default_tick_size)
        limit_price = snap_price_to_tick(price, tick_size=effective_tick, side=norm_side)

        if shares is not None:
            calc_shares = round(float(shares), 4)
            calc_usd = round(calc_shares * limit_price, 4)
        else:
            calc_usd = round(float(size_usd), 4)
            # Floor to 4 decimals so calc_shares * limit_price never exceeds requested size_usd
            calc_shares = (
                math.floor((calc_usd / limit_price) * 10_000.0 + 1e-9) / 10_000.0
                if limit_price > 0
                else 0.0
            )

        # Polymarket CLOB hard minimum checks
        if calc_shares < self.cfg.min_shares - 1e-6:
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="REJECTED",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=calc_shares,
                reason="SKIP_MIN_SIZE",
                error=f"shares={calc_shares:.4f} < CLOB min {self.cfg.min_shares:.1f}",
            )

        if norm_side == "BUY" and calc_usd < self.cfg.min_order_usd - 1e-6:
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="REJECTED",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=calc_shares,
                reason="SKIP_MIN_USD",
                error=f"size_usd=${calc_usd:.2f} < CLOB min ${self.cfg.min_order_usd:.2f}",
            )

        if (
            norm_side == "BUY"
            and self.cfg.max_order_usd is not None
            and self.cfg.max_order_usd > 0
            and calc_usd > self.cfg.max_order_usd + 1e-6
        ):
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="REJECTED",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=calc_shares,
                reason="SKIP_MAX_ORDER_GUARD",
                error=f"size_usd=${calc_usd:.2f} > hard cap ${self.cfg.max_order_usd:.2f}",
            )

        if norm_side == "BUY" and effective_equity_usd is not None and effective_equity_usd > 0.0:
            if (
                self.cfg.min_order_usd > 0.0
                and self.cfg.min_order_max_equity_pct > 0.0
                and self.cfg.min_order_usd > self.cfg.min_order_max_equity_pct * effective_equity_usd + 1e-9
            ):
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=dry_run,
                    status="REJECTED",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=calc_shares,
                    reason="SKIP_MIN_ORDER_EQUITY_GUARD",
                    error=(
                        f"min_order_usd=${self.cfg.min_order_usd:.2f} > "
                        f"{self.cfg.min_order_max_equity_pct * 100:.1f}% of eq=${effective_equity_usd:.2f}"
                    ),
                )
            if self.cfg.max_order_pct is not None and self.cfg.max_order_pct > 0.0:
                pct_cap_usd = effective_equity_usd * (self.cfg.max_order_pct / 100.0)
                # Allow technical CLOB floor min_order_usd when still <= min_order_max_equity_pct (5%)
                allowed_usd = max(pct_cap_usd, self.cfg.min_order_usd)
                if calc_usd > allowed_usd + 0.01:
                    return OrderResult(
                        ok=False,
                        mode=mode,
                        dry_run=dry_run,
                        status="REJECTED",
                        token_id=tid,
                        side=norm_side,
                        order_type=norm_type,
                        limit_price=limit_price,
                        requested_usd=calc_usd,
                        shares=calc_shares,
                        reason="SKIP_MAX_ORDER_PCT_GUARD",
                        error=(
                            f"size_usd=${calc_usd:.2f} > {self.cfg.max_order_pct:.1f}% "
                            f"of eq=${effective_equity_usd:.2f} (cap=${allowed_usd:.2f})"
                        ),
                    )

        # Proxy requirement check for live contour
        if self.cfg.require_proxy and not self.proxy_url:
            ks, ks_reason = self._record_error("proxy_missing", "POLY_PROXY_URL not configured")
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="ERROR",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=calc_shares,
                reason="PROXY_REQUIRED",
                error="POLY_PROXY_URL is required for Live contour",
                kill_switch_triggered=ks,
                kill_switch_reason=ks_reason,
            )

        geo = await self.check_geoblock(force=False)
        if geo.get("blocked", True):
            self.kill_switch_triggered = True
            self.kill_switch_reason = (
                f"Proxy/Geoblock failed: country={geo.get('country') or '?'} err={geo.get('error') or 'blocked'}"
            )
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=dry_run,
                status="ERROR",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=calc_shares,
                reason="PROXY_GEOBLOCK_FAILED",
                error=self.kill_switch_reason,
                kill_switch_triggered=True,
                kill_switch_reason=self.kill_switch_reason,
            )

        payload: dict[str, Any] = {
            "token_id": tid,
            "side": norm_side,
            "price": limit_price,
            "size_shares": calc_shares,
            "size_usd": round(calc_usd, 2),
            "order_type": norm_type,
            "tick_size": effective_tick,
            "neg_risk": bool(neg_risk),
            "fee_rate_bps": int(self.cfg.fee_rate_bps),
            "proxy": self.proxy_masked or "direct",
            "mode": mode,
            "timestamp": utc_now_iso(),
        }

        # =====================================================================
        # MODE 1: LIVE_DRY_RUN (NEVER sends POST /order to Polymarket CLOB!)
        # =====================================================================
        if dry_run:
            signed, sign_note = self._local_dry_run_sign_check(payload)
            dry_order_id = f"dry_{uuid.uuid4().hex[:12]}"
            est_fee = round(calc_usd * (self.cfg.fee_rate_bps / 10_000.0), 4)
            logger.info(
                "DRY_RUN_ORDER_VALIDATED [%s] id=%s side=%s token=%s price=$%.4f shares=%.2f "
                "usd=$%.2f type=%s signed=%s (%s) proxy=%s %s",
                mode,
                dry_order_id,
                norm_side,
                tid[:14],
                limit_price,
                calc_shares,
                calc_usd,
                norm_type,
                signed,
                sign_note,
                self.proxy_masked or "none",
                market_label[:50],
            )
            self._record_success()
            return OrderResult(
                ok=True,
                mode=mode,
                dry_run=True,
                order_id=dry_order_id,
                status="DRY_RUN_VALIDATED",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                fill_price=limit_price,
                requested_usd=calc_usd,
                filled_usd=calc_usd,
                shares=calc_shares,
                fee_usd=est_fee,
                signed=signed,
                payload=payload,
                reason=f"DRY_RUN_ORDER_VALIDATED ({sign_note})",
            )

        # =====================================================================
        # MODE 2: MICRO_LIVE (Real EIP-712 signing + POST /order via poly-riga)
        # =====================================================================
        try:
            client = self._get_or_init_clob_client(require_l2=True)
            resolved_ver = resolve_exchange_order_version(book_version, order_version)
            if resolved_ver is not None:
                self._token_order_version_cache[tid] = resolved_ver
            resp = await asyncio.to_thread(
                self._submit_order_sync,
                client,
                tid,
                norm_side,
                limit_price,
                calc_shares,
                calc_usd,
                norm_type,
                resolved_ver,
                self._token_order_version_cache,
            )
            order_id = str(resp.get("orderID") or resp.get("order_id") or resp.get("id") or "")
            raw_status = str(resp.get("status") or "").upper()
            raw_err = str(resp.get("errorMsg") or resp.get("error") or "").strip()
            unfilled_statuses = {"CANCELED", "CANCELLED", "KILLED", "EXPIRED", "UNMATCHED"}
            if (not order_id and not resp.get("success", False)) or (
                resp.get("success") is False and raw_err
            ):
                err_msg = self._sanitize_error(raw_err or resp)
                # P1-4: NEVER mask insufficient balance/allowance as SKIP_FOK_UNFILLED!
                if is_insufficient_balance_error(err_msg):
                    ks, ks_reason = self._record_error("clob_insufficient_balance", err_msg)
                    return OrderResult(
                        ok=False,
                        mode=mode,
                        dry_run=False,
                        order_id=order_id,
                        status="ERROR",
                        token_id=tid,
                        side=norm_side,
                        order_type=norm_type,
                        limit_price=limit_price,
                        requested_usd=calc_usd,
                        shares=0.0,
                        signed=True,
                        payload=payload,
                        reason="CLOB_INSUFFICIENT_BALANCE",
                        error=err_msg,
                        kill_switch_triggered=ks,
                        kill_switch_reason=ks_reason,
                        needs_reconcile=False,
                    )
                if is_fok_unfilled_error(err_msg):
                    self._record_success()
                    return OrderResult(
                        ok=False,
                        mode=mode,
                        dry_run=False,
                        order_id=order_id,
                        status="UNFILLED",
                        token_id=tid,
                        side=norm_side,
                        order_type=norm_type,
                        limit_price=limit_price,
                        requested_usd=calc_usd,
                        shares=0.0,
                        signed=True,
                        payload=payload,
                        reason="SKIP_FOK_UNFILLED",
                        error=err_msg,
                    )
                ks, ks_reason = self._record_error("post_order_rejected", err_msg)
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=False,
                    order_id=order_id,
                    status="REJECTED",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=0.0,
                    signed=True,
                    payload=payload,
                    reason="CLOB_ORDER_REJECTED",
                    error=err_msg,
                    kill_switch_triggered=ks,
                    kill_switch_reason=ks_reason,
                )

            if raw_status in unfilled_statuses and not order_id:
                self._record_success()
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=False,
                    order_id="",
                    status="UNFILLED",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=0.0,
                    signed=True,
                    payload=payload,
                    reason="SKIP_FOK_UNFILLED",
                    error=f"order_status={raw_status}",
                )

            pending_statuses = {"DELAYED", "LIVE", "PENDING", "OPEN", "SUBMITTED"}
            poll_delays = self.cfg.reconcile_poll_delays_sec or (0.65, 0.85, 1.0, 1.2, 1.5)
            if order_id and raw_status in pending_statuses:
                # Live sports markets apply a 1-3s matching delay (status='delayed'); poll until settled
                recon = FillReconciliation(ok=False, order_id=order_id, status=raw_status)
                for delay_sec in poll_delays:
                    if delay_sec > 0.0:
                        await asyncio.sleep(delay_sec)
                    recon = await self.reconcile_fill(order_id)
                    if recon.filled_shares > 0.0:
                        break
                    if recon.ok and recon.status.upper() not in pending_statuses:
                        break
            else:
                recon = await self.reconcile_fill(order_id) if order_id else FillReconciliation(
                    ok=True,
                    order_id=order_id,
                    status=raw_status or "SUBMITTED",
                    filled_shares=calc_shares if raw_status == "MATCHED" else 0.0,
                    avg_fill_price=limit_price,
                    filled_usd=calc_usd if raw_status == "MATCHED" else 0.0,
                )
                # Retry once briefly if post_order said MATCHED but get_order hasn't indexed fill yet
                if order_id and raw_status == "MATCHED" and recon.filled_shares <= 0.0:
                    if self.cfg.post_cancel_reconcile_delay_sec > 0.0:
                        await asyncio.sleep(self.cfg.post_cancel_reconcile_delay_sec)
                    recon = await self.reconcile_fill(order_id)
                elif order_id and recon.ok and recon.status.upper() in pending_statuses and recon.filled_shares <= 0.0:
                    for delay_sec in poll_delays[:3]:
                        if delay_sec > 0.0:
                            await asyncio.sleep(delay_sec)
                        recon = await self.reconcile_fill(order_id)
                        if recon.filled_shares > 0.0 or (recon.ok and recon.status.upper() not in pending_statuses):
                            break

            # Fallback to post_order takingAmount/makingAmount if get_order didn't return size_matched yet
            resp_shares = 0.0
            resp_usd = 0.0
            try:
                taking = float(resp.get("takingAmount") or 0.0)
                making = float(resp.get("makingAmount") or 0.0)
                if taking > 0.0 and making > 0.0:
                    if norm_side == "BUY":
                        resp_shares = taking
                        resp_usd = making
                    else:
                        resp_shares = making
                        resp_usd = taking
            except (TypeError, ValueError):
                pass

            # P0-2: If order is STILL DELAYED/LIVE (or reconcile failed) with 0 observed fill,
            # actively cancel(order_id) on CLOB V2 and do a FINAL reconcile_fill AFTER cancel!
            # Only a confirmed terminal 0-fill after cancel may be treated as UNFILLED.
            recon_st_upper = (recon.status or raw_status or "").upper()
            still_hanging = (
                bool(order_id)
                and recon.filled_shares <= 0.0
                and resp_shares <= 0.0
                and raw_status != "MATCHED"
                and (not recon.ok or recon_st_upper in pending_statuses)
            )
            if still_hanging:
                logger.warning(
                    "P0-2: Order %s still %s after reconcile window — cancelling via CLOB V2 and re-reconciling",
                    order_id[:18],
                    recon_st_upper or "UNKNOWN",
                )
                cancel_res = await self.cancel_order(order_id)
                if self.cfg.post_cancel_reconcile_delay_sec > 0.0:
                    await asyncio.sleep(self.cfg.post_cancel_reconcile_delay_sec)
                recon = await self.reconcile_fill(order_id)
                recon_st_upper = (recon.status or "").upper()
                if recon.filled_shares > 0.0:
                    logger.warning(
                        "P0-2: Order %s FILLED right before cancel (shares=%.4f @ $%.4f) — recording fill!",
                        order_id[:18],
                        recon.filled_shares,
                        recon.avg_fill_price or limit_price,
                    )
                elif not recon.ok or recon_st_upper in pending_statuses:
                    err_detail = (
                        f"order_still_pending_after_cancel (status={recon_st_upper or 'UNKNOWN'}, "
                        f"cancel_ok={cancel_res.get('ok')}, err={recon.error or cancel_res.get('error', '')})"
                    )
                    ks, ks_reason = self._record_error("pending_order_unresolved", err_detail)
                    return OrderResult(
                        ok=False,
                        mode=mode,
                        dry_run=False,
                        order_id=order_id,
                        status="PENDING_RECONCILE",
                        token_id=tid,
                        side=norm_side,
                        order_type=norm_type,
                        limit_price=limit_price,
                        requested_usd=calc_usd,
                        shares=0.0,
                        signed=True,
                        payload=payload,
                        reason="CLOB_ORDER_PENDING_RECONCILE",
                        error=err_detail,
                        kill_switch_triggered=ks,
                        kill_switch_reason=ks_reason,
                        needs_reconcile=True,
                    )

            if recon.filled_shares > 0.0:
                filled_shares = recon.filled_shares
                # Prefer actual post_order taking/making ratio if it reflects exact multi-level fill price
                if (
                    resp_shares > 0.0
                    and resp_usd > 0.0
                    and abs(resp_shares - filled_shares) <= max(0.01, filled_shares * 0.005)
                ):
                    filled_usd = round(resp_usd, 4)
                    fill_price = round(filled_usd / filled_shares, 6)
                else:
                    fill_price = recon.avg_fill_price if recon.avg_fill_price > 0.0 else limit_price
                    filled_usd = round(filled_shares * fill_price, 4)
            elif resp_shares > 0.0:
                filled_shares = round(resp_shares, 4)
                filled_usd = round(resp_usd, 4)
                fill_price = round(filled_usd / filled_shares, 6) if filled_shares > 0 else limit_price
            elif raw_status == "MATCHED" and not recon.ok:
                # Order explicitly matched on CLOB, reconcile call transiently failed
                filled_shares = calc_shares
                fill_price = limit_price
                filled_usd = round(filled_shares * fill_price, 4)
            else:
                # Verified terminal 0-fill (e.g. CANCELED/KILLED/UNMATCHED with 0 matched shares) -> NEVER fabricate fill!
                term_status = (recon.status or raw_status or "UNFILLED").upper()
                self._record_success()
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=False,
                    order_id=order_id,
                    status="UNFILLED",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=0.0,
                    signed=True,
                    payload=payload,
                    reason="SKIP_FOK_UNFILLED",
                    error=f"zero_fill (status={term_status})",
                )

            # P1-1: Real CLOB V2/V3 fee — prefer explicit CLOB trade/order fee, fallback to exact
            # V2/V3 taker formula `rate * (p * (1 - p)) ** exponent * shares` (0.01 crypto / 0.05 sports).
            explicit_fee = recon.fee_usd if recon.fee_usd is not None else _extract_clob_fee_usd(resp)
            if explicit_fee is not None:
                fee_usd = round(explicit_fee, 6)
                fee_source = "clob_actual"
            else:
                fee_usd = calc_clob_taker_fee_usd(
                    fill_price,
                    filled_shares,
                    rate=fee_schedule_rate,
                    exponent=fee_schedule_exponent,
                    fee_rate_bps=None if fee_schedule_rate is not None else self.cfg.fee_rate_bps,
                )
                fee_source = "clob_v2_formula"

            final_status = (
                "PARTIAL"
                if recon.ok and recon.remaining_shares > 1e-4 and filled_shares < calc_shares - 1e-4
                else (recon.status or raw_status or "FILLED")
            )
            self._record_success()
            return OrderResult(
                ok=True,
                mode=mode,
                dry_run=False,
                order_id=order_id,
                status=final_status,
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                fill_price=fill_price,
                requested_usd=calc_usd,
                filled_usd=filled_usd,
                shares=filled_shares,
                fee_usd=fee_usd,
                signed=True,
                payload=payload,
                reason=f"LIVE_ORDER_{final_status}",
                fee_source=fee_source,
            )
        except Exception as exc:
            err_msg = self._sanitize_error(exc)
            # P1-4: Explicitly classify balance / allowance exceptions as ERROR + Kill-Switch counter
            if is_insufficient_balance_error(err_msg):
                ks, ks_reason = self._record_error("clob_insufficient_balance", err_msg)
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=False,
                    order_id="",
                    status="ERROR",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=0.0,
                    signed=True,
                    payload=payload,
                    reason="CLOB_INSUFFICIENT_BALANCE",
                    error=err_msg,
                    kill_switch_triggered=ks,
                    kill_switch_reason=ks_reason,
                    needs_reconcile=False,
                )
            # py-clob-client-v2 raises PolyApiException(400) when a FOK order cannot be fully filled —
            # this is normal liquidity/slippage behavior, NOT a transport/auth error, so never trip Kill-Switch.
            if is_fok_unfilled_error(err_msg):
                self._record_success()
                return OrderResult(
                    ok=False,
                    mode=mode,
                    dry_run=False,
                    order_id="",
                    status="UNFILLED",
                    token_id=tid,
                    side=norm_side,
                    order_type=norm_type,
                    limit_price=limit_price,
                    requested_usd=calc_usd,
                    shares=0.0,
                    signed=True,
                    payload=payload,
                    reason="SKIP_FOK_UNFILLED",
                    error=err_msg,
                )
            ks, ks_reason = self._record_error("post_order_exception", err_msg)
            return OrderResult(
                ok=False,
                mode=mode,
                dry_run=False,
                status="ERROR",
                token_id=tid,
                side=norm_side,
                order_type=norm_type,
                limit_price=limit_price,
                requested_usd=calc_usd,
                shares=0.0,
                signed=False,
                payload=payload,
                reason="CLOB_ORDER_ERROR",
                error=err_msg,
                kill_switch_triggered=ks,
                kill_switch_reason=ks_reason,
                needs_reconcile=True,
            )

    @classmethod
    def _detect_token_order_version_sync(
        cls,
        client: Any,
        token_id: str,
        explicit_version: int | None = None,
        version_cache: dict[str, int] | None = None,
    ) -> int:
        if explicit_version in (1, 2, 3):
            if version_cache is not None:
                version_cache[token_id] = int(explicit_version)
            return int(explicit_version)
        if version_cache is not None and token_id in version_cache:
            return int(version_cache[token_id])

        detected = 2
        get_ob = getattr(client, "get_order_book", None)
        if callable(get_ob):
            try:
                ob = get_ob(token_id)
                bv = ob.get("version") if isinstance(ob, dict) else getattr(ob, "version", None)
                mapped = resolve_exchange_order_version(bv)
                if mapped is not None:
                    detected = mapped
            except Exception as exc:
                logger.debug("Orderbook version probe skipped for %s: %s", token_id[:14], exc)
        if version_cache is not None:
            version_cache[token_id] = detected
        return detected

    @classmethod
    def _submit_order_sync(
        cls,
        client: Any,
        token_id: str,
        side: str,
        price: float,
        size_shares: float,
        size_usd: float,
        order_type: str,
        order_version: int | None = None,
        version_cache: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        try:
            _, _, OrderArgs, OrderType, *_ = cls._import_clob_sdk()
            try:
                from py_clob_client_v2 import (  # type: ignore[import-not-found]
                    MarketOrderArgs,
                    PartialCreateOrderOptions,
                )
            except ImportError:
                try:
                    from py_clob_client.clob_types import MarketOrderArgs  # type: ignore[import-not-found]
                except ImportError:
                    MarketOrderArgs = None
                PartialCreateOrderOptions = None

            ot = OrderType.FOK if order_type == "FOK" else OrderType.FAK
            resolved_ver = cls._detect_token_order_version_sync(
                client, token_id, explicit_version=order_version, version_cache=version_cache
            )
            use_market_order = (
                order_type in ("FOK", "FAK")
                and MarketOrderArgs is not None
                and callable(getattr(client, "create_market_order", None))
            )

            def _sign_and_post(ver: int) -> Any:
                opts = PartialCreateOrderOptions(version=ver) if PartialCreateOrderOptions is not None else None
                if use_market_order:
                    # Polymarket FOK/FAK rule: BUY maker amount (USD) max 2 decimals, taker (shares) max 4 decimals;
                    # SELL maker amount (shares) max 2 decimals, taker (USD) max 4 decimals.
                    mkt_amount = (
                        math.floor(float(size_usd) * 100.0 + 1e-9) / 100.0
                        if side == "BUY"
                        else math.floor(float(size_shares) * 100.0 + 1e-9) / 100.0
                    )
                    mkt_args = MarketOrderArgs(
                        token_id=token_id,
                        amount=mkt_amount,
                        side=side,
                        price=price,
                        order_type=ot,
                    )
                    signed_order = (
                        client.create_market_order(mkt_args, opts)
                        if opts is not None
                        else client.create_market_order(mkt_args)
                    )
                else:
                    order_args = OrderArgs(token_id=token_id, price=price, size=size_shares, side=side)
                    signed_order = (
                        client.create_order(order_args, opts)
                        if opts is not None
                        else client.create_order(order_args)
                    )
                return client.post_order(signed_order, ot)

            try:
                res = _sign_and_post(resolved_ver)
            except Exception as exc:
                err_low = str(exc).lower()
                if (
                    PartialCreateOrderOptions is not None
                    and resolved_ver in (2, 3)
                    and (
                        "signature does not match order hash" in err_low
                        or "invalid poly_1271 signature" in err_low
                    )
                ):
                    alt_ver = 3 if resolved_ver == 2 else 2
                    logger.warning(
                        "POLY_1271 order hash mismatch on version=%d for token %s — retrying with version=%d",
                        resolved_ver,
                        token_id[:14],
                        alt_ver,
                    )
                    if version_cache is not None:
                        version_cache[token_id] = alt_ver
                    res = _sign_and_post(alt_ver)
                else:
                    raise
        except ImportError:
            # Support duck-typed injected client in unit tests
            signed_order = client.create_order(
                {"token_id": token_id, "price": price, "size": size_shares, "side": side}
            )
            res = client.post_order(signed_order, order_type)
        return res if isinstance(res, dict) else {"raw": res}

    @staticmethod
    def _parse_balance_allowance_response(res: Any) -> dict[str, Any] | None:
        if not isinstance(res, dict) or res.get("balance") is None:
            return None
        raw_str = str(res["balance"]).strip()
        if not raw_str:
            return None
        bal_exact = round(float(raw_str), 6) if "." in raw_str else round(int(raw_str) / 1e6, 6)
        bal = round(bal_exact, 2)
        allowances = res.get("allowances")
        allow_map = allowances if isinstance(allowances, dict) else {}
        nonzero = 0
        for v in allow_map.values():
            try:
                if int(str(v or "0").strip()) > 0:
                    nonzero += 1
            except (ValueError, TypeError):
                continue
        return {
            "balance_usd": bal,
            "balance_usd_exact": bal_exact,
            "nonzero_allowances": nonzero,
            "total_allowances": len(allow_map),
            "allowances": allow_map,
        }

    async def get_collateral_status(self, *, auto_refresh: bool = True) -> dict[str, Any] | None:
        """Read CLOB V2 collateral (pUSD) balance & allowances, auto-calling update_balance_allowance if zero."""
        if self.is_dry_run or not self.credentials.has_l2_credentials:
            return None
        try:
            client = self._get_or_init_clob_client(require_l2=True)
            info = await asyncio.to_thread(
                self._get_clob_collateral_status_sync,
                client,
                self.credentials.signature_type,
                auto_refresh,
            )
            return info
        except Exception as exc:
            logger.warning("CLOB get_collateral_status failed: %s", self._sanitize_error(exc))
            return None

    async def get_usdc_balance(self, *, exact: bool = False) -> float | None:
        """Read live collateral balance (pUSD on CLOB V2, fallback to Polygon RPC pUSD -> USDC.e)."""
        if self._rpc_balance_fetcher is not None:
            try:
                return await self._rpc_balance_fetcher(self.credentials.wallet_address)
            except Exception as exc:
                logger.warning("RPC balance fetcher error: %s", self._sanitize_error(exc))
                return None

        # Prefer authoritative Polymarket CLOB V2 collateral balance when in MICRO_LIVE with L2 creds
        if not self.is_dry_run and self.credentials.has_l2_credentials:
            try:
                status = await self.get_collateral_status(auto_refresh=True)
                if status is not None:
                    if exact and status.get("balance_usd_exact") is not None:
                        return float(status["balance_usd_exact"])
                    return float(status["balance_usd"])
            except Exception as exc:
                logger.debug("CLOB balance fetch failed, falling back to Polygon RPC: %s", self._sanitize_error(exc))

        # Read on-chain balance from trading funder (Deposit Wallet) when configured, else EOA
        addr = (self.credentials.funder_address or self.credentials.wallet_address).strip().lower()
        if not (addr.startswith("0x") and len(addr) == 42):
            return None

        call_data = "0x70a08231" + addr.removeprefix("0x").rjust(64, "0")
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": PUSD_CONTRACT, "data": call_data}, "latest"]},
            {"jsonrpc": "2.0", "id": 2, "method": "eth_call", "params": [{"to": USDC_E_CONTRACT, "data": call_data}, "latest"]},
        ]
        for rpc_url in POLYGON_RPC_URLS:
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.post(rpc_url, json=batch)
                    resp.raise_for_status()
                    rows = resp.json()
                    if not isinstance(rows, list):
                        continue
                    by_id = {int(r.get("id", -1)): str(r.get("result") or "") for r in rows if isinstance(r, dict)}
                    pusd_hex = by_id.get(1, "")
                    usdce_hex = by_id.get(2, "")
                    pusd_bal = round(int(pusd_hex[2:] or "0", 16) / 1e6, 2) if pusd_hex.startswith("0x") else 0.0
                    usdce_bal = round(int(usdce_hex[2:] or "0", 16) / 1e6, 2) if usdce_hex.startswith("0x") else 0.0
                    return pusd_bal if pusd_bal > 0.0 or not self.is_dry_run else usdce_bal
            except Exception:
                continue
        return None

    @classmethod
    def _get_clob_collateral_status_sync(
        cls,
        client: Any,
        signature_type: int = 0,
        auto_refresh: bool = True,
    ) -> dict[str, Any] | None:
        if not hasattr(client, "get_balance_allowance"):
            return None
        try:
            _, _, _, _, AssetType, BalanceAllowanceParams, _ = cls._import_clob_sdk()
            params = BalanceAllowanceParams(
                asset_type=AssetType.COLLATERAL,
                signature_type=int(signature_type),
            )
            res = client.get_balance_allowance(params)
            parsed = cls._parse_balance_allowance_response(res)
            if (
                auto_refresh
                and hasattr(client, "update_balance_allowance")
                and parsed is not None
                and (parsed["balance_usd"] <= 0.0 or parsed["nonzero_allowances"] == 0)
            ):
                try:
                    client.update_balance_allowance(params)
                    res2 = client.get_balance_allowance(params)
                    parsed2 = cls._parse_balance_allowance_response(res2)
                    if parsed2 is not None:
                        return parsed2
                except Exception:
                    pass
            return parsed
        except ImportError:
            res = client.get_balance_allowance()
            return cls._parse_balance_allowance_response(res)

    @classmethod
    def _get_clob_balance_sync(cls, client: Any, signature_type: int = 0) -> float | None:
        parsed = cls._get_clob_collateral_status_sync(client, signature_type=signature_type, auto_refresh=False)
        return float(parsed["balance_usd"]) if parsed is not None else None

    async def get_open_orders(self, token_id: str | None = None) -> list[dict[str, Any]]:
        """List open CLOB orders (always empty list in LIVE_DRY_RUN)."""
        if self.is_dry_run:
            return []
        try:
            client = self._get_or_init_clob_client(require_l2=True)
            orders = await asyncio.to_thread(self._get_open_orders_sync, client, token_id)
            return orders if isinstance(orders, list) else []
        except Exception as exc:
            logger.warning("get_open_orders failed: %s", self._sanitize_error(exc))
            return []

    @classmethod
    def _get_open_orders_sync(cls, client: Any, token_id: str | None) -> list[dict[str, Any]]:
        fn = getattr(client, "get_open_orders", None) or getattr(client, "get_orders", None)
        if fn is None:
            return []
        if token_id:
            try:
                *_, OpenOrderParams = cls._import_clob_sdk()
                res = fn(OpenOrderParams(asset_id=token_id))
            except ImportError:
                res = fn({"asset_id": token_id})
        else:
            res = fn()
        return list(res) if isinstance(res, list) else []

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancel a hanging LIVE/DELAYED CLOB order via CLOB V2 (no-op in DRY_RUN)."""
        oid = str(order_id or "").strip()
        if not oid:
            return {"ok": False, "order_id": "", "error": "empty_order_id"}
        if self.is_dry_run or oid.startswith("dry_"):
            return {"ok": True, "order_id": oid, "dry_run": True}
        try:
            client = self._get_or_init_clob_client(require_l2=True)
            raw = await asyncio.to_thread(self._cancel_order_sync, client, oid)
            return {"ok": True, "order_id": oid, "raw": raw}
        except Exception as exc:
            err = self._sanitize_error(exc)
            logger.warning("cancel_order(%s) failed: %s", oid[:18], err)
            return {"ok": False, "order_id": oid, "error": err}

    @classmethod
    def _cancel_order_sync(cls, client: Any, order_id: str) -> Any:
        # Prefer py-clob-client-v2 `cancel_order(OrderPayload(orderID=...))`
        cancel_order_fn = getattr(client, "cancel_order", None)
        if callable(cancel_order_fn):
            try:
                from py_clob_client_v2.clob_types import OrderPayload  # type: ignore[import-not-found]

                return cancel_order_fn(OrderPayload(orderID=order_id))
            except ImportError:
                return cancel_order_fn(order_id)
            except TypeError:
                return cancel_order_fn(order_id)
        cancel_fn = getattr(client, "cancel", None)
        if callable(cancel_fn):
            return cancel_fn(order_id)
        cancel_many = getattr(client, "cancel_orders", None)
        if callable(cancel_many):
            return cancel_many([order_id])
        raise RuntimeError("clob_client_has_no_cancel_method")

    async def reconcile_fill(self, order_id: str) -> FillReconciliation:
        """Reconcile actual fill status/price/shares/fee for a submitted order_id."""
        oid = str(order_id or "").strip()
        if not oid:
            return FillReconciliation(ok=False, order_id="", status="INVALID", error="empty_order_id")
        if self.is_dry_run or oid.startswith("dry_"):
            return FillReconciliation(
                ok=True,
                order_id=oid,
                status="DRY_RUN_VALIDATED",
            )
        try:
            client = self._get_or_init_clob_client(require_l2=True)
            raw = await asyncio.to_thread(client.get_order, oid)
            if not isinstance(raw, dict):
                return FillReconciliation(ok=False, order_id=oid, status="UNKNOWN", error="non_dict_response")
            status = str(raw.get("status") or "UNKNOWN").upper()
            size_matched = float(raw.get("size_matched") or raw.get("filled_size") or 0.0)
            orig_size = float(raw.get("original_size") or raw.get("size") or size_matched)
            avg_price = float(raw.get("associate_trades_avg_price") or raw.get("price") or 0.0)
            remaining = max(0.0, orig_size - size_matched)
            fee_usd = _extract_clob_fee_usd(raw)
            return FillReconciliation(
                ok=True,
                order_id=oid,
                status=status,
                filled_shares=round(size_matched, 4),
                avg_fill_price=round(avg_price, 6),
                filled_usd=round(size_matched * avg_price, 4),
                remaining_shares=round(remaining, 4),
                raw=raw,
                fee_usd=fee_usd,
            )
        except Exception as exc:
            err = self._sanitize_error(exc)
            return FillReconciliation(ok=False, order_id=oid, status="ERROR", error=err)
