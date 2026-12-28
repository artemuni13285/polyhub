"""Async SQLite WAL persistence layer for sim_poly_maker (Paper Mode, strict accounting invariant)."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS bots_state (
    bot_id TEXT PRIMARY KEY,
    initial_balance_usd REAL NOT NULL,
    cash_usd REAL NOT NULL,
    peak_equity_usd REAL NOT NULL,
    daily_start_equity_usd REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    pause_reason TEXT,
    updated_at TEXT NOT NULL,
    daily_reset_date TEXT
);

CREATE TABLE IF NOT EXISTS bot_meta (
    bot_id TEXT NOT NULL,
    meta_key TEXT NOT NULL,
    meta_value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, meta_key)
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    event_slug TEXT NOT NULL DEFAULT '',
    event_title TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'TIER_A',
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    end_date TEXT NOT NULL DEFAULT '',
    shares REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    fee_rate REAL NOT NULL DEFAULT 0.0,
    fee_exponent REAL NOT NULL DEFAULT 1.0,
    status TEXT NOT NULL DEFAULT 'OPEN',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT,
    settlement_price REAL,
    payout_usd REAL,
    realized_pnl_usd REAL
);

CREATE INDEX IF NOT EXISTS idx_maker_positions_status ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_maker_positions_cond_side ON positions(bot_id, condition_id, side, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT NOT NULL DEFAULT '',
    event_slug TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    side TEXT NOT NULL DEFAULT '',
    token_id TEXT NOT NULL DEFAULT '',
    price REAL,
    shares REAL,
    size_usd REAL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    pnl_usd REAL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_maker_trades_ts ON trades_log(bot_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_maker_trades_action ON trades_log(bot_id, action);

CREATE TABLE IF NOT EXISTS skipped_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    reason TEXT NOT NULL,
    condition_id TEXT NOT NULL DEFAULT '',
    event_slug TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    midpoint REAL,
    est_daily_usd REAL,
    details TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_maker_skips_ts ON skipped_signals(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_maker_skips_reason ON skipped_signals(reason);

CREATE TABLE IF NOT EXISTS maker_markets (
    slot_index INTEGER PRIMARY KEY,
    condition_id TEXT NOT NULL UNIQUE,
    event_slug TEXT NOT NULL,
    event_title TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    tier TEXT NOT NULL,
    yes_token_id TEXT NOT NULL,
    no_token_id TEXT NOT NULL,
    end_date TEXT NOT NULL DEFAULT '',
    neg_risk INTEGER NOT NULL DEFAULT 0,
    tick_size REAL NOT NULL DEFAULT 0.01,
    rewards_min_size REAL NOT NULL DEFAULT 100.0,
    rewards_max_spread REAL NOT NULL DEFAULT 0.045,
    daily_pool_usd REAL NOT NULL DEFAULT 0.0,
    fee_type TEXT NOT NULL DEFAULT '',
    fee_rate REAL NOT NULL DEFAULT 0.0,
    fee_exponent REAL NOT NULL DEFAULT 1.0,
    slot_capital_usd REAL NOT NULL DEFAULT 1000.0,
    midpoint REAL NOT NULL DEFAULT 0.5,
    best_bid REAL NOT NULL DEFAULT 0.0,
    best_ask REAL NOT NULL DEFAULT 0.0,
    spread_usd REAL NOT NULL DEFAULT 0.0,
    our_yes_bid REAL NOT NULL DEFAULT 0.0,
    our_no_bid REAL NOT NULL DEFAULT 0.0,
    our_yes_shares INTEGER NOT NULL DEFAULT 0,
    our_no_shares INTEGER NOT NULL DEFAULT 0,
    inv_yes_shares REAL NOT NULL DEFAULT 0.0,
    inv_yes_avg_price REAL NOT NULL DEFAULT 0.0,
    inv_yes_cost_usd REAL NOT NULL DEFAULT 0.0,
    inv_no_shares REAL NOT NULL DEFAULT 0.0,
    inv_no_avg_price REAL NOT NULL DEFAULT 0.0,
    inv_no_cost_usd REAL NOT NULL DEFAULT 0.0,
    comp_usd_in_zone REAL NOT NULL DEFAULT 0.0,
    q_our REAL NOT NULL DEFAULT 0.0,
    q_comp REAL NOT NULL DEFAULT 0.0,
    est_daily_reward_usd REAL NOT NULL DEFAULT 0.0,
    max_1h_jump_72h REAL NOT NULL DEFAULT 0.0,
    jumps_ge_2c_72h INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'QUOTING',
    status_reason TEXT NOT NULL DEFAULT '',
    cooldown_until TEXT,
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maker_reward_ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    utc_date TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'QUOTING',
    midpoint REAL NOT NULL DEFAULT 0.0,
    q_our REAL NOT NULL DEFAULT 0.0,
    q_comp REAL NOT NULL DEFAULT 0.0,
    daily_pool_usd REAL NOT NULL DEFAULT 0.0,
    reward_cents REAL NOT NULL DEFAULT 0.0,
    reward_usd REAL NOT NULL DEFAULT 0.0,
    zero_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_maker_ticks_date ON maker_reward_ticks(utc_date, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_maker_ticks_cond ON maker_reward_ticks(condition_id, timestamp DESC);

CREATE TABLE IF NOT EXISTS maker_daily_rewards (
    utc_date TEXT PRIMARY KEY,
    accrued_usd REAL NOT NULL DEFAULT 0.0,
    paid_usd REAL NOT NULL DEFAULT 0.0,
    burned_usd REAL NOT NULL DEFAULT 0.0,
    adverse_pnl_usd REAL NOT NULL DEFAULT 0.0,
    merge_pnl_usd REAL NOT NULL DEFAULT 0.0,
    ticks_total INTEGER NOT NULL DEFAULT 0,
    ticks_quoting INTEGER NOT NULL DEFAULT 0,
    ticks_zero INTEGER NOT NULL DEFAULT 0,
    circuit_breaker_hits INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACCRUING',
    settled_at TEXT,
    updated_at TEXT NOT NULL
);
"""


class MakerDB:
    """Async SQLite WAL database for sim_poly_maker with strict accounting integrity."""

    def __init__(self, db_path: str | Path, *, bot_id: str = "poly_maker") -> None:
        self.db_path = Path(db_path)
        self.bot_id = bot_id
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("MakerDB is not connected")
        return self._conn

    async def connect(self, *, initial_balance_usd: float = 5000.0) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

        now = utc_now_iso()
        today = now[:10]
        cur = await self._conn.execute(
            "SELECT bot_id FROM bots_state WHERE bot_id = ?", (self.bot_id,)
        )
        if await cur.fetchone() is None:
            await self._conn.execute(
                """
                INSERT INTO bots_state (
                    bot_id, initial_balance_usd, cash_usd, peak_equity_usd,
                    daily_start_equity_usd, is_active, pause_reason, updated_at, daily_reset_date
                ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    self.bot_id,
                    float(initial_balance_usd),
                    float(initial_balance_usd),
                    float(initial_balance_usd),
                    float(initial_balance_usd),
                    now,
                    today,
                ),
            )
            await self._conn.commit()

        await self.ensure_daily_reward_row(today, now_iso=now)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def get_bot_state(self) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM bots_state WHERE bot_id = ?", (self.bot_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else {}

    async def set_bot_active(self, is_active: bool, pause_reason: str | None = None, *, now_iso: str | None = None) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            "UPDATE bots_state SET is_active = ?, pause_reason = ?, updated_at = ? WHERE bot_id = ?",
            (1 if is_active else 0, pause_reason, ts, self.bot_id),
        )
        await self.conn.commit()

    async def update_watermarks(
        self,
        *,
        peak_equity_usd: float,
        daily_start_equity_usd: float,
        daily_reset_date: str,
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            UPDATE bots_state
               SET peak_equity_usd = ?, daily_start_equity_usd = ?,
                   daily_reset_date = ?, updated_at = ?
             WHERE bot_id = ?
            """,
            (float(peak_equity_usd), float(daily_start_equity_usd), daily_reset_date, ts, self.bot_id),
        )
        await self.conn.commit()

    async def set_meta(self, key: str, value: str, *, now_iso: str | None = None) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO bot_meta (bot_id, meta_key, meta_value, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(bot_id, meta_key) DO UPDATE SET
                meta_value = excluded.meta_value,
                updated_at = excluded.updated_at
            """,
            (self.bot_id, key, str(value), ts),
        )
        await self.conn.commit()

    async def get_meta(self, key: str, default: str = "") -> str:
        cur = await self.conn.execute(
            "SELECT meta_value FROM bot_meta WHERE bot_id = ? AND meta_key = ?",
            (self.bot_id, key),
        )
        row = await cur.fetchone()
        return str(row["meta_value"]) if row else default

    async def ensure_daily_reward_row(self, utc_date: str, *, now_iso: str | None = None) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO maker_daily_rewards (
                utc_date, accrued_usd, paid_usd, burned_usd, adverse_pnl_usd, merge_pnl_usd,
                ticks_total, ticks_quoting, ticks_zero, circuit_breaker_hits, status, settled_at, updated_at
            ) VALUES (?, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, 0, 'ACCRUING', NULL, ?)
            """,
            (utc_date, ts),
        )
        await self.conn.commit()

    async def log_skip(
        self,
        *,
        reason: str,
        condition_id: str = "",
        event_slug: str = "",
        question: str = "",
        tier: str = "",
        midpoint: float | None = None,
        est_daily_usd: float | None = None,
        details: str = "",
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, reason, condition_id, event_slug, question, tier, midpoint, est_daily_usd, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, reason, condition_id, event_slug, question[:220], tier, midpoint, est_daily_usd, details[:350]),
        )
        await self.conn.commit()

    async def get_active_markets(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM maker_markets ORDER BY slot_index ASC")
        return [dict(r) for r in await cur.fetchall()]

    async def get_open_positions(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? AND status = 'OPEN' ORDER BY id ASC",
            (self.bot_id,),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def upsert_market_slot(self, slot_data: dict[str, Any], *, now_iso: str | None = None) -> None:
        ts = now_iso or utc_now_iso()
        slot_index = int(slot_data["slot_index"])
        cid = str(slot_data["condition_id"])
        # Remove any stale entry occupying this slot_index with a different condition_id
        await self.conn.execute(
            "DELETE FROM maker_markets WHERE slot_index = ? AND condition_id != ?",
            (slot_index, cid),
        )
        await self.conn.execute(
            """
            INSERT INTO maker_markets (
                slot_index, condition_id, event_slug, event_title, question, tier,
                yes_token_id, no_token_id, end_date, neg_risk, tick_size,
                rewards_min_size, rewards_max_spread, daily_pool_usd,
                fee_type, fee_rate, fee_exponent, slot_capital_usd,
                midpoint, best_bid, best_ask, spread_usd,
                our_yes_bid, our_no_bid, our_yes_shares, our_no_shares,
                inv_yes_shares, inv_yes_avg_price, inv_yes_cost_usd,
                inv_no_shares, inv_no_avg_price, inv_no_cost_usd,
                comp_usd_in_zone, q_our, q_comp, est_daily_reward_usd,
                max_1h_jump_72h, jumps_ge_2c_72h, status, status_reason,
                cooldown_until, added_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?
            )
            ON CONFLICT(condition_id) DO UPDATE SET
                slot_index = excluded.slot_index,
                event_slug = excluded.event_slug,
                event_title = excluded.event_title,
                question = excluded.question,
                tier = excluded.tier,
                end_date = excluded.end_date,
                neg_risk = excluded.neg_risk,
                tick_size = excluded.tick_size,
                rewards_min_size = excluded.rewards_min_size,
                rewards_max_spread = excluded.rewards_max_spread,
                daily_pool_usd = excluded.daily_pool_usd,
                fee_type = excluded.fee_type,
                fee_rate = excluded.fee_rate,
                fee_exponent = excluded.fee_exponent,
                slot_capital_usd = excluded.slot_capital_usd,
                midpoint = excluded.midpoint,
                best_bid = excluded.best_bid,
                best_ask = excluded.best_ask,
                spread_usd = excluded.spread_usd,
                our_yes_bid = excluded.our_yes_bid,
                our_no_bid = excluded.our_no_bid,
                our_yes_shares = excluded.our_yes_shares,
                our_no_shares = excluded.our_no_shares,
                comp_usd_in_zone = excluded.comp_usd_in_zone,
                q_our = excluded.q_our,
                q_comp = excluded.q_comp,
                est_daily_reward_usd = excluded.est_daily_reward_usd,
                max_1h_jump_72h = excluded.max_1h_jump_72h,
                jumps_ge_2c_72h = excluded.jumps_ge_2c_72h,
                status = excluded.status,
                status_reason = excluded.status_reason,
                cooldown_until = excluded.cooldown_until,
                updated_at = excluded.updated_at
            """,
            (
                slot_index,
                cid,
                str(slot_data.get("event_slug") or ""),
                str(slot_data.get("event_title") or ""),
                str(slot_data.get("question") or ""),
                str(slot_data.get("tier") or "TIER_A"),
                str(slot_data.get("yes_token_id") or ""),
                str(slot_data.get("no_token_id") or ""),
                str(slot_data.get("end_date") or ""),
                1 if slot_data.get("neg_risk") else 0,
                float(slot_data.get("tick_size") or 0.01),
                float(slot_data.get("rewards_min_size") or 100.0),
                float(slot_data.get("rewards_max_spread") or 0.045),
                float(slot_data.get("daily_pool_usd") or 0.0),
                str(slot_data.get("fee_type") or ""),
                float(slot_data.get("fee_rate") or 0.0),
                float(slot_data.get("fee_exponent") or 1.0),
                float(slot_data.get("slot_capital_usd") or 1000.0),
                float(slot_data.get("midpoint") or 0.5),
                float(slot_data.get("best_bid") or 0.0),
                float(slot_data.get("best_ask") or 0.0),
                float(slot_data.get("spread_usd") or 0.0),
                float(slot_data.get("our_yes_bid") or 0.0),
                float(slot_data.get("our_no_bid") or 0.0),
                int(slot_data.get("our_yes_shares") or 0),
                int(slot_data.get("our_no_shares") or 0),
                float(slot_data.get("inv_yes_shares") or 0.0),
                float(slot_data.get("inv_yes_avg_price") or 0.0),
                float(slot_data.get("inv_yes_cost_usd") or 0.0),
                float(slot_data.get("inv_no_shares") or 0.0),
                float(slot_data.get("inv_no_avg_price") or 0.0),
                float(slot_data.get("inv_no_cost_usd") or 0.0),
                float(slot_data.get("comp_usd_in_zone") or 0.0),
                float(slot_data.get("q_our") or 0.0),
                float(slot_data.get("q_comp") or 0.0),
                float(slot_data.get("est_daily_reward_usd") or 0.0),
                float(slot_data.get("max_1h_jump_72h") or 0.0),
                int(slot_data.get("jumps_ge_2c_72h") or 0),
                str(slot_data.get("status") or "QUOTING"),
                str(slot_data.get("status_reason") or ""),
                slot_data.get("cooldown_until"),
                str(slot_data.get("added_at") or ts),
                ts,
            ),
        )
        await self.conn.commit()

    async def update_market_runtime(
        self,
        condition_id: str,
        *,
        midpoint: float,
        best_bid: float,
        best_ask: float,
        spread_usd: float,
        our_yes_bid: float,
        our_no_bid: float,
        our_yes_shares: int,
        our_no_shares: int,
        comp_usd_in_zone: float,
        q_our: float,
        q_comp: float,
        est_daily_reward_usd: float,
        status: str,
        status_reason: str = "",
        cooldown_until: str | None = None,
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            UPDATE maker_markets
               SET midpoint = ?, best_bid = ?, best_ask = ?, spread_usd = ?,
                   our_yes_bid = ?, our_no_bid = ?, our_yes_shares = ?, our_no_shares = ?,
                   comp_usd_in_zone = ?, q_our = ?, q_comp = ?, est_daily_reward_usd = ?,
                   status = ?, status_reason = ?, cooldown_until = ?, updated_at = ?
             WHERE condition_id = ?
            """,
            (
                midpoint,
                best_bid,
                best_ask,
                spread_usd,
                our_yes_bid,
                our_no_bid,
                int(our_yes_shares),
                int(our_no_shares),
                comp_usd_in_zone,
                q_our,
                q_comp,
                est_daily_reward_usd,
                status,
                status_reason,
                cooldown_until,
                ts,
                condition_id,
            ),
        )
        await self.conn.commit()

    async def record_toxic_fill(
        self,
        *,
        market: dict[str, Any],
        side: str,  # "YES" | "NO"
        price: float,
        shares: float,
        note: str = "",
        now_iso: str | None = None,
    ) -> tuple[bool, float]:
        """Atomically record a pessimistic maker fill (0% maker fee; deducts cost from cash_usd)."""
        side_u = side.upper()
        if side_u not in ("YES", "NO") or shares <= 0.0 or price <= 0.0:
            return False, 0.0

        ts = now_iso or utc_now_iso()
        cid = str(market["condition_id"])
        token_id = str(market["yes_token_id"] if side_u == "YES" else market["no_token_id"])
        cost_usd = round(shares * price, 6)

        await self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,)
            )
            st = await cur.fetchone()
            cash = float(st["cash_usd"]) if st else 0.0
            if cost_usd > cash + 1e-6:
                # Cap fill to remaining available cash so cash never goes negative
                shares = round(max(0.0, cash / price), 4)
                cost_usd = round(shares * price, 6)
                if shares <= 1e-6 or cost_usd <= 1e-6:
                    await self.conn.execute("ROLLBACK;")
                    return False, cash

            new_cash = round(cash - cost_usd, 6)
            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (new_cash, ts, self.bot_id),
            )

            # Upsert open position for (bot_id, condition_id, side)
            cur_p = await self.conn.execute(
                """
                SELECT id, shares, cost_usd FROM positions
                 WHERE bot_id = ? AND condition_id = ? AND side = ? AND status = 'OPEN'
                 LIMIT 1
                """,
                (self.bot_id, cid, side_u),
            )
            existing = await cur_p.fetchone()
            if existing is not None:
                tot_sh = round(float(existing["shares"]) + shares, 6)
                tot_cost = round(float(existing["cost_usd"]) + cost_usd, 6)
                avg_px = round(tot_cost / tot_sh, 6) if tot_sh > 0 else price
                await self.conn.execute(
                    "UPDATE positions SET shares = ?, cost_usd = ?, entry_vwap = ? WHERE id = ?",
                    (tot_sh, tot_cost, avg_px, int(existing["id"])),
                )
            else:
                tot_sh = round(shares, 6)
                tot_cost = round(cost_usd, 6)
                avg_px = round(price, 6)
                await self.conn.execute(
                    """
                    INSERT INTO positions (
                        bot_id, condition_id, event_slug, event_title, question, tier,
                        outcome, side, token_id, end_date, shares, entry_vwap, cost_usd,
                        fee_usd, fee_rate, fee_exponent, status, opened_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 'OPEN', ?)
                    """,
                    (
                        self.bot_id,
                        cid,
                        str(market.get("event_slug") or ""),
                        str(market.get("event_title") or ""),
                        str(market.get("question") or ""),
                        str(market.get("tier") or "TIER_A"),
                        side_u,
                        side_u,
                        token_id,
                        str(market.get("end_date") or ""),
                        tot_sh,
                        avg_px,
                        tot_cost,
                        float(market.get("fee_rate") or 0.0),
                        float(market.get("fee_exponent") or 1.0),
                        ts,
                    ),
                )

            if side_u == "YES":
                await self.conn.execute(
                    """
                    UPDATE maker_markets
                       SET inv_yes_shares = ?, inv_yes_avg_price = ?, inv_yes_cost_usd = ?, updated_at = ?
                     WHERE condition_id = ?
                    """,
                    (tot_sh, avg_px, tot_cost, ts, cid),
                )
            else:
                await self.conn.execute(
                    """
                    UPDATE maker_markets
                       SET inv_no_shares = ?, inv_no_avg_price = ?, inv_no_cost_usd = ?, updated_at = ?
                     WHERE condition_id = ?
                    """,
                    (tot_sh, avg_px, tot_cost, ts, cid),
                )

            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, condition_id, event_slug, question, tier,
                    side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note
                ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, NULL, ?)
                """,
                (
                    self.bot_id,
                    ts,
                    cid,
                    str(market.get("event_slug") or ""),
                    str(market.get("question") or ""),
                    str(market.get("tier") or ""),
                    side_u,
                    token_id,
                    round(price, 6),
                    round(shares, 6),
                    round(cost_usd, 4),
                    note[:300],
                ),
            )
            await self.conn.commit()
            return True, new_cash
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def execute_ctf_merge(
        self,
        *,
        condition_id: str,
        now_iso: str | None = None,
    ) -> tuple[float, float, float]:
        """Immediately merge matched YES + NO inventory pairs into $1.00 USDC each (0% fee).

        Returns (merged_shares, merge_pnl_usd, cash_after).
        """
        ts = now_iso or utc_now_iso()
        utc_date = ts[:10]

        await self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur_y = await self.conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? AND condition_id = ? AND side = 'YES' AND status = 'OPEN' LIMIT 1",
                (self.bot_id, condition_id),
            )
            pos_y = await cur_y.fetchone()
            cur_n = await self.conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? AND condition_id = ? AND side = 'NO' AND status = 'OPEN' LIMIT 1",
                (self.bot_id, condition_id),
            )
            pos_n = await cur_n.fetchone()
            if pos_y is None or pos_n is None:
                await self.conn.execute("ROLLBACK;")
                return 0.0, 0.0, 0.0

            y_sh, y_cost = float(pos_y["shares"]), float(pos_y["cost_usd"])
            n_sh, n_cost = float(pos_n["shares"]), float(pos_n["cost_usd"])
            merge_sh = round(min(y_sh, n_sh), 6)
            if merge_sh <= 1e-6:
                await self.conn.execute("ROLLBACK;")
                return 0.0, 0.0, 0.0

            y_avg = (y_cost / y_sh) if y_sh > 0 else 0.0
            n_avg = (n_cost / n_sh) if n_sh > 0 else 0.0
            y_merged_cost = y_cost if abs(merge_sh - y_sh) <= 1e-6 else round(merge_sh * y_avg, 6)
            n_merged_cost = n_cost if abs(merge_sh - n_sh) <= 1e-6 else round(merge_sh * n_avg, 6)
            pair_cost = round(y_merged_cost + n_merged_cost, 6)
            payout = round(merge_sh * 1.0, 6)
            merge_pnl = round(payout - pair_cost, 6)

            # Update/close YES leg
            rem_y_sh = round(max(0.0, y_sh - merge_sh), 6)
            rem_y_cost = round(max(0.0, y_cost - y_merged_cost), 6)
            if rem_y_sh <= 1e-6:
                y_leg_payout = round(payout * (y_merged_cost / pair_cost), 6) if pair_cost > 0 else round(payout / 2.0, 6)
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET status = 'CLOSED', closed_at = ?, close_reason = 'CTF_MERGE',
                           settlement_price = 1.0, payout_usd = ?, realized_pnl_usd = ?
                     WHERE id = ?
                    """,
                    (ts, round(y_leg_payout, 4), round(y_leg_payout - y_merged_cost, 4), int(pos_y["id"])),
                )
                rem_y_sh, rem_y_cost, rem_y_avg = 0.0, 0.0, 0.0
            else:
                rem_y_avg = round(rem_y_cost / rem_y_sh, 6)
                await self.conn.execute(
                    "UPDATE positions SET shares = ?, cost_usd = ?, entry_vwap = ? WHERE id = ?",
                    (rem_y_sh, rem_y_cost, rem_y_avg, int(pos_y["id"])),
                )

            # Update/close NO leg
            rem_n_sh = round(max(0.0, n_sh - merge_sh), 6)
            rem_n_cost = round(max(0.0, n_cost - n_merged_cost), 6)
            if rem_n_sh <= 1e-6:
                n_leg_payout = round(payout - (payout * (y_merged_cost / pair_cost)), 6) if pair_cost > 0 else round(payout / 2.0, 6)
                await self.conn.execute(
                    """
                    UPDATE positions
                       SET status = 'CLOSED', closed_at = ?, close_reason = 'CTF_MERGE',
                           settlement_price = 1.0, payout_usd = ?, realized_pnl_usd = ?
                     WHERE id = ?
                    """,
                    (ts, round(n_leg_payout, 4), round(n_leg_payout - n_merged_cost, 4), int(pos_n["id"])),
                )
                rem_n_sh, rem_n_cost, rem_n_avg = 0.0, 0.0, 0.0
            else:
                rem_n_avg = round(rem_n_cost / rem_n_sh, 6)
                await self.conn.execute(
                    "UPDATE positions SET shares = ?, cost_usd = ?, entry_vwap = ? WHERE id = ?",
                    (rem_n_sh, rem_n_cost, rem_n_avg, int(pos_n["id"])),
                )

            # Sync maker_markets inventory
            await self.conn.execute(
                """
                UPDATE maker_markets
                   SET inv_yes_shares = ?, inv_yes_avg_price = ?, inv_yes_cost_usd = ?,
                       inv_no_shares = ?, inv_no_avg_price = ?, inv_no_cost_usd = ?, updated_at = ?
                 WHERE condition_id = ?
                """,
                (rem_y_sh, rem_y_avg, rem_y_cost, rem_n_sh, rem_n_avg, rem_n_cost, ts, condition_id),
            )

            # Credit USDC proceeds to cash_usd
            cur_st = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,)
            )
            cash = float((await cur_st.fetchone())["cash_usd"])
            new_cash = round(cash + payout, 6)
            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (new_cash, ts, self.bot_id),
            )

            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, condition_id, event_slug, question, tier,
                    side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note
                ) VALUES (?, ?, 'MERGE', ?, ?, ?, ?, 'PAIR', ?, 1.0, ?, ?, 0.0, ?, ?)
                """,
                (
                    self.bot_id,
                    ts,
                    condition_id,
                    str(pos_y["event_slug"] or ""),
                    str(pos_y["question"] or ""),
                    str(pos_y["tier"] or ""),
                    str(pos_y["token_id"] or ""),
                    round(merge_sh, 4),
                    round(payout, 4),
                    round(merge_pnl, 6),
                    f"CTF_MERGE;pairs={merge_sh:.2f};cost=${pair_cost:.4f};payout=${payout:.4f}",
                ),
            )

            await self.conn.execute(
                """
                INSERT INTO maker_daily_rewards (utc_date, merge_pnl_usd, status, updated_at)
                VALUES (?, ?, 'ACCRUING', ?)
                ON CONFLICT(utc_date) DO UPDATE SET
                    merge_pnl_usd = ROUND(merge_pnl_usd + excluded.merge_pnl_usd, 6),
                    updated_at = excluded.updated_at
                """,
                (utc_date, round(merge_pnl, 6), ts),
            )
            await self.conn.commit()
            return merge_sh, merge_pnl, new_cash
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def execute_adverse_unload(
        self,
        *,
        condition_id: str,
        side: str,
        exit_bid_price: float,
        fee_usd: float,
        reason: str,
        now_iso: str | None = None,
    ) -> tuple[float, float, float]:
        """Force-close open inventory at worst current best_bid minus taker fee (`ADVERSE_UNLOAD`).

        Returns (net_proceeds_usd, realized_pnl_usd, cash_after).
        """
        side_u = side.upper()
        ts = now_iso or utc_now_iso()
        utc_date = ts[:10]

        await self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur_p = await self.conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? AND condition_id = ? AND side = ? AND status = 'OPEN' LIMIT 1",
                (self.bot_id, condition_id, side_u),
            )
            pos = await cur_p.fetchone()
            if pos is None:
                await self.conn.execute("ROLLBACK;")
                return 0.0, 0.0, 0.0

            shares = float(pos["shares"])
            cost_usd = float(pos["cost_usd"])
            gross_proceeds = round(shares * max(0.001, exit_bid_price), 6)
            fee = round(max(0.0, fee_usd), 6)
            net_proceeds = round(max(0.0, gross_proceeds - fee), 6)
            realized_pnl = round(net_proceeds - cost_usd, 6)

            await self.conn.execute(
                """
                UPDATE positions
                   SET status = 'CLOSED', closed_at = ?, close_reason = ?,
                       settlement_price = ?, payout_usd = ?, realized_pnl_usd = ?,
                       fee_usd = ROUND(fee_usd + ?, 6)
                 WHERE id = ?
                """,
                (ts, f"ADVERSE_UNLOAD:{reason[:120]}", round(exit_bid_price, 6), round(net_proceeds, 4), round(realized_pnl, 4), fee, int(pos["id"])),
            )

            if side_u == "YES":
                await self.conn.execute(
                    """
                    UPDATE maker_markets
                       SET inv_yes_shares = 0.0, inv_yes_avg_price = 0.0, inv_yes_cost_usd = 0.0, updated_at = ?
                     WHERE condition_id = ?
                    """,
                    (ts, condition_id),
                )
            else:
                await self.conn.execute(
                    """
                    UPDATE maker_markets
                       SET inv_no_shares = 0.0, inv_no_avg_price = 0.0, inv_no_cost_usd = 0.0, updated_at = ?
                     WHERE condition_id = ?
                    """,
                    (ts, condition_id),
                )

            cur_st = await self.conn.execute(
                "SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,)
            )
            cash = float((await cur_st.fetchone())["cash_usd"])
            new_cash = round(cash + net_proceeds, 6)
            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (new_cash, ts, self.bot_id),
            )

            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    bot_id, timestamp, action, condition_id, event_slug, question, tier,
                    side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note
                ) VALUES (?, ?, 'ADVERSE_UNLOAD', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.bot_id,
                    ts,
                    condition_id,
                    str(pos["event_slug"] or ""),
                    str(pos["question"] or ""),
                    str(pos["tier"] or ""),
                    side_u,
                    str(pos["token_id"] or ""),
                    round(exit_bid_price, 6),
                    round(shares, 4),
                    round(net_proceeds, 4),
                    round(fee, 6),
                    round(realized_pnl, 6),
                    f"ADVERSE_UNLOAD;{reason};entry={float(pos['entry_vwap']):.4f};exit_bid={exit_bid_price:.4f};fee=${fee:.4f}",
                ),
            )

            await self.conn.execute(
                """
                INSERT INTO maker_daily_rewards (utc_date, adverse_pnl_usd, status, updated_at)
                VALUES (?, ?, 'ACCRUING', ?)
                ON CONFLICT(utc_date) DO UPDATE SET
                    adverse_pnl_usd = ROUND(adverse_pnl_usd + excluded.adverse_pnl_usd, 6),
                    updated_at = excluded.updated_at
                """,
                (utc_date, round(realized_pnl, 6), ts),
            )
            await self.conn.commit()
            return net_proceeds, realized_pnl, new_cash
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def record_reward_tick(
        self,
        *,
        utc_date: str,
        condition_id: str,
        tier: str,
        status: str,
        midpoint: float,
        q_our: float,
        q_comp: float,
        daily_pool_usd: float,
        reward_usd: float,
        zero_reason: str = "",
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        rew_usd = round(max(0.0, reward_usd), 6)
        rew_cents = round(rew_usd * 100.0, 4)
        is_zero = 1 if rew_usd <= 1e-9 else 0
        is_quoting = 1 if (not is_zero and status in ("QUOTING", "UNLOADING")) else 0

        await self.conn.execute(
            """
            INSERT INTO maker_reward_ticks (
                timestamp, utc_date, condition_id, tier, status, midpoint,
                q_our, q_comp, daily_pool_usd, reward_cents, reward_usd, zero_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, utc_date, condition_id, tier, status, round(midpoint, 6), round(q_our, 6), round(q_comp, 6), round(daily_pool_usd, 2), rew_cents, rew_usd, zero_reason[:160]),
        )
        await self.conn.execute(
            """
            INSERT INTO maker_daily_rewards (
                utc_date, accrued_usd, ticks_total, ticks_quoting, ticks_zero, status, updated_at
            ) VALUES (?, ?, 1, ?, ?, 'ACCRUING', ?)
            ON CONFLICT(utc_date) DO UPDATE SET
                accrued_usd = ROUND(accrued_usd + excluded.accrued_usd, 6),
                ticks_total = ticks_total + 1,
                ticks_quoting = ticks_quoting + excluded.ticks_quoting,
                ticks_zero = ticks_zero + excluded.ticks_zero,
                updated_at = excluded.updated_at
            """,
            (utc_date, rew_usd, is_quoting, is_zero, ts),
        )
        await self.conn.commit()

    async def record_circuit_breaker_hit(
        self,
        *,
        utc_date: str,
        condition_id: str,
        event_slug: str,
        question: str,
        tier: str,
        midpoint: float,
        reason: str,
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO maker_daily_rewards (utc_date, circuit_breaker_hits, status, updated_at)
            VALUES (?, 1, 'ACCRUING', ?)
            ON CONFLICT(utc_date) DO UPDATE SET
                circuit_breaker_hits = circuit_breaker_hits + 1,
                updated_at = excluded.updated_at
            """,
            (utc_date, ts),
        )
        await self.conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, reason, condition_id, event_slug, question, tier, midpoint, est_daily_usd, details
            ) VALUES (?, 'CIRCUIT_BREAKER', ?, ?, ?, ?, ?, 0.0, ?)
            """,
            (ts, condition_id, event_slug, question[:220], tier, round(midpoint, 6), reason[:300]),
        )
        await self.conn.commit()

    async def settle_daily_rewards_for_date(
        self,
        utc_date: str,
        *,
        min_payout_usd: float = 1.00,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Settle UTC day's accrued Liquidity Rewards at 00:00 UTC.

        Strict Polymarket rule:
        - If accrued >= $1.00 -> PAID: credit cash_usd & log REWARD_PAYOUT (realized_pnl += accrued).
        - If 0 < accrued < $1.00 -> BURNED: $0 to cash_usd & log REWARD_BURNED_BELOW_MIN.
        - If accrued == 0 -> ZERO.
        """
        ts = now_iso or utc_now_iso()
        await self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur = await self.conn.execute(
                "SELECT * FROM maker_daily_rewards WHERE utc_date = ?", (utc_date,)
            )
            row = await cur.fetchone()
            if row is None or str(row["status"]) != "ACCRUING":
                await self.conn.execute("ROLLBACK;")
                return {"settled": False, "utc_date": utc_date, "status": str(row["status"]) if row else "MISSING"}

            accrued = round(float(row["accrued_usd"] or 0.0), 6)
            if accrued >= float(min_payout_usd) - 1e-9:
                cur_st = await self.conn.execute(
                    "SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,)
                )
                cash = float((await cur_st.fetchone())["cash_usd"])
                new_cash = round(cash + accrued, 6)
                await self.conn.execute(
                    "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                    (new_cash, ts, self.bot_id),
                )
                await self.conn.execute(
                    """
                    UPDATE maker_daily_rewards
                       SET paid_usd = ?, burned_usd = 0.0, status = 'PAID', settled_at = ?, updated_at = ?
                     WHERE utc_date = ?
                    """,
                    (accrued, ts, ts, utc_date),
                )
                await self.conn.execute(
                    """
                    INSERT INTO trades_log (
                        bot_id, timestamp, action, condition_id, event_slug, question, tier,
                        side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note
                    ) VALUES (?, ?, 'REWARD_PAYOUT', '', ?, ?, 'PORTFOLIO', 'USDC', '', 1.0, ?, ?, 0.0, ?, ?)
                    """,
                    (
                        self.bot_id,
                        ts,
                        f"rewards-{utc_date}",
                        f"Polymarket Liquidity Rewards ({utc_date})",
                        round(accrued, 4),
                        round(accrued, 4),
                        round(accrued, 6),
                        f"TRADE_TYPE=REWARD_PAYOUT;utc_date={utc_date};accrued=${accrued:.4f};threshold=${min_payout_usd:.2f}",
                    ),
                )
                await self.conn.commit()
                return {"settled": True, "utc_date": utc_date, "status": "PAID", "paid_usd": accrued, "burned_usd": 0.0, "cash_after": new_cash}

            if accrued > 1e-9:
                await self.conn.execute(
                    """
                    UPDATE maker_daily_rewards
                       SET paid_usd = 0.0, burned_usd = ?, status = 'BURNED', settled_at = ?, updated_at = ?
                     WHERE utc_date = ?
                    """,
                    (accrued, ts, ts, utc_date),
                )
                await self.conn.execute(
                    """
                    INSERT INTO trades_log (
                        bot_id, timestamp, action, condition_id, event_slug, question, tier,
                        side, token_id, price, shares, size_usd, fee_usd, pnl_usd, note
                    ) VALUES (?, ?, 'REWARD_BURNED_BELOW_MIN', '', ?, ?, 'PORTFOLIO', 'USDC', '', 0.0, 0.0, ?, 0.0, 0.0, ?)
                    """,
                    (
                        self.bot_id,
                        ts,
                        f"rewards-{utc_date}",
                        f"Polymarket Liquidity Rewards ({utc_date}) — burned < ${min_payout_usd:.2f}",
                        round(accrued, 4),
                        f"REWARD_BURNED_BELOW_MIN;utc_date={utc_date};accrued=${accrued:.4f}<${min_payout_usd:.2f}",
                    ),
                )
                await self.conn.commit()
                return {"settled": True, "utc_date": utc_date, "status": "BURNED", "paid_usd": 0.0, "burned_usd": accrued}

            await self.conn.execute(
                """
                UPDATE maker_daily_rewards
                   SET paid_usd = 0.0, burned_usd = 0.0, status = 'ZERO', settled_at = ?, updated_at = ?
                 WHERE utc_date = ?
                """,
                (ts, ts, utc_date),
            )
            await self.conn.commit()
            return {"settled": True, "utc_date": utc_date, "status": "ZERO", "paid_usd": 0.0, "burned_usd": 0.0}
        except Exception:
            await self.conn.execute("ROLLBACK;")
            raise

    async def settle_unsettled_past_days(
        self,
        current_utc_date: str,
        *,
        min_payout_usd: float = 1.00,
        now_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Settle any past UTC days still marked ACCRUING (safe across restarts & midnight rollovers)."""
        cur = await self.conn.execute(
            "SELECT utc_date FROM maker_daily_rewards WHERE status = 'ACCRUING' AND utc_date < ? ORDER BY utc_date ASC",
            (current_utc_date,),
        )
        past_dates = [str(r["utc_date"]) for r in await cur.fetchall()]
        results: list[dict[str, Any]] = []
        for dt_str in past_dates:
            results.append(
                await self.settle_daily_rewards_for_date(
                    dt_str, min_payout_usd=min_payout_usd, now_iso=now_iso
                )
            )
        await self.ensure_daily_reward_row(current_utc_date, now_iso=now_iso)
        return results

    async def check_accounting(self) -> dict[str, Any]:
        """Verify strict accounting invariant:
        `cash_usd + open_inventory_cost == initial_balance_usd + realized_pnl` (tol < $0.01).
        """
        st = await self.get_bot_state()
        init_bal = float(st.get("initial_balance_usd") or 5000.0)
        cash = float(st.get("cash_usd") or 0.0)

        cur_open = await self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS c FROM positions WHERE bot_id = ? AND status = 'OPEN'",
            (self.bot_id,),
        )
        open_cost = float((await cur_open.fetchone())["c"] or 0.0)

        cur_pnl = await self.conn.execute(
            """
            SELECT COALESCE(SUM(pnl_usd), 0.0) AS p
              FROM trades_log
             WHERE bot_id = ?
               AND action IN ('REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD', 'RESOLVE', 'SELL')
               AND pnl_usd IS NOT NULL
            """,
            (self.bot_id,),
        )
        realized_pnl = float((await cur_pnl.fetchone())["p"] or 0.0)

        lhs = round(cash + open_cost, 4)
        rhs = round(init_bal + realized_pnl, 4)
        diff = round(lhs - rhs, 4)
        ok = abs(diff) < 0.01

        return {
            "accounting_ok": ok,
            "initial_balance_usd": round(init_bal, 2),
            "cash_usd": round(cash, 4),
            "open_inventory_cost_usd": round(open_cost, 4),
            "realized_pnl_usd": round(realized_pnl, 4),
            "lhs_equity_usd": lhs,
            "rhs_expected_usd": rhs,
            "diff_usd": diff,
        }
