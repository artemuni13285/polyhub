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
    question TEXT NOT NULL,
    asset TEXT NOT NULL,
    market_type TEXT NOT NULL,
    strike_low REAL NOT NULL,
    strike_high REAL,
    strike_label TEXT NOT NULL,
    end_date TEXT NOT NULL,
    spot_at_entry REAL NOT NULL,
    forward_at_entry REAL NOT NULL,
    iv_at_entry REAL NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    shares REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    effective_price REAL NOT NULL,
    model_prob REAL NOT NULL,
    edge_at_entry REAL NOT NULL,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    exit_price REAL,
    payout_usd REAL,
    pnl_usd REAL,
    status TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status
    ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_bot_cond
    ON positions(bot_id, condition_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_bot_asset
    ON positions(bot_id, asset, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT,
    question TEXT,
    asset TEXT,
    market_type TEXT,
    strike_label TEXT,
    end_date TEXT,
    side TEXT,
    token_id TEXT,
    spot_price REAL,
    iv_used REAL,
    model_prob REAL,
    market_vwap REAL,
    net_edge REAL,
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


class CryptoDB:
    """Async WAL-SQLite storage for paper-mode crypto options trading with strict accounting checks."""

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
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("CryptoDB is not connected. Call connect() first.")
        return self._conn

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

    async def get_open_positions(self, bot_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             ORDER BY end_date ASC, asset ASC, id ASC
            """,
            (bot_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def has_open_position_for_condition(self, bot_id: str, condition_id: str) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM positions
             WHERE bot_id = ? AND LOWER(condition_id) = LOWER(?) AND status = 'OPEN'
             LIMIT 1
            """,
            (bot_id, condition_id),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def get_exposure_summary(self, bot_id: str) -> tuple[float, dict[str, float]]:
        """Return (total_open_cost_usd, {asset: asset_open_cost_usd})."""
        async with self.conn.execute(
            """
            SELECT UPPER(asset) AS asset, SUM(cost_usd) AS asset_cost
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             GROUP BY UPPER(asset)
            """,
            (bot_id,),
        ) as cur:
            rows = await cur.fetchall()
        by_asset = {str(r["asset"]): float(r["asset_cost"] or 0.0) for r in rows}
        return sum(by_asset.values()), by_asset

    async def open_position_and_log_buy(
        self,
        *,
        bot_id: str,
        event_slug: str,
        condition_id: str,
        question: str,
        asset: str,
        market_type: str,
        strike_low: float,
        strike_high: float | None,
        strike_label: str,
        end_date: str,
        spot_at_entry: float,
        forward_at_entry: float,
        iv_at_entry: float,
        side: str,
        token_id: str,
        shares: float,
        entry_vwap: float,
        effective_price: float,
        model_prob: float,
        edge_at_entry: float,
        cost_usd: float,
        fee_usd: float,
        note: str = "",
    ) -> tuple[int, float]:
        now = utc_now_iso()
        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")

        if await self.has_open_position_for_condition(bot_id, condition_id):
            raise ValueError(f"Open position already exists for condition_id={condition_id}")

        cash_after = float(state["cash_usd"]) - float(cost_usd)
        if cash_after < -1e-6:
            raise ValueError(f"Insufficient cash: {state['cash_usd']:.2f} < {cost_usd:.2f}")
        cash_after = max(0.0, cash_after)

        cur = await self.conn.execute(
            """
            INSERT INTO positions (
                bot_id, event_slug, condition_id, question, asset, market_type,
                strike_low, strike_high, strike_label, end_date,
                spot_at_entry, forward_at_entry, iv_at_entry,
                side, token_id, shares, entry_vwap, effective_price,
                model_prob, edge_at_entry, cost_usd, fee_usd,
                exit_price, payout_usd, pnl_usd, status, opened_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 'OPEN', ?, NULL)
            """,
            (
                bot_id,
                event_slug,
                condition_id,
                question,
                asset.upper(),
                market_type,
                float(strike_low),
                float(strike_high) if strike_high is not None else None,
                strike_label,
                end_date,
                float(spot_at_entry),
                float(forward_at_entry),
                float(iv_at_entry),
                side.upper(),
                token_id,
                float(shares),
                float(entry_vwap),
                float(effective_price),
                float(model_prob),
                float(edge_at_entry),
                float(cost_usd),
                float(fee_usd),
                now,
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
                bot_id, timestamp, action, condition_id, question, asset, market_type,
                strike_label, end_date, side, token_id, spot_price, iv_used,
                model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                bot_id,
                now,
                condition_id,
                question,
                asset.upper(),
                market_type,
                strike_label,
                end_date,
                side.upper(),
                token_id,
                float(spot_at_entry),
                float(iv_at_entry),
                float(model_prob),
                float(entry_vwap),
                float(edge_at_entry),
                float(cost_usd),
                float(shares),
                float(fee_usd),
                note,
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
        """Settle an OPEN position upon expiration (0% settlement fee) and log RESOLVE."""
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = shares * float(settlement_price)
        pnl_usd = payout_usd - cost_usd

        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) + payout_usd

        cur = await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED',
                   exit_price = ?,
                   payout_usd = ?,
                   pnl_usd = ?,
                   closed_at = ?
             WHERE id = ? AND status = 'OPEN'
            """,
            (float(settlement_price), payout_usd, pnl_usd, now, int(position["id"])),
        )
        if cur.rowcount == 0:
            raise ValueError(f"Position #{position['id']} is not OPEN")

        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (cash_after, now, bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, asset, market_type,
                strike_label, end_date, side, token_id, spot_price, iv_used,
                model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
            """,
            (
                bot_id,
                now,
                position["condition_id"],
                position["question"],
                position["asset"],
                position["market_type"],
                position["strike_label"],
                position["end_date"],
                position["side"],
                position["token_id"],
                float(position["spot_at_entry"]),
                float(position["iv_at_entry"]),
                float(position["model_prob"]),
                float(settlement_price),
                float(position["edge_at_entry"]),
                payout_usd,
                shares,
                pnl_usd,
                note,
            ),
        )
        await self.conn.commit()
        return payout_usd, pnl_usd, cash_after

    async def close_position_take_profit(
        self,
        *,
        bot_id: str,
        position: dict[str, Any],
        exit_vwap: float,
        net_payout_usd: float,
        fee_usd: float,
        note: str = "",
    ) -> tuple[float, float, float]:
        """Close an OPEN position early via live CLOB bid Take-Profit and log TAKE_PROFIT.

        Preserves strict double-entry accounting:
          - positions.cost_usd stays untouched (matches BUY.size_usd)
          - cash_usd += net_payout_usd
          - pnl_usd = net_payout_usd - cost_usd
        """
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = max(0.0, float(net_payout_usd))
        pnl_usd = payout_usd - cost_usd

        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) + payout_usd

        cur = await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED',
                   exit_price = ?,
                   payout_usd = ?,
                   pnl_usd = ?,
                   closed_at = ?
             WHERE id = ? AND status = 'OPEN'
            """,
            (float(exit_vwap), payout_usd, pnl_usd, now, int(position["id"])),
        )
        if cur.rowcount == 0:
            raise ValueError(f"Position #{position['id']} is not OPEN")

        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (cash_after, now, bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, asset, market_type,
                strike_label, end_date, side, token_id, spot_price, iv_used,
                model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'TAKE_PROFIT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bot_id,
                now,
                position["condition_id"],
                position["question"],
                position["asset"],
                position["market_type"],
                position["strike_label"],
                position["end_date"],
                position["side"],
                position["token_id"],
                float(position["spot_at_entry"]),
                float(position["iv_at_entry"]),
                float(position["model_prob"]),
                float(exit_vwap),
                float(position["edge_at_entry"]),
                payout_usd,
                shares,
                float(fee_usd),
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
        condition_id: str = "",
        question: str = "",
        asset: str = "",
        market_type: str = "",
        strike_label: str = "",
        end_date: str = "",
        side: str = "",
        token_id: str = "",
        spot_price: float | None = None,
        iv_used: float | None = None,
        model_prob: float | None = None,
        market_vwap: float | None = None,
        net_edge: float | None = None,
        size_usd: float | None = None,
        note: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, asset, market_type,
                strike_label, end_date, side, token_id, spot_price, iv_used,
                model_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, NULL, ?)
            """,
            (
                bot_id,
                utc_now_iso(),
                action,
                condition_id,
                question,
                asset,
                market_type,
                strike_label,
                end_date,
                side,
                token_id,
                spot_price,
                iv_used,
                model_prob,
                market_vwap,
                net_edge,
                size_usd,
                note,
            ),
        )
        await self.conn.commit()

    async def check_accounting(self, bot_id: str, tolerance_usd: float = 0.02) -> dict[str, Any]:
        """Verify strict double-entry paper-trading invariant.

        Invariant:
          initial_balance_usd + sum(RESOLVE.pnl_usd) == cash_usd + sum(OPEN positions.cost_usd)
          AND sum(BUY.size_usd) == sum(ALL positions.cost_usd)
          AND cash_usd >= -1e-6
        """
        state = await self.get_bot_state(bot_id)
        if state is None:
            return {"accounting_ok": False, "error": "missing_bot_state"}

        init_bal = float(state["initial_balance_usd"])
        cash_usd = float(state["cash_usd"])

        async with self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS open_cost FROM positions WHERE bot_id = ? AND status = 'OPEN'",
            (bot_id,),
        ) as cur:
            open_cost = float((await cur.fetchone())["open_cost"])

        async with self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS all_cost FROM positions WHERE bot_id = ?",
            (bot_id,),
        ) as cur:
            all_pos_cost = float((await cur.fetchone())["all_cost"])

        async with self.conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN action = 'BUY' THEN size_usd ELSE 0.0 END), 0.0) AS buy_sum,
                COALESCE(SUM(CASE WHEN action IN ('RESOLVE', 'TAKE_PROFIT', 'SELL') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl
              FROM trades_log
             WHERE bot_id = ?
            """,
            (bot_id,),
        ) as cur:
            trow = await cur.fetchone()
            buy_sum = float(trow["buy_sum"])
            realized_pnl = float(trow["realized_pnl"])

        expected_equity = init_bal + realized_pnl
        actual_equity = cash_usd + open_cost
        equity_diff = abs(expected_equity - actual_equity)
        buy_diff = abs(buy_sum - all_pos_cost)

        accounting_ok = (
            cash_usd >= -1e-6
            and equity_diff <= tolerance_usd
            and buy_diff <= tolerance_usd
        )
        return {
            "accounting_ok": accounting_ok,
            "initial_balance_usd": round(init_bal, 4),
            "cash_usd": round(cash_usd, 4),
            "open_cost_usd": round(open_cost, 4),
            "realized_pnl_usd": round(realized_pnl, 4),
            "expected_equity_usd": round(expected_equity, 4),
            "actual_equity_usd": round(actual_equity, 4),
            "equity_diff_usd": round(equity_diff, 6),
            "buy_diff_usd": round(buy_diff, 6),
        }
