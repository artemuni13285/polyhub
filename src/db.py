from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from src.config import WalletConfig
from src.entry_guards import normalize_event_slug


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class BotState:
    bot_id: str
    initial_balance_usd: float
    cash_usd: float
    peak_equity_usd: float
    daily_start_equity_usd: float
    is_active: bool
    pause_reason: str | None
    updated_at: str
    daily_reset_date: str | None = None
    last_pause_reason: str | None = None


@dataclass(slots=True)
class TrackedWallet:
    address: str
    label: str
    is_active: bool
    last_processed_ts: int


@dataclass(slots=True)
class Position:
    id: int
    bot_id: str
    condition_id: str
    market_question: str
    token_id: str
    outcome: str
    shares: float
    avg_entry_price: float
    cost_usd: float
    source_wallet: str
    status: str
    opened_at: str
    closed_at: str | None
    buy_count: int = 1
    event_slug: str = ""
    neg_risk_market_id: str = ""
    entry_fee_usd: float = 0.0


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bots_state (
    bot_id TEXT PRIMARY KEY,
    initial_balance_usd REAL NOT NULL DEFAULT 2000.0,
    cash_usd REAL NOT NULL,
    peak_equity_usd REAL NOT NULL,
    daily_start_equity_usd REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    pause_reason TEXT,
    updated_at TEXT NOT NULL,
    daily_reset_date TEXT,
    last_pause_reason TEXT
);

CREATE TABLE IF NOT EXISTS tracked_wallets (
    address TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    last_processed_ts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    market_question TEXT NOT NULL,
    token_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    shares REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    cost_usd REAL NOT NULL,
    source_wallet TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    buy_count INTEGER NOT NULL DEFAULT 1,
    event_slug TEXT NOT NULL DEFAULT '',
    neg_risk_market_id TEXT NOT NULL DEFAULT '',
    entry_fee_usd REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status
    ON positions (bot_id, status);

CREATE INDEX IF NOT EXISTS idx_positions_bot_condition_status
    ON positions (bot_id, condition_id, status);

CREATE INDEX IF NOT EXISTS idx_positions_lookup
    ON positions (bot_id, source_wallet, token_id, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    source_wallet TEXT,
    tx_hash TEXT UNIQUE,
    market_question TEXT,
    token_id TEXT,
    outcome TEXT,
    wallet_price REAL,
    sim_price REAL,
    slippage_pct REAL,
    size_usd REAL,
    shares REAL,
    fee_usd REAL,
    pnl_usd REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_log_bot_ts
    ON trades_log (bot_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_trades_log_bot_action
    ON trades_log (bot_id, action);

CREATE TABLE IF NOT EXISTS pending_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    source_wallet TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    market_question TEXT NOT NULL,
    side TEXT NOT NULL,
    requested_usd REAL NOT NULL,
    requested_shares REAL NOT NULL,
    limit_price REAL NOT NULL,
    order_type TEXT NOT NULL,
    order_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING_RECONCILE',
    filled_shares REAL NOT NULL DEFAULT 0.0,
    filled_usd REAL NOT NULL DEFAULT 0.0,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pending_orders_bot_status
    ON pending_orders (bot_id, status);

CREATE TABLE IF NOT EXISTS equity_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    ts_epoch REAL NOT NULL,
    equity_usd REAL NOT NULL,
    realized_equity_usd REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_equity_samples_bot_ts
    ON equity_samples (bot_id, ts_epoch);

CREATE TABLE IF NOT EXISTS whale_cooldowns (
    bot_id TEXT NOT NULL,
    source_wallet TEXT NOT NULL,
    paused_until_epoch REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    triggered_at TEXT NOT NULL,
    triggered_epoch REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (bot_id, source_wallet)
);
"""


class SimDatabase:
    """Async SQLite repository shared across multiple paper-trading bots via bot_id."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=10000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)
        # Forward-compatible migrations for existing SQLite databases
        cur = await self._conn.execute("PRAGMA table_info(bots_state);")
        cols = {row["name"] for row in await cur.fetchall()}
        if "daily_reset_date" not in cols:
            await self._conn.execute("ALTER TABLE bots_state ADD COLUMN daily_reset_date TEXT;")
        if "last_pause_reason" not in cols:
            await self._conn.execute("ALTER TABLE bots_state ADD COLUMN last_pause_reason TEXT;")
            await self._conn.execute(
                """
                UPDATE bots_state
                   SET last_pause_reason = pause_reason
                 WHERE is_active = 0 AND pause_reason IS NOT NULL
                """
            )
        else:
            await self._conn.execute(
                """
                UPDATE bots_state
                   SET last_pause_reason = pause_reason
                 WHERE is_active = 0
                   AND pause_reason IS NOT NULL
                   AND COALESCE(last_pause_reason, '') = ''
                """
            )

        pcur = await self._conn.execute("PRAGMA table_info(positions);")
        pcols = {row["name"] for row in await pcur.fetchall()}
        if "buy_count" not in pcols:
            await self._conn.execute("ALTER TABLE positions ADD COLUMN buy_count INTEGER NOT NULL DEFAULT 1;")
            # Backfill accurate buy_count for existing OPEN positions from trades_log
            await self._conn.execute(
                """
                UPDATE positions
                   SET buy_count = MAX(
                       1,
                       COALESCE(
                           (SELECT COUNT(*) FROM trades_log t
                             WHERE t.bot_id = positions.bot_id
                               AND t.action = 'BUY'
                               AND LOWER(t.source_wallet) = LOWER(positions.source_wallet)
                               AND t.token_id = positions.token_id
                               AND t.timestamp >= positions.opened_at),
                           1
                       )
                   )
                 WHERE status = 'OPEN'
                """
            )
        if "execution_status" not in pcols:
            await self._conn.execute(
                "ALTER TABLE positions ADD COLUMN execution_status TEXT NOT NULL DEFAULT 'paper';"
            )
        if "event_slug" not in pcols:
            await self._conn.execute(
                "ALTER TABLE positions ADD COLUMN event_slug TEXT NOT NULL DEFAULT '';"
            )
        if "neg_risk_market_id" not in pcols:
            await self._conn.execute(
                "ALTER TABLE positions ADD COLUMN neg_risk_market_id TEXT NOT NULL DEFAULT '';"
            )
        if "entry_fee_usd" not in pcols:
            await self._conn.execute(
                "ALTER TABLE positions ADD COLUMN entry_fee_usd REAL NOT NULL DEFAULT 0.0;"
            )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_positions_bot_event_status ON positions (bot_id, event_slug, status);"
        )
        tcur = await self._conn.execute("PRAGMA table_info(trades_log);")
        tcols = {row["name"] for row in await tcur.fetchall()}
        if "execution_status" not in tcols:
            await self._conn.execute(
                "ALTER TABLE trades_log ADD COLUMN execution_status TEXT NOT NULL DEFAULT 'paper';"
            )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    # ------------------------------------------------------------------
    # bots_state
    # ------------------------------------------------------------------
    async def ensure_bot_state(
        self,
        bot_id: str,
        initial_balance_usd: float,
        today_local_date: str,
    ) -> BotState:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO bots_state (
                bot_id, initial_balance_usd, cash_usd,
                peak_equity_usd, daily_start_equity_usd,
                is_active, pause_reason, updated_at, daily_reset_date
            ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?)
            """,
            (
                bot_id,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                now,
                today_local_date,
            ),
        )
        await self.conn.commit()
        state = await self.get_bot_state(bot_id)
        assert state is not None
        return state

    async def get_bot_state(self, bot_id: str) -> BotState | None:
        cur = await self.conn.execute(
            "SELECT * FROM bots_state WHERE bot_id = ?",
            (bot_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        keys = row.keys() if hasattr(row, "keys") else ()
        return BotState(
            bot_id=row["bot_id"],
            initial_balance_usd=float(row["initial_balance_usd"]),
            cash_usd=float(row["cash_usd"]),
            peak_equity_usd=float(row["peak_equity_usd"]),
            daily_start_equity_usd=float(row["daily_start_equity_usd"]),
            is_active=bool(row["is_active"]),
            pause_reason=row["pause_reason"],
            updated_at=row["updated_at"],
            daily_reset_date=row["daily_reset_date"],
            last_pause_reason=row["last_pause_reason"] if "last_pause_reason" in keys else None,
        )

    async def update_equity_watermarks(
        self,
        bot_id: str,
        peak_equity_usd: float,
        daily_start_equity_usd: float,
        daily_reset_date: str,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE bots_state
               SET peak_equity_usd = ?,
                   daily_start_equity_usd = ?,
                   daily_reset_date = ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (peak_equity_usd, daily_start_equity_usd, daily_reset_date, utc_now_iso(), bot_id),
        )
        await self.conn.commit()

    async def set_bot_active(
        self,
        bot_id: str,
        is_active: bool,
        pause_reason: str | None = None,
        *,
        clear_last_pause_reason: bool = False,
    ) -> None:
        now = utc_now_iso()
        if not is_active:
            await self.conn.execute(
                """
                UPDATE bots_state
                   SET is_active = 0,
                       pause_reason = ?,
                       last_pause_reason = ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (pause_reason, pause_reason, now, bot_id),
            )
        elif clear_last_pause_reason:
            await self.conn.execute(
                """
                UPDATE bots_state
                   SET is_active = 1,
                       pause_reason = ?,
                       last_pause_reason = NULL,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (pause_reason, now, bot_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE bots_state
                   SET is_active = 1,
                       pause_reason = ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (pause_reason, now, bot_id),
            )
        await self.conn.commit()

    async def clear_last_pause_reason(self, bot_id: str) -> None:
        await self.conn.execute(
            """
            UPDATE bots_state
               SET last_pause_reason = NULL,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (utc_now_iso(), bot_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Rolling 24h equity samples (for 17:00 UTC rollover-proof daily kill-switch)
    # ------------------------------------------------------------------
    async def record_equity_sample(
        self,
        bot_id: str,
        equity_usd: float,
        realized_equity_usd: float | None = None,
        *,
        now_epoch: float | None = None,
        retention_hours: float = 48.0,
    ) -> None:
        ts = float(time.time() if now_epoch is None else now_epoch)
        real_eq = float(equity_usd if realized_equity_usd is None else realized_equity_usd)
        cutoff = ts - max(24.0, float(retention_hours)) * 3600.0
        await self.conn.execute(
            """
            INSERT INTO equity_samples (bot_id, ts_epoch, equity_usd, realized_equity_usd)
            VALUES (?, ?, ?, ?)
            """,
            (bot_id, ts, float(equity_usd), real_eq),
        )
        await self.conn.execute(
            "DELETE FROM equity_samples WHERE bot_id = ? AND ts_epoch < ?",
            (bot_id, cutoff),
        )
        await self.conn.commit()

    async def get_rolling_24h_peak_equity(
        self,
        bot_id: str,
        *,
        window_hours: float = 24.0,
        now_epoch: float | None = None,
    ) -> float | None:
        ts = float(time.time() if now_epoch is None else now_epoch)
        cutoff = ts - max(0.01, float(window_hours)) * 3600.0
        cur = await self.conn.execute(
            """
            SELECT MAX(realized_equity_usd) AS peak_realized
              FROM equity_samples
             WHERE bot_id = ? AND ts_epoch >= ?
            """,
            (bot_id, cutoff),
        )
        row = await cur.fetchone()
        if row is None or row["peak_realized"] is None:
            return None
        return float(row["peak_realized"])

    async def reset_rolling_24h_peak_equity(
        self,
        bot_id: str,
        equity_usd: float,
        *,
        now_epoch: float | None = None,
    ) -> None:
        ts = float(time.time() if now_epoch is None else now_epoch)
        eq = float(equity_usd)
        await self.conn.execute(
            "DELETE FROM equity_samples WHERE bot_id = ?",
            (bot_id,),
        )
        await self.conn.execute(
            """
            INSERT INTO equity_samples (bot_id, ts_epoch, equity_usd, realized_equity_usd)
            VALUES (?, ?, ?, ?)
            """,
            (bot_id, ts, eq, eq),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Per-whale daily stop cooldowns & rolling 24h whale stats
    # ------------------------------------------------------------------
    async def get_whale_cooldown_record(
        self,
        bot_id: str,
        source_wallet: str,
    ) -> dict[str, Any] | None:
        wallet_norm = (source_wallet or "").strip().lower()
        cur = await self.conn.execute(
            """
            SELECT bot_id, source_wallet, paused_until_epoch, reason, triggered_at, triggered_epoch
              FROM whale_cooldowns
             WHERE bot_id = ? AND LOWER(source_wallet) = ?
             LIMIT 1
            """,
            (bot_id, wallet_norm),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return {
            "bot_id": str(row["bot_id"]),
            "source_wallet": str(row["source_wallet"]),
            "paused_until_epoch": float(row["paused_until_epoch"]),
            "reason": str(row["reason"] or ""),
            "triggered_at": str(row["triggered_at"] or ""),
            "triggered_epoch": float(row["triggered_epoch"] or 0.0),
        }

    async def get_whale_cooldown(
        self,
        bot_id: str,
        source_wallet: str,
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        rec = await self.get_whale_cooldown_record(bot_id, source_wallet)
        if rec is None:
            return None
        now_ts = float(time.time() if now_epoch is None else now_epoch)
        if rec["paused_until_epoch"] > now_ts:
            rec["remaining_hours"] = round((rec["paused_until_epoch"] - now_ts) / 3600.0, 2)
            return rec
        return None

    async def activate_whale_cooldown(
        self,
        bot_id: str,
        source_wallet: str,
        cooldown_hours: float,
        reason: str,
        *,
        now_epoch: float | None = None,
    ) -> tuple[bool, float]:
        """Persist per-whale cooldown. Returns `(newly_activated, paused_until_epoch)`."""
        wallet_norm = (source_wallet or "").strip().lower()
        now_ts = float(time.time() if now_epoch is None else now_epoch)
        existing = await self.get_whale_cooldown(bot_id, wallet_norm, now_epoch=now_ts)
        if existing is not None:
            return False, float(existing["paused_until_epoch"])
        until_ts = now_ts + max(0.0, float(cooldown_hours)) * 3600.0
        triggered_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        await self.conn.execute(
            """
            INSERT INTO whale_cooldowns (
                bot_id, source_wallet, paused_until_epoch, reason, triggered_at, triggered_epoch
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(bot_id, source_wallet) DO UPDATE SET
                paused_until_epoch = excluded.paused_until_epoch,
                reason = excluded.reason,
                triggered_at = excluded.triggered_at,
                triggered_epoch = excluded.triggered_epoch
            """,
            (bot_id, wallet_norm, until_ts, reason, triggered_iso, now_ts),
        )
        await self.conn.commit()
        return True, until_ts

    async def clear_whale_cooldown(self, bot_id: str, source_wallet: str) -> None:
        wallet_norm = (source_wallet or "").strip().lower()
        await self.conn.execute(
            "DELETE FROM whale_cooldowns WHERE bot_id = ? AND LOWER(source_wallet) = ?",
            (bot_id, wallet_norm),
        )
        await self.conn.commit()

    async def get_whale_rolling_24h_stats(
        self,
        bot_id: str,
        source_wallet: str,
        *,
        window_hours: float = 24.0,
        since_epoch_floor: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute rolling 24h realized PnL and consecutive closed LOSS streak for a single whale."""
        wallet_norm = (source_wallet or "").strip().lower()
        ref = now_utc or datetime.now(timezone.utc)
        cutoff_dt = ref - timedelta(hours=max(0.01, float(window_hours)))
        if since_epoch_floor is not None and since_epoch_floor > 0.0:
            floor_dt = datetime.fromtimestamp(float(since_epoch_floor), tz=timezone.utc)
            if floor_dt > cutoff_dt:
                cutoff_dt = floor_dt

        cur = await self.conn.execute(
            """
            SELECT timestamp, pnl_usd
              FROM trades_log
             WHERE bot_id = ?
               AND LOWER(source_wallet) = ?
               AND action IN ('SELL', 'RESOLVE')
             ORDER BY timestamp DESC, id DESC
             LIMIT 200
            """,
            (bot_id, wallet_norm),
        )
        rows = await cur.fetchall()
        realized_pnl = 0.0
        consecutive_losses = 0
        streak_open = True
        closed_count = 0
        for r in rows:
            ts_raw = str(r["timestamp"] or "").strip()
            if not ts_raw:
                continue
            try:
                dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if dt < cutoff_dt:
                continue
            pnl = float(r["pnl_usd"] or 0.0)
            realized_pnl += pnl
            closed_count += 1
            if streak_open:
                if pnl < -1e-9:
                    consecutive_losses += 1
                else:
                    streak_open = False

        return {
            "realized_pnl_24h_usd": round(realized_pnl, 6),
            "consecutive_losses_24h": consecutive_losses,
            "closed_count_24h": closed_count,
        }

    async def sync_clean_initial_balance(
        self,
        bot_id: str,
        balance_usd: float,
        today_local_date: str,
    ) -> bool:
        """Sync initial_balance/cash/watermarks to live USDC.e balance ONLY when DB has 0 positions and 0 trades."""
        bal = round(float(balance_usd), 2)
        if bal <= 0.0:
            return False
        p_cur = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM positions WHERE bot_id = ?",
            (bot_id,),
        )
        t_cur = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM trades_log WHERE bot_id = ? AND action IN ('BUY', 'SELL', 'RESOLVE')",
            (bot_id,),
        )
        p_cnt = int((await p_cur.fetchone())["cnt"] or 0)
        t_cnt = int((await t_cur.fetchone())["cnt"] or 0)
        if p_cnt > 0 or t_cnt > 0:
            return False
        await self.conn.execute(
            """
            UPDATE bots_state
               SET initial_balance_usd = ?,
                   cash_usd = ?,
                   peak_equity_usd = ?,
                   daily_start_equity_usd = ?,
                   daily_reset_date = ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (bal, bal, bal, bal, today_local_date, utc_now_iso(), bot_id),
        )
        await self.conn.commit()
        return True

    # ------------------------------------------------------------------
    # tracked_wallets
    # ------------------------------------------------------------------
    async def upsert_wallet(
        self,
        address: str,
        label: str,
        is_active: bool,
        now_ts: int,
    ) -> None:
        addr = address.strip().lower()
        await self.conn.execute(
            """
            INSERT INTO tracked_wallets (address, label, is_active, last_processed_ts)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(address) DO UPDATE SET
                label = excluded.label,
                is_active = excluded.is_active
            """,
            (addr, label, 1 if is_active else 0, now_ts),
        )
        await self.conn.commit()

    async def sync_tracked_wallets(
        self,
        wallets: list[WalletConfig],
        now_ts: int,
        max_catchup_sec: int = 120,
    ) -> list[TrackedWallet]:
        """Sync wallets from config into SQLite and initialize stale/zero timestamps.

        Guarantees that on first startup (or after extended downtime) historical trades
        are NOT copied retroactively.
        """
        configured_addrs: list[str] = []
        for w in wallets:
            addr = w.address.strip().lower()
            configured_addrs.append(addr)
            await self.conn.execute(
                """
                INSERT INTO tracked_wallets (address, label, is_active, last_processed_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(address) DO UPDATE SET
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE tracked_wallets.label END,
                    is_active = excluded.is_active
                """,
                (addr, w.label, 1 if w.is_active else 0, now_ts),
            )

        # Deactivate wallets removed from config, and prune removed wallets that have zero history
        if configured_addrs:
            placeholders = ",".join("?" for _ in configured_addrs)
            await self.conn.execute(
                f"UPDATE tracked_wallets SET is_active = 0 WHERE LOWER(address) NOT IN ({placeholders})",
                configured_addrs,
            )
            await self.conn.execute(
                f"""
                DELETE FROM tracked_wallets
                 WHERE LOWER(address) NOT IN ({placeholders})
                   AND NOT EXISTS (
                       SELECT 1 FROM positions p WHERE LOWER(p.source_wallet) = LOWER(tracked_wallets.address)
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM trades_log t WHERE LOWER(t.source_wallet) = LOWER(tracked_wallets.address)
                   )
                """,
                configured_addrs,
            )

        # Initialize any wallet with last_processed_ts == 0 or too old (> max_catchup_sec)
        cutoff = now_ts - max_catchup_sec
        await self.conn.execute(
            """
            UPDATE tracked_wallets
               SET last_processed_ts = ?
             WHERE last_processed_ts <= 0 OR last_processed_ts < ?
            """,
            (now_ts, cutoff),
        )
        await self.conn.commit()
        return await self.get_active_wallets()

    async def sync_wallet_active_flags(
        self,
        wallets: list[WalletConfig],
        now_ts: int,
    ) -> list[TrackedWallet]:
        """Hot-sync tracked_wallets is_active/label from config.json without losing open positions.

        When a previously paused wallet becomes active again, advance its last_processed_ts
        to now_ts so historical trades during its pause are never copied retroactively.
        """
        cur = await self.conn.execute("SELECT LOWER(address) AS addr, is_active FROM tracked_wallets")
        prev_active = {str(r["addr"]): bool(r["is_active"]) for r in await cur.fetchall()}

        for w in wallets:
            addr = w.address.strip().lower()
            was_active = prev_active.get(addr)
            if was_active is None:
                await self.conn.execute(
                    """
                    INSERT INTO tracked_wallets (address, label, is_active, last_processed_ts)
                    VALUES (?, ?, ?, ?)
                    """,
                    (addr, w.label, 1 if w.is_active else 0, now_ts),
                )
            elif w.is_active and not was_active:
                await self.conn.execute(
                    """
                    UPDATE tracked_wallets
                       SET is_active = 1,
                           label = CASE WHEN ? != '' THEN ? ELSE label END,
                           last_processed_ts = MAX(last_processed_ts, ?)
                     WHERE LOWER(address) = ?
                    """,
                    (w.label, w.label, now_ts, addr),
                )
            else:
                await self.conn.execute(
                    """
                    UPDATE tracked_wallets
                       SET is_active = ?,
                           label = CASE WHEN ? != '' THEN ? ELSE label END
                     WHERE LOWER(address) = ?
                    """,
                    (1 if w.is_active else 0, w.label, w.label, addr),
                )
        await self.conn.commit()
        return await self.get_active_wallets()

    async def get_active_wallets(self) -> list[TrackedWallet]:
        cur = await self.conn.execute(
            "SELECT address, label, is_active, last_processed_ts FROM tracked_wallets WHERE is_active = 1 ORDER BY address"
        )
        rows = await cur.fetchall()
        return [
            TrackedWallet(
                address=row["address"],
                label=row["label"],
                is_active=bool(row["is_active"]),
                last_processed_ts=int(row["last_processed_ts"]),
            )
            for row in rows
        ]

    async def update_wallet_ts(self, address: str, last_processed_ts: int) -> None:
        await self.conn.execute(
            """
            UPDATE tracked_wallets
               SET last_processed_ts = MAX(last_processed_ts, ?)
             WHERE address = ?
            """,
            (int(last_processed_ts), address.strip().lower()),
        )
        await self.conn.commit()

    async def advance_all_wallets_ts(self, now_ts: int) -> None:
        await self.conn.execute(
            "UPDATE tracked_wallets SET last_processed_ts = MAX(last_processed_ts, ?)",
            (int(now_ts),),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # positions
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_position(row: aiosqlite.Row) -> Position:
        keys = row.keys() if hasattr(row, "keys") else ()
        buy_cnt = int(row["buy_count"]) if "buy_count" in keys and row["buy_count"] is not None else 1
        ev_slug = str(row["event_slug"] or "") if "event_slug" in keys else ""
        nrm_id = str(row["neg_risk_market_id"] or "") if "neg_risk_market_id" in keys else ""
        entry_fee = float(row["entry_fee_usd"] or 0.0) if "entry_fee_usd" in keys else 0.0
        return Position(
            id=int(row["id"]),
            bot_id=row["bot_id"],
            condition_id=row["condition_id"],
            market_question=row["market_question"],
            token_id=row["token_id"],
            outcome=row["outcome"],
            shares=float(row["shares"]),
            avg_entry_price=float(row["avg_entry_price"]),
            cost_usd=float(row["cost_usd"]),
            source_wallet=row["source_wallet"],
            status=row["status"],
            opened_at=row["opened_at"],
            closed_at=row["closed_at"],
            buy_count=buy_cnt,
            event_slug=ev_slug,
            neg_risk_market_id=nrm_id,
            entry_fee_usd=entry_fee,
        )

    async def get_open_positions(self, bot_id: str) -> list[Position]:
        cur = await self.conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? AND status = 'OPEN' ORDER BY opened_at ASC",
            (bot_id,),
        )
        return [self._row_to_position(r) for r in await cur.fetchall()]

    async def get_open_position_for_wallet_token(
        self,
        bot_id: str,
        source_wallet: str,
        token_id: str,
    ) -> Position | None:
        cur = await self.conn.execute(
            """
            SELECT * FROM positions
             WHERE bot_id = ?
               AND LOWER(source_wallet) = LOWER(?)
               AND token_id = ?
               AND status = 'OPEN'
             ORDER BY id ASC
             LIMIT 1
            """,
            (bot_id, source_wallet, token_id),
        )
        row = await cur.fetchone()
        return self._row_to_position(row) if row is not None else None

    async def get_opposite_open_position(
        self,
        bot_id: str,
        condition_id: str,
        token_id: str,
    ) -> Position | None:
        """Return any OPEN position for the same condition_id on a different token_id (opposite outcome)."""
        cur = await self.conn.execute(
            """
            SELECT * FROM positions
             WHERE bot_id = ?
               AND condition_id = ?
               AND status = 'OPEN'
               AND token_id != ?
             ORDER BY id ASC
             LIMIT 1
            """,
            (bot_id, condition_id, str(token_id)),
        )
        row = await cur.fetchone()
        return self._row_to_position(row) if row is not None else None

    async def get_whale_open_positions_count(self, bot_id: str, source_wallet: str) -> int:
        """Count currently OPEN positions attributed to a specific whale wallet."""
        cur = await self.conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM positions
             WHERE bot_id = ?
               AND LOWER(source_wallet) = LOWER(?)
               AND status = 'OPEN'
            """,
            (bot_id, source_wallet.strip().lower()),
        )
        row = await cur.fetchone()
        return int(row["cnt"] or 0) if row is not None else 0

    async def get_market_open_cost(self, bot_id: str, condition_id: str) -> float:
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(cost_usd), 0.0) AS total
              FROM positions
             WHERE bot_id = ? AND condition_id = ? AND status = 'OPEN'
            """,
            (bot_id, condition_id),
        )
        row = await cur.fetchone()
        return float(row["total"]) if row else 0.0

    async def _query_event_open_cost(
        self,
        bot_id: str,
        slug_norm: str,
        nrm_norm: str,
    ) -> float:
        """Sum OPEN cost_usd matching canonical event_slug (incl. legacy -more-markets rows) or negRiskMarketID."""
        if not slug_norm and not nrm_norm:
            return 0.0
        clauses: list[str] = []
        params: list[Any] = [bot_id]
        if slug_norm:
            clauses.append("(LOWER(event_slug) = ? OR LOWER(event_slug) LIKE ?)")
            params.append(slug_norm)
            params.append(f"{slug_norm}-%")
        if nrm_norm:
            clauses.append("LOWER(neg_risk_market_id) = ?")
            params.append(nrm_norm)
        where_expr = " OR ".join(clauses)
        cur = await self.conn.execute(
            f"""
            SELECT cost_usd, event_slug, neg_risk_market_id
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN' AND ({where_expr})
            """,
            tuple(params),
        )
        rows = await cur.fetchall()
        total = 0.0
        for r in rows:
            row_slug = normalize_event_slug(str(r["event_slug"] or ""))
            row_nrm = str(r["neg_risk_market_id"] or "").strip().lower()
            if (slug_norm and row_slug == slug_norm) or (nrm_norm and row_nrm == nrm_norm):
                total += float(r["cost_usd"] or 0.0)
        return total

    async def get_event_open_cost(
        self,
        bot_id: str,
        event_slug: str = "",
        neg_risk_market_id: str = "",
    ) -> float:
        """Sum OPEN position cost_usd across all correlated sub-markets sharing canonical event_slug or negRiskMarketID."""
        slug_norm = normalize_event_slug(event_slug)
        nrm_norm = (neg_risk_market_id or "").strip().lower()
        return await self._query_event_open_cost(bot_id, slug_norm, nrm_norm)

    async def _query_whale_event_open_count(
        self,
        bot_id: str,
        wallet_norm: str,
        slug_norm: str,
        nrm_norm: str,
        *,
        cooldown_hours: float = 0.0,
        now_utc: datetime | None = None,
    ) -> int:
        """Count positions of one specific whale sharing canonical event_slug or negRiskMarketID.

        Always counts currently `OPEN` positions; when `cooldown_hours > 0`, also counts any
        `CLOSED` position opened by this whale on the same event within the last `cooldown_hours`.
        """
        if not wallet_norm or (not slug_norm and not nrm_norm):
            return 0
        clauses: list[str] = []
        params: list[Any] = [bot_id, wallet_norm]
        if slug_norm:
            clauses.append("(LOWER(event_slug) = ? OR LOWER(event_slug) LIKE ?)")
            params.append(slug_norm)
            params.append(f"{slug_norm}-%")
        if nrm_norm:
            clauses.append("LOWER(neg_risk_market_id) = ?")
            params.append(nrm_norm)
        where_expr = " OR ".join(clauses)
        status_expr = "status = 'OPEN'" if cooldown_hours <= 0.0 else "status IN ('OPEN', 'CLOSED')"
        cur = await self.conn.execute(
            f"""
            SELECT status, opened_at, event_slug, neg_risk_market_id
              FROM positions
             WHERE bot_id = ?
               AND LOWER(source_wallet) = ?
               AND {status_expr}
               AND ({where_expr})
            """,
            tuple(params),
        )
        rows = await cur.fetchall()
        cutoff_dt: datetime | None = None
        if cooldown_hours > 0.0:
            ref = now_utc or datetime.now(timezone.utc)
            cutoff_dt = ref - timedelta(hours=float(cooldown_hours))
        cnt = 0
        for r in rows:
            row_slug = normalize_event_slug(str(r["event_slug"] or ""))
            row_nrm = str(r["neg_risk_market_id"] or "").strip().lower()
            if not ((slug_norm and row_slug == slug_norm) or (nrm_norm and row_nrm == nrm_norm)):
                continue
            if str(r["status"] or "").upper() == "OPEN":
                cnt += 1
                continue
            if cutoff_dt is not None:
                opened_raw = str(r["opened_at"] or "").strip()
                if opened_raw:
                    try:
                        odt = datetime.fromisoformat(opened_raw.replace("Z", "+00:00"))
                        if odt.tzinfo is None:
                            odt = odt.replace(tzinfo=timezone.utc)
                        if odt >= cutoff_dt:
                            cnt += 1
                    except ValueError:
                        pass
        return cnt

    async def get_whale_event_open_count(
        self,
        bot_id: str,
        source_wallet: str,
        event_slug: str = "",
        neg_risk_market_id: str = "",
        *,
        cooldown_hours: float = 0.0,
        now_utc: datetime | None = None,
    ) -> int:
        """Count OPEN (and optionally recent 24h CLOSED) positions of `source_wallet` on canonical event_slug."""
        wallet_norm = (source_wallet or "").strip().lower()
        slug_norm = normalize_event_slug(event_slug)
        nrm_norm = (neg_risk_market_id or "").strip().lower()
        return await self._query_whale_event_open_count(
            bot_id,
            wallet_norm,
            slug_norm,
            nrm_norm,
            cooldown_hours=cooldown_hours,
            now_utc=now_utc,
        )

    async def update_position_event_meta(
        self,
        position_id: int,
        event_slug: str = "",
        neg_risk_market_id: str = "",
    ) -> None:
        """Backfill event_slug / neg_risk_market_id on an existing position without altering shares or cost."""
        slug_norm = normalize_event_slug(event_slug)
        nrm_norm = (neg_risk_market_id or "").strip().lower()
        if not slug_norm and not nrm_norm:
            return
        await self.conn.execute(
            """
            UPDATE positions
               SET event_slug = CASE WHEN COALESCE(event_slug, '') = '' THEN ? ELSE event_slug END,
                   neg_risk_market_id = CASE WHEN COALESCE(neg_risk_market_id, '') = '' THEN ? ELSE neg_risk_market_id END
             WHERE id = ?
            """,
            (slug_norm, nrm_norm, int(position_id)),
        )
        await self.conn.commit()

    async def get_market_open_buy_count(self, bot_id: str, condition_id: str) -> int:
        """Return total executed BUY fills across all currently OPEN positions on this condition_id."""
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(buy_count, 1)), 0) AS cnt
              FROM positions
             WHERE bot_id = ? AND condition_id = ? AND status = 'OPEN'
            """,
            (bot_id, condition_id),
        )
        row = await cur.fetchone()
        return int(row["cnt"] or 0) if row else 0

    async def get_recent_wallet_token_buy_age_sec(
        self,
        bot_id: str,
        source_wallet: str,
        token_id: str,
        now_utc: datetime | None = None,
    ) -> float | None:
        """Return seconds elapsed since the latest executed BUY for (source_wallet, token_id), or None."""
        cur = await self.conn.execute(
            """
            SELECT timestamp FROM trades_log
             WHERE bot_id = ?
               AND action = 'BUY'
               AND LOWER(source_wallet) = LOWER(?)
               AND token_id = ?
             ORDER BY id DESC
             LIMIT 1
            """,
            (bot_id, source_wallet.strip().lower(), str(token_id)),
        )
        row = await cur.fetchone()
        if row is None or not row["timestamp"]:
            return None
        ts_str = str(row["timestamp"]).strip()
        try:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        ref = now_utc or datetime.now(timezone.utc)
        return max(0.0, (ref - dt).total_seconds())

    async def get_total_open_cost(self, bot_id: str) -> float:
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(cost_usd), 0.0) AS total
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
            """,
            (bot_id,),
        )
        row = await cur.fetchone()
        return float(row["total"]) if row else 0.0

    async def get_total_open_entry_fees(self, bot_id: str) -> float:
        """Sum upfront CLOB entry fees paid on top of cost_usd for currently OPEN positions."""
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(entry_fee_usd, 0.0)), 0.0) AS total
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
            """,
            (bot_id,),
        )
        row = await cur.fetchone()
        return float(row["total"]) if row else 0.0

    async def check_accounting_invariant(
        self,
        bot_id: str,
        *,
        tolerance: float = 0.02,
    ) -> dict[str, Any]:
        """Verify exact accounting invariant:
        ``initial_balance_usd + realized_net_usd == cash_usd + open_cost_usd + open_entry_fees_usd``.
        """
        state = await self.get_bot_state(bot_id)
        if state is None:
            return {
                "accounting_ok": False,
                "reason": "missing_bot_state",
                "diff_usd": 0.0,
            }
        open_cost = await self.get_total_open_cost(bot_id)
        open_entry_fees = await self.get_total_open_entry_fees(bot_id)
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(pnl_usd), 0.0) AS realized_net
              FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE')
            """,
            (bot_id,),
        )
        row = await cur.fetchone()
        realized_net = float(row["realized_net"] or 0.0) if row else 0.0
        lhs = state.initial_balance_usd + realized_net
        rhs = state.cash_usd + open_cost + open_entry_fees
        diff = rhs - lhs
        return {
            "accounting_ok": abs(diff) <= float(tolerance),
            "initial_balance_usd": state.initial_balance_usd,
            "realized_net_usd": round(realized_net, 6),
            "cash_usd": round(state.cash_usd, 6),
            "open_cost_usd": round(open_cost, 6),
            "open_entry_fees_usd": round(open_entry_fees, 6),
            "lhs_usd": round(lhs, 6),
            "rhs_usd": round(rhs, 6),
            "diff_usd": round(diff, 6),
        }

    # ------------------------------------------------------------------
    # pending_orders (P0-2 intent journal written BEFORE POST /order)
    # ------------------------------------------------------------------
    async def create_pending_order(
        self,
        *,
        bot_id: str,
        tx_hash: str,
        source_wallet: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        market_question: str,
        side: str,
        requested_usd: float,
        requested_shares: float,
        limit_price: float,
        order_type: str,
        note: str = "",
    ) -> int:
        now = utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO pending_orders (
                bot_id, tx_hash, source_wallet, condition_id, token_id,
                outcome, market_question, side, requested_usd, requested_shares,
                limit_price, order_type, order_id, status,
                filled_shares, filled_usd, fee_usd, note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'PENDING_RECONCILE', 0.0, 0.0, 0.0, ?, ?, ?)
            """,
            (
                bot_id,
                tx_hash,
                source_wallet.strip().lower(),
                condition_id,
                str(token_id),
                outcome,
                market_question,
                side.upper(),
                float(requested_usd),
                float(requested_shares),
                float(limit_price),
                order_type.upper(),
                note,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def update_pending_order(
        self,
        pending_id: int,
        *,
        status: str,
        order_id: str = "",
        filled_shares: float = 0.0,
        filled_usd: float = 0.0,
        fee_usd: float = 0.0,
        note: str = "",
    ) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            UPDATE pending_orders
               SET status = ?,
                   order_id = CASE WHEN ? != '' THEN ? ELSE order_id END,
                   filled_shares = ?,
                   filled_usd = ?,
                   fee_usd = ?,
                   note = CASE WHEN ? != '' THEN ? ELSE note END,
                   updated_at = ?
             WHERE id = ?
            """,
            (
                status,
                order_id,
                order_id,
                float(filled_shares),
                float(filled_usd),
                float(fee_usd),
                note,
                note,
                now,
                int(pending_id),
            ),
        )
        await self.conn.commit()

    async def get_pending_orders(
        self,
        bot_id: str,
        statuses: tuple[str, ...] = ("PENDING_RECONCILE", "COMMIT_FAILED"),
    ) -> list[dict[str, Any]]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        cur = await self.conn.execute(
            f"""
            SELECT * FROM pending_orders
             WHERE bot_id = ? AND status IN ({placeholders})
             ORDER BY id ASC
            """,
            (bot_id, *statuses),
        )
        return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------------
    # trades_log & atomic commits
    # ------------------------------------------------------------------
    async def tx_exists(self, tx_hash: str) -> bool:
        if not tx_hash:
            return False
        cur = await self.conn.execute(
            "SELECT 1 FROM trades_log WHERE tx_hash = ? LIMIT 1",
            (tx_hash,),
        )
        return (await cur.fetchone()) is not None

    async def record_skip(
        self,
        bot_id: str,
        action: str,
        source_wallet: str,
        tx_hash: str,
        market_question: str,
        token_id: str,
        outcome: str,
        wallet_price: float | None,
        sim_price: float | None,
        slippage_pct: float | None,
        size_usd: float | None,
        note: str,
    ) -> bool:
        """Record SKIP_FILTER or SKIP_SLIPPAGE. Returns False if tx_hash already logged."""
        try:
            cur = await self.conn.execute(
                """
                INSERT OR IGNORE INTO trades_log (
                    bot_id, timestamp, action, source_wallet, tx_hash,
                    market_question, token_id, outcome,
                    wallet_price, sim_price, slippage_pct,
                    size_usd, shares, fee_usd, pnl_usd, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 0.0, ?)
                """,
                (
                    bot_id,
                    utc_now_iso(),
                    action,
                    source_wallet.lower(),
                    tx_hash or None,
                    market_question,
                    token_id,
                    outcome,
                    wallet_price,
                    sim_price,
                    slippage_pct,
                    size_usd,
                    note,
                ),
            )
            await self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.IntegrityError:
            return False

    async def commit_buy(
        self,
        bot_id: str,
        source_wallet: str,
        tx_hash: str,
        condition_id: str,
        market_question: str,
        token_id: str,
        outcome: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        gross_usd: float,
        shares: float,
        fee_usd: float,
        note: str = "",
        execution_status: str = "paper",
        event_slug: str = "",
        neg_risk_market_id: str = "",
        deduct_fee_from_cash: bool = False,
    ) -> tuple[bool, float]:
        """Atomically record BUY trade, deduct cash, and create/add to OPEN position.

        In live mode (`deduct_fee_from_cash=True`), Polymarket charges taker fee on top of
        filled notional (`gross_usd + fee_usd` debited from pUSD), so `cash_usd` decreases by
        `gross_usd + fee_usd` and `positions.entry_fee_usd` tracks the upfront entry fee.
        Returns (committed, new_cash_usd).
        """
        now = utc_now_iso()
        wallet_norm = source_wallet.lower()
        slug_norm = normalize_event_slug(event_slug)
        nrm_norm = (neg_risk_market_id or "").strip().lower()
        extra_entry_fee = max(0.0, float(fee_usd)) if deduct_fee_from_cash else 0.0
        cash_debit = float(gross_usd) + extra_entry_fee
        try:
            await self.conn.execute("BEGIN IMMEDIATE;")
            cur = await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, source_wallet, tx_hash,
                    market_question, token_id, outcome,
                    wallet_price, sim_price, slippage_pct,
                    size_usd, shares, fee_usd, pnl_usd, note, execution_status
                ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    bot_id,
                    now,
                    wallet_norm,
                    tx_hash or None,
                    market_question,
                    token_id,
                    outcome,
                    wallet_price,
                    sim_price,
                    slippage_pct,
                    gross_usd,
                    shares,
                    fee_usd,
                    note,
                    execution_status,
                ),
            )
            if cur.rowcount == 0:
                await self.conn.execute("ROLLBACK;")
                state = await self.get_bot_state(bot_id)
                return False, state.cash_usd if state else 0.0

            await self.conn.execute(
                """
                UPDATE bots_state
                   SET cash_usd = cash_usd - ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (cash_debit, now, bot_id),
            )

            pos_cur = await self.conn.execute(
                """
                SELECT id, shares, avg_entry_price, cost_usd, COALESCE(entry_fee_usd, 0.0) AS entry_fee_usd
                  FROM positions
                 WHERE bot_id = ?
                   AND LOWER(source_wallet) = ?
                   AND token_id = ?
                   AND status = 'OPEN'
                 ORDER BY id ASC
                 LIMIT 1
                """,
                (bot_id, wallet_norm, token_id),
            )
            existing = await pos_cur.fetchone()
            if existing is not None:
                old_shares = float(existing["shares"])
                old_avg = float(existing["avg_entry_price"])
                old_cost = float(existing["cost_usd"])
                old_fee = float(existing["entry_fee_usd"] or 0.0)
                new_shares = old_shares + shares
                new_cost = old_cost + gross_usd
                new_fee = old_fee + extra_entry_fee
                new_avg = ((old_shares * old_avg) + (shares * sim_price)) / new_shares
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET shares = ?,
                           avg_entry_price = ?,
                           cost_usd = ?,
                           entry_fee_usd = ?,
                           buy_count = COALESCE(buy_count, 1) + 1,
                           event_slug = CASE WHEN COALESCE(event_slug, '') = '' THEN ? ELSE event_slug END,
                           neg_risk_market_id = CASE WHEN COALESCE(neg_risk_market_id, '') = '' THEN ? ELSE neg_risk_market_id END
                     WHERE id = ?
                    """,
                    (new_shares, new_avg, new_cost, new_fee, slug_norm, nrm_norm, existing["id"]),
                )
            else:
                await self.conn.execute(
                    """
                    INSERT INTO positions (
                        bot_id, condition_id, market_question, token_id, outcome,
                        shares, avg_entry_price, cost_usd, source_wallet,
                        status, opened_at, closed_at, buy_count, execution_status,
                        event_slug, neg_risk_market_id, entry_fee_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, NULL, 1, ?, ?, ?, ?)
                    """,
                    (
                        bot_id,
                        condition_id,
                        market_question,
                        token_id,
                        outcome,
                        shares,
                        sim_price,
                        gross_usd,
                        wallet_norm,
                        now,
                        execution_status,
                        slug_norm,
                        nrm_norm,
                        extra_entry_fee,
                    ),
                )

            cash_cur = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?",
                (bot_id,),
            )
            cash_row = await cash_cur.fetchone()
            new_cash = float(cash_row["cash_usd"]) if cash_row else 0.0
            await self.conn.commit()
            return True, new_cash
        except sqlite3.IntegrityError:
            await self.conn.execute("ROLLBACK;")
            state = await self.get_bot_state(bot_id)
            return False, state.cash_usd if state else 0.0
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def commit_buy_atomic(
        self,
        *,
        bot_id: str,
        source_wallet: str,
        tx_hash: str,
        condition_id: str,
        market_question: str,
        token_id: str,
        outcome: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        gross_usd: float,
        shares: float,
        fee_usd: float,
        max_buys_per_market: int,
        max_usd_per_market: float,
        max_total_open_usd: float,
        min_cash_reserve_usd: float,
        dedup_cooldown_sec: float = 0.0,
        note: str = "",
        execution_status: str = "paper",
        event_slug: str = "",
        neg_risk_market_id: str = "",
        max_event_exposure_usd: float = 0.0,
        max_positions_per_whale_per_event: int = 0,
        whale_event_cooldown_hours: float = 0.0,
        deduct_fee_from_cash: bool = False,
    ) -> tuple[bool, float, str | None, str]:
        """Atomically verify all market/event/dedup/cash guards and commit BUY inside BEGIN IMMEDIATE.

        Guarantees zero race conditions between concurrent split-fills or rapid averaging-in.
        Returns (committed, cash_usd, reject_action, reject_reason).
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        wallet_norm = source_wallet.strip().lower()
        slug_norm = normalize_event_slug(event_slug)
        nrm_norm = (neg_risk_market_id or "").strip().lower()
        extra_entry_fee = max(0.0, float(fee_usd)) if deduct_fee_from_cash else 0.0
        cash_debit = float(gross_usd) + extra_entry_fee
        try:
            await self.conn.execute("BEGIN IMMEDIATE;")

            st_cur = await self.conn.execute(
                "SELECT cash_usd, is_active, pause_reason FROM bots_state WHERE bot_id = ?",
                (bot_id,),
            )
            st_row = await st_cur.fetchone()
            if st_row is None or not bool(st_row["is_active"]):
                cur_cash = float(st_row["cash_usd"]) if st_row else 0.0
                reason = str(st_row["pause_reason"] or "paused") if st_row else "paused"
                await self.conn.execute("ROLLBACK;")
                return False, cur_cash, "SKIP_FILTER", f"bot_inactive ({reason})"

            cur_cash = float(st_row["cash_usd"])

            # 1. Dedup cooldown check inside transaction (prevents split-fill double execution)
            if dedup_cooldown_sec > 0.0:
                last_cur = await self.conn.execute(
                    """
                    SELECT timestamp FROM trades_log
                     WHERE bot_id = ?
                       AND action = 'BUY'
                       AND LOWER(source_wallet) = ?
                       AND token_id = ?
                     ORDER BY id DESC
                     LIMIT 1
                    """,
                    (bot_id, wallet_norm, str(token_id)),
                )
                last_row = await last_cur.fetchone()
                if last_row is not None and last_row["timestamp"]:
                    try:
                        last_dt = datetime.fromisoformat(str(last_row["timestamp"]).replace("Z", "+00:00"))
                        if last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        age_sec = max(0.0, (now_dt - last_dt).total_seconds())
                        if age_sec < dedup_cooldown_sec:
                            await self.conn.execute("ROLLBACK;")
                            return (
                                False,
                                cur_cash,
                                "SKIP_DEDUP_COOLDOWN",
                                f"dedup_cooldown ({age_sec:.0f}s < {dedup_cooldown_sec:.0f}s)",
                            )
                    except ValueError:
                        pass

            # 2. Hard per-market cap (max_buys_per_market & max_usd_per_market)
            mkt_cur = await self.conn.execute(
                """
                SELECT COALESCE(SUM(COALESCE(buy_count, 1)), 0) AS buys_cnt,
                       COALESCE(SUM(cost_usd), 0.0) AS mkt_cost
                  FROM positions
                 WHERE bot_id = ? AND condition_id = ? AND status = 'OPEN'
                """,
                (bot_id, condition_id),
            )
            mkt_row = await mkt_cur.fetchone()
            mkt_buys = int(mkt_row["buys_cnt"] or 0) if mkt_row else 0
            mkt_cost = float(mkt_row["mkt_cost"] or 0.0) if mkt_row else 0.0

            if max_buys_per_market > 0 and mkt_buys >= max_buys_per_market:
                await self.conn.execute("ROLLBACK;")
                return (
                    False,
                    cur_cash,
                    "SKIP_MARKET_CAP",
                    f"market_buys_cap ({mkt_buys} >= {max_buys_per_market})",
                )

            if max_usd_per_market > 0.0 and (mkt_cost + gross_usd > max_usd_per_market + 1e-9):
                await self.conn.execute("ROLLBACK;")
                return (
                    False,
                    cur_cash,
                    "SKIP_MARKET_CAP",
                    f"market_usd_cap (${mkt_cost:.2f} + ${gross_usd:.2f} > ${max_usd_per_market:.2f})",
                )

            # 2a. Per-whale correlated event cap (max N open / recent-window positions of the same whale per event_slug)
            if max_positions_per_whale_per_event > 0 and (slug_norm or nrm_norm):
                whale_ev_cnt = await self._query_whale_event_open_count(
                    bot_id,
                    wallet_norm,
                    slug_norm,
                    nrm_norm,
                    cooldown_hours=whale_event_cooldown_hours,
                    now_utc=now_dt,
                )
                if whale_ev_cnt >= max_positions_per_whale_per_event:
                    await self.conn.execute("ROLLBACK;")
                    ev_lbl = slug_norm or nrm_norm[:16]
                    win_txt = f"/{whale_event_cooldown_hours:g}h" if whale_event_cooldown_hours > 0 else ""
                    return (
                        False,
                        cur_cash,
                        "SKIP_WHALE_EVENT_CAP",
                        f"whale_event_cap ({ev_lbl}: count{win_txt}={whale_ev_cnt} >= {max_positions_per_whale_per_event})",
                    )

            # 2b. Correlated event cap across canonical event_slug / negRiskMarketID (P1-6)
            if max_event_exposure_usd > 0.0 and (slug_norm or nrm_norm):
                ev_cost = await self._query_event_open_cost(bot_id, slug_norm, nrm_norm)
                if ev_cost + gross_usd > max_event_exposure_usd + 1e-9:
                    await self.conn.execute("ROLLBACK;")
                    ev_lbl = slug_norm or nrm_norm[:16]
                    return (
                        False,
                        cur_cash,
                        "SKIP_EVENT_CAP",
                        f"event_cap ({ev_lbl}: ${ev_cost:.2f} + ${gross_usd:.2f} > ${max_event_exposure_usd:.2f})",
                    )

            # 3. Portfolio total exposure & cash reserve
            tot_cur = await self.conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM positions WHERE bot_id = ? AND status = 'OPEN'",
                (bot_id,),
            )
            tot_row = await tot_cur.fetchone()
            total_open = float(tot_row["total"] or 0.0) if tot_row else 0.0
            if total_open + gross_usd > max_total_open_usd + 1e-9:
                await self.conn.execute("ROLLBACK;")
                return (
                    False,
                    cur_cash,
                    "SKIP_FILTER",
                    f"max_open_limit (${total_open:.2f} + ${gross_usd:.2f} > ${max_total_open_usd:.2f})",
                )

            if cur_cash - gross_usd < min_cash_reserve_usd - 1e-9:
                await self.conn.execute("ROLLBACK;")
                return (
                    False,
                    cur_cash,
                    "SKIP_FILTER",
                    f"cash_reserve_limit (cash=${cur_cash:.2f} - ${gross_usd:.2f} < ${min_cash_reserve_usd:.2f})",
                )

            # 4. Atomic INSERT trade + cash deduction + position upsert
            cur = await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, source_wallet, tx_hash,
                    market_question, token_id, outcome,
                    wallet_price, sim_price, slippage_pct,
                    size_usd, shares, fee_usd, pnl_usd, note, execution_status
                ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    bot_id,
                    now,
                    wallet_norm,
                    tx_hash or None,
                    market_question,
                    token_id,
                    outcome,
                    wallet_price,
                    sim_price,
                    slippage_pct,
                    gross_usd,
                    shares,
                    fee_usd,
                    note,
                    execution_status,
                ),
            )
            if cur.rowcount == 0:
                await self.conn.execute("ROLLBACK;")
                return False, cur_cash, None, "duplicate_tx"

            await self.conn.execute(
                """
                UPDATE bots_state
                   SET cash_usd = cash_usd - ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (cash_debit, now, bot_id),
            )

            pos_cur = await self.conn.execute(
                """
                SELECT id, shares, avg_entry_price, cost_usd, COALESCE(entry_fee_usd, 0.0) AS entry_fee_usd
                  FROM positions
                 WHERE bot_id = ?
                   AND LOWER(source_wallet) = ?
                   AND token_id = ?
                   AND status = 'OPEN'
                 ORDER BY id ASC
                 LIMIT 1
                """,
                (bot_id, wallet_norm, token_id),
            )
            existing = await pos_cur.fetchone()
            if existing is not None:
                old_shares = float(existing["shares"])
                old_avg = float(existing["avg_entry_price"])
                old_cost = float(existing["cost_usd"])
                old_fee = float(existing["entry_fee_usd"] or 0.0)
                new_shares = old_shares + shares
                new_cost = old_cost + gross_usd
                new_fee = old_fee + extra_entry_fee
                new_avg = ((old_shares * old_avg) + (shares * sim_price)) / new_shares
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET shares = ?,
                           avg_entry_price = ?,
                           cost_usd = ?,
                           entry_fee_usd = ?,
                           buy_count = COALESCE(buy_count, 1) + 1,
                           event_slug = CASE WHEN COALESCE(event_slug, '') = '' THEN ? ELSE event_slug END,
                           neg_risk_market_id = CASE WHEN COALESCE(neg_risk_market_id, '') = '' THEN ? ELSE neg_risk_market_id END
                     WHERE id = ?
                    """,
                    (new_shares, new_avg, new_cost, new_fee, slug_norm, nrm_norm, existing["id"]),
                )
            else:
                await self.conn.execute(
                    """
                    INSERT INTO positions (
                        bot_id, condition_id, market_question, token_id, outcome,
                        shares, avg_entry_price, cost_usd, source_wallet,
                        status, opened_at, closed_at, buy_count, execution_status,
                        event_slug, neg_risk_market_id, entry_fee_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, NULL, 1, ?, ?, ?, ?)
                    """,
                    (
                        bot_id,
                        condition_id,
                        market_question,
                        token_id,
                        outcome,
                        shares,
                        sim_price,
                        gross_usd,
                        wallet_norm,
                        now,
                        execution_status,
                        slug_norm,
                        nrm_norm,
                        extra_entry_fee,
                    ),
                )

            cash_cur = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?",
                (bot_id,),
            )
            cash_row = await cash_cur.fetchone()
            new_cash = float(cash_row["cash_usd"]) if cash_row else 0.0
            await self.conn.commit()
            return True, new_cash, None, "ok"
        except sqlite3.IntegrityError:
            await self.conn.execute("ROLLBACK;")
            state = await self.get_bot_state(bot_id)
            return False, state.cash_usd if state else 0.0, None, "duplicate_tx"
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def commit_sell(
        self,
        bot_id: str,
        position_id: int,
        source_wallet: str,
        tx_hash: str,
        market_question: str,
        token_id: str,
        outcome: str,
        wallet_price: float,
        sim_price: float,
        slippage_pct: float,
        shares_sold: float,
        gross_proceeds_usd: float,
        net_proceeds_usd: float,
        fee_usd: float,
        cost_basis_sold: float,
        close_completely: bool,
        note: str = "",
        execution_status: str = "paper",
    ) -> tuple[bool, float, float]:
        """Atomically record SELL trade, credit cash, reduce/close position.

        Returns (committed, pnl_usd, new_cash_usd).
        """
        now = utc_now_iso()
        try:
            await self.conn.execute("BEGIN IMMEDIATE;")
            pcur = await self.conn.execute(
                "SELECT shares, COALESCE(entry_fee_usd, 0.0) AS entry_fee_usd FROM positions WHERE id = ?",
                (position_id,),
            )
            prow = await pcur.fetchone()
            pos_entry_fee = float(prow["entry_fee_usd"] or 0.0) if prow is not None else 0.0
            pos_shares_cur = float(prow["shares"] or 0.0) if prow is not None else 0.0
            if close_completely:
                entry_fee_sold = pos_entry_fee
            elif pos_shares_cur > 1e-9:
                entry_fee_sold = pos_entry_fee * min(1.0, max(0.0, float(shares_sold) / pos_shares_cur))
            else:
                entry_fee_sold = 0.0

            pnl_usd = net_proceeds_usd - cost_basis_sold - entry_fee_sold
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, source_wallet, tx_hash,
                    market_question, token_id, outcome,
                    wallet_price, sim_price, slippage_pct,
                    size_usd, shares, fee_usd, pnl_usd, note, execution_status
                ) VALUES (?, ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bot_id,
                    now,
                    source_wallet.lower(),
                    tx_hash or None,
                    market_question,
                    token_id,
                    outcome,
                    wallet_price,
                    sim_price,
                    slippage_pct,
                    gross_proceeds_usd,
                    shares_sold,
                    fee_usd,
                    pnl_usd,
                    note,
                    execution_status,
                ),
            )

            await self.conn.execute(
                """
                UPDATE bots_state
                   SET cash_usd = cash_usd + ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (net_proceeds_usd, now, bot_id),
            )

            if close_completely:
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET shares = 0.0,
                           cost_usd = 0.0,
                           entry_fee_usd = 0.0,
                           status = 'CLOSED',
                           closed_at = ?
                     WHERE id = ?
                    """,
                    (now, position_id),
                )
            else:
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET shares = MAX(0.0, shares - ?),
                           cost_usd = MAX(0.0, cost_usd - ?),
                           entry_fee_usd = MAX(0.0, COALESCE(entry_fee_usd, 0.0) - ?)
                     WHERE id = ?
                    """,
                    (shares_sold, cost_basis_sold, entry_fee_sold, position_id),
                )

            cash_cur = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?",
                (bot_id,),
            )
            cash_row = await cash_cur.fetchone()
            new_cash = float(cash_row["cash_usd"]) if cash_row else 0.0
            await self.conn.commit()
            return True, pnl_usd, new_cash
        except sqlite3.IntegrityError:
            await self.conn.execute("ROLLBACK;")
            state = await self.get_bot_state(bot_id)
            return False, 0.0, state.cash_usd if state else 0.0
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def commit_resolve(
        self,
        bot_id: str,
        position: Position,
        settlement_price: float,
        note: str = "",
        payout_usd_override: float | None = None,
    ) -> tuple[bool, float, float, float]:
        """Atomically settle an OPEN position on market resolution (0% fee).

        When ``payout_usd_override`` is provided (e.g. exact on-chain ``REDEEM`` USDC payout),
        it is used directly as ``payout_usd`` so ``cash_usd`` and ``realized_pnl`` match
        on-chain ``pUSD`` without share-rounding drift.

        Returns (committed, payout_usd, pnl_usd, new_cash_usd).
        """
        now = utc_now_iso()
        if payout_usd_override is not None:
            payout_usd = max(0.0, float(payout_usd_override))
        else:
            payout_usd = position.shares * settlement_price
        resolve_tx_key = f"resolve:{bot_id}:{position.id}"
        try:
            await self.conn.execute("BEGIN IMMEDIATE;")
            # Re-verify still OPEN inside transaction and read actual entry_fee_usd
            cur = await self.conn.execute(
                "SELECT status, COALESCE(entry_fee_usd, 0.0) AS entry_fee_usd FROM positions WHERE id = ?",
                (position.id,),
            )
            row = await cur.fetchone()
            if row is None or row["status"] != "OPEN":
                await self.conn.execute("ROLLBACK;")
                state = await self.get_bot_state(bot_id)
                return False, 0.0, 0.0, state.cash_usd if state else 0.0

            entry_fee = float(row["entry_fee_usd"] or 0.0)
            pnl_usd = payout_usd - position.cost_usd - entry_fee

            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, source_wallet, tx_hash,
                    market_question, token_id, outcome,
                    wallet_price, sim_price, slippage_pct,
                    size_usd, shares, fee_usd, pnl_usd, note
                ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, NULL, ?, 0.0, ?, ?, 0.0, ?, ?)
                """,
                (
                    bot_id,
                    now,
                    position.source_wallet.lower(),
                    resolve_tx_key,
                    position.market_question,
                    position.token_id,
                    position.outcome,
                    settlement_price,
                    payout_usd,
                    position.shares,
                    pnl_usd,
                    note,
                ),
            )

            await self.conn.execute(
                """
                UPDATE bots_state
                   SET cash_usd = cash_usd + ?,
                       updated_at = ?
                 WHERE bot_id = ?
                """,
                (payout_usd, now, bot_id),
            )

            await self.conn.execute(
                """
                UPDATE positions
                   SET status = 'CLOSED',
                       closed_at = ?
                 WHERE id = ?
                """,
                (now, position.id),
            )

            cash_cur = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?",
                (bot_id,),
            )
            cash_row = await cash_cur.fetchone()
            new_cash = float(cash_row["cash_usd"]) if cash_row else 0.0
            await self.conn.commit()
            return True, payout_usd, pnl_usd, new_cash
        except sqlite3.IntegrityError:
            await self.conn.execute("ROLLBACK;")
            state = await self.get_bot_state(bot_id)
            return False, 0.0, 0.0, state.cash_usd if state else 0.0
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    # ------------------------------------------------------------------
    # Analytics / Stats
    # ------------------------------------------------------------------
    async def get_stats(self, bot_id: str, since_iso: str | None = None) -> dict[str, Any]:
        where_clause = "WHERE bot_id = ?"
        params: list[Any] = [bot_id]
        if since_iso is not None:
            where_clause += " AND timestamp >= ?"
            params.append(since_iso)

        cur = await self.conn.execute(
            f"""
            SELECT action,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(size_usd), 0.0) AS total_size,
                   COALESCE(SUM(fee_usd), 0.0) AS total_fees,
                   COALESCE(SUM(pnl_usd), 0.0) AS total_pnl,
                   AVG(slippage_pct) AS avg_slippage,
                   SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN pnl_usd < 0 THEN 1 ELSE 0 END) AS losses
              FROM trades_log
              {where_clause}
             GROUP BY action
            """,
            params,
        )
        rows = await cur.fetchall()
        by_action: dict[str, dict[str, Any]] = {}
        for r in rows:
            by_action[r["action"]] = {
                "count": int(r["cnt"]),
                "total_size": float(r["total_size"]),
                "total_fees": float(r["total_fees"]),
                "total_pnl": float(r["total_pnl"]),
                "avg_slippage": float(r["avg_slippage"]) if r["avg_slippage"] is not None else None,
                "wins": int(r["wins"] or 0),
                "losses": int(r["losses"] or 0),
            }

        buys = by_action.get("BUY", {}).get("count", 0)
        sells = by_action.get("SELL", {}).get("count", 0)
        resolves = by_action.get("RESOLVE", {}).get("count", 0)
        skip_slip = by_action.get("SKIP_SLIPPAGE", {}).get("count", 0)
        skip_filter = by_action.get("SKIP_FILTER", {}).get("count", 0)
        skip_horizon = by_action.get("SKIP_HORIZON", {}).get("count", 0)
        skip_opposite_side = by_action.get("SKIP_OPPOSITE_SIDE", {}).get("count", 0)
        skip_cross_bot_opposite = by_action.get("SKIP_CROSS_BOT_OPPOSITE", {}).get("count", 0)
        skip_whale_cap = by_action.get("SKIP_WHALE_CAP", {}).get("count", 0)
        skip_market_cap = by_action.get("SKIP_MARKET_CAP", {}).get("count", 0)
        skip_dedup_cooldown = by_action.get("SKIP_DEDUP_COOLDOWN", {}).get("count", 0)

        wins = by_action.get("SELL", {}).get("wins", 0) + by_action.get("RESOLVE", {}).get("wins", 0)
        losses = by_action.get("SELL", {}).get("losses", 0) + by_action.get("RESOLVE", {}).get("losses", 0)
        closed_events = sells + resolves
        win_rate = (wins / (wins + losses) * 100.0) if (wins + losses) > 0 else 0.0
        realized_pnl = (
            by_action.get("SELL", {}).get("total_pnl", 0.0)
            + by_action.get("RESOLVE", {}).get("total_pnl", 0.0)
        )
        total_fees = sum(v.get("total_fees", 0.0) for v in by_action.values())

        return {
            "buys": buys,
            "sells": sells,
            "resolves": resolves,
            "closed_events": closed_events,
            "skip_slippage": skip_slip,
            "skip_filter": skip_filter,
            "skip_horizon": skip_horizon,
            "skip_opposite_side": skip_opposite_side,
            "skip_cross_bot_opposite": skip_cross_bot_opposite,
            "skip_whale_cap": skip_whale_cap,
            "skip_market_cap": skip_market_cap,
            "skip_dedup_cooldown": skip_dedup_cooldown,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "realized_pnl_usd": realized_pnl,
            "total_fees_usd": total_fees,
            "avg_buy_slippage_pct": by_action.get("BUY", {}).get("avg_slippage"),
            "avg_skip_slippage_pct": by_action.get("SKIP_SLIPPAGE", {}).get("avg_slippage"),
            "by_action": by_action,
        }

    async def get_wallet_stats(
        self,
        bot_id: str,
        since_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return per-wallet breakdown of realized PnL, executed trades, and SKIP_SLIPPAGE."""
        where_clause = "WHERE bot_id = ? AND source_wallet IS NOT NULL AND source_wallet != ''"
        params: list[Any] = [bot_id]
        if since_iso is not None:
            where_clause += " AND timestamp >= ?"
            params.append(since_iso)

        cur = await self.conn.execute(
            f"""
            SELECT LOWER(source_wallet) AS wallet,
                   SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                   SUM(CASE WHEN action = 'SELL' THEN 1 ELSE 0 END) AS sells,
                   SUM(CASE WHEN action = 'RESOLVE' THEN 1 ELSE 0 END) AS resolves,
                   SUM(CASE WHEN action = 'SKIP_SLIPPAGE' THEN 1 ELSE 0 END) AS skip_slippage,
                   SUM(CASE WHEN action = 'SKIP_FILTER' THEN 1 ELSE 0 END) AS skip_filter,
                   SUM(CASE WHEN action = 'SKIP_HORIZON' THEN 1 ELSE 0 END) AS skip_horizon,
                   SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd < 0 THEN 1 ELSE 0 END) AS losses,
                   COALESCE(SUM(CASE WHEN action IN ('SELL', 'RESOLVE') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl_usd,
                   AVG(CASE WHEN action = 'BUY' THEN slippage_pct END) AS avg_buy_slippage_pct
              FROM trades_log
              {where_clause}
             GROUP BY LOWER(source_wallet)
            """,
            params,
        )
        rows = await cur.fetchall()

        wallets_cur = await self.conn.execute(
            "SELECT LOWER(address) AS addr, label, is_active FROM tracked_wallets"
        )
        tracked_meta = {
            r["addr"]: {"label": r["label"], "is_active": bool(r["is_active"])}
            for r in await wallets_cur.fetchall()
        }

        by_wallet: dict[str, dict[str, Any]] = {}
        for r in rows:
            addr = r["wallet"]
            meta = tracked_meta.get(addr, {})
            wins = int(r["wins"] or 0)
            losses = int(r["losses"] or 0)
            by_wallet[addr] = {
                "address": addr,
                "label": meta.get("label") or (f"{addr[:6]}...{addr[-4:]}" if len(addr) >= 12 else addr),
                "is_active": meta.get("is_active", False),
                "buys": int(r["buys"] or 0),
                "sells": int(r["sells"] or 0),
                "resolves": int(r["resolves"] or 0),
                "skip_slippage": int(r["skip_slippage"] or 0),
                "skip_filter": int(r["skip_filter"] or 0),
                "skip_horizon": int(r["skip_horizon"] or 0),
                "wins": wins,
                "losses": losses,
                "win_rate_pct": (wins / (wins + losses) * 100.0) if (wins + losses) > 0 else 0.0,
                "realized_pnl_usd": float(r["realized_pnl_usd"] or 0.0),
                "avg_buy_slippage_pct": (
                    float(r["avg_buy_slippage_pct"])
                    if r["avg_buy_slippage_pct"] is not None
                    else None
                ),
            }

        # Include active tracked wallets that haven't generated trades yet
        for addr, meta in tracked_meta.items():
            if meta["is_active"] and addr not in by_wallet:
                by_wallet[addr] = {
                    "address": addr,
                    "label": meta["label"] or (f"{addr[:6]}...{addr[-4:]}" if len(addr) >= 12 else addr),
                    "is_active": True,
                    "buys": 0,
                    "sells": 0,
                    "resolves": 0,
                    "skip_slippage": 0,
                    "skip_filter": 0,
                    "skip_horizon": 0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate_pct": 0.0,
                    "realized_pnl_usd": 0.0,
                    "avg_buy_slippage_pct": None,
                }

        result = list(by_wallet.values())
        result.sort(key=lambda w: (w["realized_pnl_usd"], w["buys"]), reverse=True)
        return result
