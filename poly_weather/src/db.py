from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bots_state (
    bot_id TEXT PRIMARY KEY,
    initial_balance_usd REAL NOT NULL,
    cash_usd REAL NOT NULL,
    peak_equity_usd REAL NOT NULL,
    daily_start_equity_usd REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    pause_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    city TEXT NOT NULL,
    station_icao TEXT NOT NULL,
    target_date TEXT NOT NULL,
    horizon_days INTEGER NOT NULL,
    bucket_label TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    shares REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    effective_price REAL NOT NULL,
    model_prob REAL NOT NULL,
    edge_at_entry REAL NOT NULL,
    cost_usd REAL NOT NULL,
    status TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status
    ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_bot_token
    ON positions(bot_id, token_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_bot_event
    ON positions(bot_id, event_slug, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    city TEXT NOT NULL,
    target_date TEXT NOT NULL,
    horizon_days INTEGER NOT NULL,
    bucket_label TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    model_prob REAL,
    market_vwap REAL,
    net_edge REAL,
    ensemble_mean REAL,
    ensemble_std REAL,
    size_usd REAL,
    shares REAL,
    fee_usd REAL,
    pnl_usd REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_bot_action_ts
    ON trades_log(bot_id, action, timestamp);

CREATE TABLE IF NOT EXISTS bot_meta (
    bot_id TEXT NOT NULL,
    meta_key TEXT NOT NULL,
    meta_value TEXT NOT NULL,
    PRIMARY KEY (bot_id, meta_key)
);
"""


class WeatherDB:
    """Async SQLite (WAL mode) storage for paper-mode weather trading."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA_SQL)
        # Forward-compatible execution_status migration (paper | dry_run | live)
        for tbl in ("positions", "trades_log"):
            async with self._conn.execute(f"PRAGMA table_info({tbl});") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            if "execution_status" not in cols:
                await self._conn.execute(
                    f"ALTER TABLE {tbl} ADD COLUMN execution_status TEXT NOT NULL DEFAULT 'paper';"
                )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("WeatherDB is not connected. Call connect() first.")
        return self._conn

    # ------------------------------------------------------------------
    # Bot State & Metadata
    # ------------------------------------------------------------------
    async def init_bot_state(self, bot_id: str, initial_balance_usd: float) -> dict[str, Any]:
        row = await self.get_bot_state(bot_id)
        if row is not None:
            return row
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO bots_state (
                bot_id, initial_balance_usd, cash_usd, peak_equity_usd,
                daily_start_equity_usd, is_active, pause_reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?)
            """,
            (
                bot_id,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                now,
            ),
        )
        await self.conn.commit()
        state = await self.get_bot_state(bot_id)
        assert state is not None
        return state

    async def get_bot_state(self, bot_id: str) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (bot_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row is not None else None

    async def set_bot_active(self, bot_id: str, is_active: bool, pause_reason: str | None = None) -> None:
        await self.conn.execute(
            """
            UPDATE bots_state
               SET is_active = ?, pause_reason = ?, updated_at = ?
             WHERE bot_id = ?
            """,
            (1 if is_active else 0, pause_reason, utc_now_iso(), bot_id),
        )
        await self.conn.commit()

    async def update_equity_watermarks(
        self,
        bot_id: str,
        peak_equity_usd: float | None = None,
        daily_start_equity_usd: float | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if peak_equity_usd is not None:
            fields.append("peak_equity_usd = ?")
            values.append(float(peak_equity_usd))
        if daily_start_equity_usd is not None:
            fields.append("daily_start_equity_usd = ?")
            values.append(float(daily_start_equity_usd))
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(bot_id)
        await self.conn.execute(
            f"UPDATE bots_state SET {', '.join(fields)} WHERE bot_id = ?",
            tuple(values),
        )
        await self.conn.commit()

    async def get_meta(self, bot_id: str, key: str) -> str | None:
        async with self.conn.execute(
            "SELECT meta_value FROM bot_meta WHERE bot_id = ? AND meta_key = ?",
            (bot_id, key),
        ) as cur:
            row = await cur.fetchone()
            return str(row["meta_value"]) if row is not None else None

    async def set_meta(self, bot_id: str, key: str, value: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO bot_meta (bot_id, meta_key, meta_value)
            VALUES (?, ?, ?)
            ON CONFLICT(bot_id, meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (bot_id, key, value),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Positions
    # ------------------------------------------------------------------
    async def get_open_positions(self, bot_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             ORDER BY target_date ASC, city ASC, id ASC
            """,
            (bot_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def has_open_position_for_token(self, bot_id: str, token_id: str) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM positions
             WHERE bot_id = ? AND token_id = ? AND status = 'OPEN'
             LIMIT 1
            """,
            (bot_id, token_id),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def has_open_position_for_condition(self, bot_id: str, condition_id: str) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM positions
             WHERE bot_id = ? AND condition_id = ? AND status = 'OPEN'
             LIMIT 1
            """,
            (bot_id, condition_id),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def get_exposure_summary(self, bot_id: str) -> tuple[float, dict[str, float]]:
        """Return (total_open_cost_usd, {event_slug: event_open_cost_usd})."""
        async with self.conn.execute(
            """
            SELECT event_slug, SUM(cost_usd) AS event_cost
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             GROUP BY event_slug
            """,
            (bot_id,),
        ) as cur:
            rows = await cur.fetchall()
        by_event = {str(r["event_slug"]): float(r["event_cost"] or 0.0) for r in rows}
        return sum(by_event.values()), by_event

    async def get_city_exposure_summary(self, bot_id: str) -> dict[str, float]:
        """Return {city_lower: total_open_cost_usd} across ALL open dates/horizons for each city."""
        async with self.conn.execute(
            """
            SELECT LOWER(TRIM(city)) AS city_key, SUM(cost_usd) AS city_cost
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             GROUP BY LOWER(TRIM(city))
            """,
            (bot_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {str(r["city_key"]): float(r["city_cost"] or 0.0) for r in rows if r["city_key"]}

    async def open_position_and_log_buy(
        self,
        *,
        bot_id: str,
        event_slug: str,
        condition_id: str,
        city: str,
        station_icao: str,
        target_date: str,
        horizon_days: int,
        bucket_label: str,
        side: str,
        token_id: str,
        shares: float,
        entry_vwap: float,
        effective_price: float,
        model_prob: float,
        edge_at_entry: float,
        cost_usd: float,
        fee_usd: float,
        ensemble_mean: float,
        ensemble_std: float,
        note: str = "",
        execution_status: str = "paper",
    ) -> tuple[int, float]:
        """Atomically debit cash, create OPEN position, and insert BUY trade log.

        Returns (position_id, cash_after).
        """
        now = utc_now_iso()
        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) - cost_usd
        if cash_after < -1e-6:
            raise ValueError(f"Insufficient cash: {state['cash_usd']:.2f} < {cost_usd:.2f}")
        cash_after = max(0.0, cash_after)

        cur = await self.conn.execute(
            """
            INSERT INTO positions (
                bot_id, event_slug, condition_id, city, station_icao, target_date,
                horizon_days, bucket_label, side, token_id, shares, entry_vwap,
                effective_price, model_prob, edge_at_entry, cost_usd, status,
                opened_at, closed_at, execution_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, NULL, ?)
            """,
            (
                bot_id,
                event_slug,
                condition_id,
                city,
                station_icao,
                target_date,
                horizon_days,
                bucket_label,
                side,
                token_id,
                shares,
                entry_vwap,
                effective_price,
                model_prob,
                edge_at_entry,
                cost_usd,
                now,
                execution_status,
            ),
        )
        pos_id = int(cur.lastrowid)

        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (cash_after, now, bot_id),
        )

        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, city, target_date, horizon_days,
                bucket_label, side, token_id, model_prob, market_vwap, net_edge,
                ensemble_mean, ensemble_std, size_usd, shares, fee_usd, pnl_usd, note, execution_status
            ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                bot_id,
                now,
                city,
                target_date,
                horizon_days,
                bucket_label,
                side,
                token_id,
                model_prob,
                entry_vwap,
                edge_at_entry,
                ensemble_mean,
                ensemble_std,
                cost_usd,
                shares,
                fee_usd,
                note,
                execution_status,
            ),
        )
        await self.conn.commit()
        return pos_id, cash_after

    async def resolve_position(
        self,
        *,
        bot_id: str,
        position: dict[str, Any],
        settlement_price: float,
        note: str = "",
    ) -> tuple[float, float, float]:
        """Close an OPEN position upon Gamma expiration (0% fee) and log RESOLVE.

        Returns (payout_usd, pnl_usd, cash_after).
        """
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = shares * settlement_price
        pnl_usd = payout_usd - cost_usd

        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) + payout_usd

        await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED', closed_at = ?
             WHERE id = ? AND status = 'OPEN'
            """,
            (now, int(position["id"])),
        )
        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (cash_after, now, bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, city, target_date, horizon_days,
                bucket_label, side, token_id, model_prob, market_vwap, net_edge,
                ensemble_mean, ensemble_std, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, 0.0, ?, ?)
            """,
            (
                bot_id,
                now,
                position["city"],
                position["target_date"],
                int(position["horizon_days"]),
                position["bucket_label"],
                position["side"],
                position["token_id"],
                float(position["model_prob"]),
                settlement_price,
                float(position["edge_at_entry"]),
                payout_usd,
                shares,
                pnl_usd,
                note,
            ),
        )
        await self.conn.commit()
        return payout_usd, pnl_usd, cash_after

    async def log_skip(
        self,
        *,
        bot_id: str,
        action: str,
        city: str,
        target_date: str,
        horizon_days: int,
        bucket_label: str,
        side: str,
        token_id: str,
        model_prob: float | None,
        market_vwap: float | None,
        net_edge: float | None,
        ensemble_mean: float | None,
        ensemble_std: float | None,
        size_usd: float | None,
        note: str,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, city, target_date, horizon_days,
                bucket_label, side, token_id, model_prob, market_vwap, net_edge,
                ensemble_mean, ensemble_std, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, NULL, ?)
            """,
            (
                bot_id,
                utc_now_iso(),
                action,
                city,
                target_date,
                horizon_days,
                bucket_label,
                side,
                token_id,
                model_prob,
                market_vwap,
                net_edge,
                ensemble_mean,
                ensemble_std,
                size_usd,
                note,
            ),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Analytics & Reporting Queries
    # ------------------------------------------------------------------
    async def get_stats(self, bot_id: str) -> dict[str, Any]:
        """Aggregate realized trade stats overall, by city, and by horizon (0d/1d/2d)."""
        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS total_buys,
                AVG(net_edge) AS avg_entry_edge,
                SUM(size_usd) AS total_volume_usd,
                SUM(fee_usd) AS total_fees_usd
              FROM trades_log
             WHERE bot_id = ? AND action = 'BUY'
            """,
            (bot_id,),
        ) as cur:
            buy_row = dict(await cur.fetchone())

        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS total_resolved,
                SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END) AS losses,
                COALESCE(SUM(pnl_usd), 0.0) AS total_pnl_usd,
                AVG(net_edge) AS avg_resolved_edge
              FROM trades_log
             WHERE bot_id = ? AND action = 'RESOLVE'
            """,
            (bot_id,),
        ) as cur:
            res_row = dict(await cur.fetchone())

        async with self.conn.execute(
            """
            SELECT
                city,
                COUNT(*) AS trades,
                SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                COALESCE(SUM(pnl_usd), 0.0) AS pnl_usd,
                AVG(net_edge) AS avg_edge
              FROM trades_log
             WHERE bot_id = ? AND action = 'RESOLVE'
             GROUP BY city
             ORDER BY pnl_usd DESC, trades DESC
            """,
            (bot_id,),
        ) as cur:
            by_city = [dict(r) for r in await cur.fetchall()]

        async with self.conn.execute(
            """
            SELECT
                horizon_days,
                COUNT(*) AS trades,
                SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                COALESCE(SUM(pnl_usd), 0.0) AS pnl_usd,
                AVG(net_edge) AS avg_edge
              FROM trades_log
             WHERE bot_id = ? AND action = 'RESOLVE'
             GROUP BY horizon_days
             ORDER BY horizon_days ASC
            """,
            (bot_id,),
        ) as cur:
            by_horizon = [dict(r) for r in await cur.fetchall()]

        return {
            "total_buys": int(buy_row["total_buys"] or 0),
            "avg_entry_edge": float(buy_row["avg_entry_edge"] or 0.0),
            "total_volume_usd": float(buy_row["total_volume_usd"] or 0.0),
            "total_fees_usd": float(buy_row["total_fees_usd"] or 0.0),
            "total_resolved": int(res_row["total_resolved"] or 0),
            "wins": int(res_row["wins"] or 0),
            "losses": int(res_row["losses"] or 0),
            "total_pnl_usd": float(res_row["total_pnl_usd"] or 0.0),
            "avg_resolved_edge": float(res_row["avg_resolved_edge"] or 0.0),
            "by_city": by_city,
            "by_horizon": by_horizon,
        }

    async def get_activity_since(self, bot_id: str, since_utc_iso: str) -> dict[str, Any]:
        """Count BUY and RESOLVE events since a given UTC ISO timestamp (for daily summary)."""
        async with self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                SUM(CASE WHEN action = 'RESOLVE' THEN 1 ELSE 0 END) AS resolves,
                SUM(CASE WHEN action = 'RESOLVE' AND pnl_usd > 0 THEN 1 ELSE 0 END) AS resolve_wins,
                COALESCE(SUM(CASE WHEN action = 'RESOLVE' THEN pnl_usd ELSE 0.0 END), 0.0) AS resolved_pnl_usd
              FROM trades_log
             WHERE bot_id = ? AND timestamp >= ?
            """,
            (bot_id, since_utc_iso),
        ) as cur:
            row = dict(await cur.fetchone())
        return {
            "buys": int(row["buys"] or 0),
            "resolves": int(row["resolves"] or 0),
            "resolve_wins": int(row["resolve_wins"] or 0),
            "resolved_pnl_usd": float(row["resolved_pnl_usd"] or 0.0),
        }
