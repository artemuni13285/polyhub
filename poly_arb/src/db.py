"""Async WAL-SQLite storage for sim_poly_arb with atomic multi-leg groups, Vertex pair cache, and accounting_ok."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import aiosqlite

from .orderbook import BundleQuote, LegSellWalk


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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

CREATE TABLE IF NOT EXISTS bot_meta (
    bot_id TEXT NOT NULL,
    meta_key TEXT NOT NULL,
    meta_value TEXT NOT NULL,
    PRIMARY KEY (bot_id, meta_key)
);

CREATE TABLE IF NOT EXISTS arb_pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_key TEXT NOT NULL UNIQUE,
    condition_id_a TEXT NOT NULL,
    condition_id_b TEXT NOT NULL,
    question_a TEXT NOT NULL,
    question_b TEXT NOT NULL,
    event_slug_a TEXT NOT NULL,
    event_slug_b TEXT NOT NULL,
    yes_token_a TEXT NOT NULL,
    no_token_a TEXT NOT NULL,
    yes_token_b TEXT NOT NULL,
    no_token_b TEXT NOT NULL,
    end_date_a TEXT,
    end_date_b TEXT,
    fee_rate_a REAL NOT NULL DEFAULT 0.01,
    fee_exp_a REAL NOT NULL DEFAULT 1.0,
    fee_rate_b REAL NOT NULL DEFAULT 0.01,
    fee_exp_b REAL NOT NULL DEFAULT 1.0,
    relation_type TEXT NOT NULL,
    strict_entailment INTEGER NOT NULL DEFAULT 0,
    same_oracle INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    verified_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_arb_pairs_valid
    ON arb_pairs(strict_entailment, active, confidence);

CREATE TABLE IF NOT EXISTS arb_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    arb_group_id TEXT NOT NULL UNIQUE,
    arb_group_key TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    strategy_kind TEXT NOT NULL,
    title TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    legs_count INTEGER NOT NULL,
    shares_per_leg REAL NOT NULL,
    cost_per_set REAL NOT NULL,
    fee_per_set REAL NOT NULL,
    guaranteed_min_payout_per_set REAL NOT NULL DEFAULT 1.0,
    max_payout_per_set REAL NOT NULL DEFAULT 1.0,
    expected_min_edge REAL NOT NULL,
    apy_pct REAL NOT NULL DEFAULT 0.0,
    days_to_expiry REAL NOT NULL DEFAULT 0.0,
    total_cost_usd REAL NOT NULL,
    total_fee_usd REAL NOT NULL,
    total_payout_usd REAL,
    total_pnl_usd REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    pair_id INTEGER,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_arb_groups_bot_status
    ON arb_groups(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_arb_groups_key_status
    ON arb_groups(bot_id, arb_group_key, status);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    arb_group_id TEXT NOT NULL,
    arb_group_key TEXT NOT NULL,
    strategy_kind TEXT NOT NULL,
    leg_index INTEGER NOT NULL DEFAULT 0,
    legs_total INTEGER NOT NULL DEFAULT 2,
    event_slug TEXT NOT NULL,
    event_title TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    question TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    end_date TEXT NOT NULL,
    shares REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    effective_price REAL NOT NULL,
    fee_rate REAL NOT NULL DEFAULT 0.01,
    fee_exponent REAL NOT NULL DEFAULT 1.0,
    model_prob REAL NOT NULL DEFAULT 0.0,
    edge_at_entry REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    exit_price REAL,
    payout_usd REAL,
    pnl_usd REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status
    ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_group
    ON positions(arb_group_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_cond
    ON positions(bot_id, condition_id, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    arb_group_id TEXT,
    strategy_kind TEXT,
    condition_id TEXT,
    question TEXT,
    side TEXT,
    token_id TEXT,
    end_date TEXT,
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

CREATE TABLE IF NOT EXISTS skipped_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    reason TEXT NOT NULL,
    strategy_kind TEXT NOT NULL,
    arb_group_key TEXT NOT NULL,
    title TEXT NOT NULL,
    cost_per_set REAL,
    net_edge REAL,
    min_depth_usd REAL,
    days_to_expiry REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_skips_bot_reason_ts
    ON skipped_signals(bot_id, reason, timestamp);
"""


def canonical_pair_key(condition_id_a: str, condition_id_b: str) -> str:
    a = str(condition_id_a or "").strip().lower()
    b = str(condition_id_b or "").strip().lower()
    return f"{a}|{b}" if a <= b else f"{b}|{a}"


class ArbDB:
    """Async WAL-SQLite storage for sim_poly_arb with strict double-entry paper accounting."""

    def __init__(self, db_path: str | Path, bot_id: str = "poly_arb") -> None:
        self.db_path = Path(db_path)
        self.bot_id = bot_id
        self._conn: aiosqlite.Connection | None = None

    def _enforce_permissions(self) -> None:
        if os.name == "nt":
            return
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path if not suffix else self.db_path.with_name(self.db_path.name + suffix)
            try:
                if p.exists():
                    os.chmod(p, 0o600)
            except OSError:
                pass

    async def connect(self, initial_balance_usd: float = 2000.0) -> dict[str, Any]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=5.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()
        state = await self.init_bot_state(self.bot_id, initial_balance_usd)
        self._enforce_permissions()
        return state

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("ArbDB is not connected. Call connect() first.")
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
                float(initial_balance_usd),
                float(initial_balance_usd),
                float(initial_balance_usd),
                float(initial_balance_usd),
                now,
            ),
        )
        await self.conn.commit()
        state = await self.get_bot_state(bot_id)
        assert state is not None
        return state

    async def get_bot_state(self, bot_id: str | None = None) -> dict[str, Any] | None:
        bid = bot_id or self.bot_id
        async with self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (bid,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row is not None else None

    async def set_bot_active(self, is_active: bool, pause_reason: str | None = None) -> None:
        await self.conn.execute(
            "UPDATE bots_state SET is_active = ?, pause_reason = ?, updated_at = ? WHERE bot_id = ?",
            (1 if is_active else 0, pause_reason, utc_now_iso(), self.bot_id),
        )
        await self.conn.commit()

    async def update_equity_watermarks(
        self,
        *,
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
        values.append(self.bot_id)
        await self.conn.execute(f"UPDATE bots_state SET {', '.join(fields)} WHERE bot_id = ?", tuple(values))
        await self.conn.commit()

    async def get_meta(self, key: str) -> str | None:
        async with self.conn.execute(
            "SELECT meta_value FROM bot_meta WHERE bot_id = ? AND meta_key = ?",
            (self.bot_id, key),
        ) as cur:
            row = await cur.fetchone()
            return str(row["meta_value"]) if row is not None else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO bot_meta (bot_id, meta_key, meta_value)
            VALUES (?, ?, ?)
            ON CONFLICT(bot_id, meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (self.bot_id, key, str(value)),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Vertex AI Logical Pairs Cache (`arb_pairs`)
    # ------------------------------------------------------------------

    async def get_cached_pair_keys(self) -> set[str]:
        async with self.conn.execute("SELECT pair_key FROM arb_pairs") as cur:
            return {str(r["pair_key"]) for r in await cur.fetchall()}

    async def get_pair_by_key(self, pair_key: str) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM arb_pairs WHERE pair_key = ?", (pair_key,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row is not None else None

    async def save_verified_pair(
        self,
        *,
        pair_key: str,
        condition_id_a: str,
        condition_id_b: str,
        question_a: str,
        question_b: str,
        event_slug_a: str,
        event_slug_b: str,
        yes_token_a: str,
        no_token_a: str,
        yes_token_b: str,
        no_token_b: str,
        end_date_a: str | None,
        end_date_b: str | None,
        fee_rate_a: float,
        fee_exp_a: float,
        fee_rate_b: float,
        fee_exp_b: float,
        relation_type: str,
        strict_entailment: bool,
        same_oracle: bool,
        confidence: float,
        reason: str,
        model_name: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> int:
        now = utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO arb_pairs (
                pair_key, condition_id_a, condition_id_b, question_a, question_b,
                event_slug_a, event_slug_b, yes_token_a, no_token_a, yes_token_b, no_token_b,
                end_date_a, end_date_b, fee_rate_a, fee_exp_a, fee_rate_b, fee_exp_b,
                relation_type, strict_entailment, same_oracle, confidence, reason,
                model_name, tokens_in, tokens_out, verified_at, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(pair_key) DO UPDATE SET
                fee_rate_a = excluded.fee_rate_a,
                fee_exp_a = excluded.fee_exp_a,
                fee_rate_b = excluded.fee_rate_b,
                fee_exp_b = excluded.fee_exp_b,
                end_date_a = excluded.end_date_a,
                end_date_b = excluded.end_date_b,
                active = 1
            """,
            (
                pair_key,
                condition_id_a,
                condition_id_b,
                question_a,
                question_b,
                event_slug_a,
                event_slug_b,
                yes_token_a,
                no_token_a,
                yes_token_b,
                no_token_b,
                end_date_a,
                end_date_b,
                float(fee_rate_a),
                float(fee_exp_a),
                float(fee_rate_b),
                float(fee_exp_b),
                str(relation_type).upper(),
                1 if strict_entailment else 0,
                1 if same_oracle else 0,
                float(confidence),
                str(reason)[:500],
                str(model_name),
                int(tokens_in),
                int(tokens_out),
                now,
            ),
        )
        await self.conn.commit()
        row = await self.get_pair_by_key(pair_key)
        return int(row["id"]) if row else int(cur.lastrowid or 0)

    async def get_confirmed_active_pairs(self, min_confidence: float = 0.95) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM arb_pairs
             WHERE strict_entailment = 1
               AND same_oracle = 1
               AND confidence >= ?
               AND active = 1
               AND relation_type IN ('IMPLICATION_A_TO_B', 'IMPLICATION_B_TO_A', 'MUTEX')
             ORDER BY confidence DESC, id DESC
            """,
            (float(min_confidence),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def deactivate_pair(self, pair_id: int) -> None:
        await self.conn.execute("UPDATE arb_pairs SET active = 0 WHERE id = ?", (int(pair_id),))
        await self.conn.commit()

    async def get_pairs_stats(self) -> dict[str, int]:
        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN strict_entailment = 1 AND same_oracle = 1 AND confidence >= 0.95 AND active = 1 THEN 1 ELSE 0 END) AS confirmed_active,
                SUM(CASE WHEN strict_entailment = 1 AND same_oracle = 1 AND confidence >= 0.95 THEN 1 ELSE 0 END) AS confirmed_total,
                SUM(CASE WHEN strict_entailment = 0 OR same_oracle = 0 OR confidence < 0.95 THEN 1 ELSE 0 END) AS rejected_total
              FROM arb_pairs
            """
        ) as cur:
            row = await cur.fetchone()
            return {
                "total": int(row["total"] or 0),
                "confirmed_active": int(row["confirmed_active"] or 0),
                "confirmed_total": int(row["confirmed_total"] or 0),
                "rejected_total": int(row["rejected_total"] or 0),
            }

    # ------------------------------------------------------------------
    # Exposure, Dedup & Atomic Bundle Execution
    # ------------------------------------------------------------------

    async def has_open_group_key(self, arb_group_key: str) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM arb_groups
             WHERE bot_id = ? AND arb_group_key = ? AND status = 'OPEN'
             LIMIT 1
            """,
            (self.bot_id, arb_group_key),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def get_exposure_summary(self) -> tuple[float, dict[str, float]]:
        """Return `(total_open_cost_usd, {event_slug: open_cost_usd})`."""
        async with self.conn.execute(
            """
            SELECT event_slug, COALESCE(SUM(cost_usd), 0.0) AS cost
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             GROUP BY event_slug
            """,
            (self.bot_id,),
        ) as cur:
            rows = await cur.fetchall()
        by_event = {str(r["event_slug"]): float(r["cost"] or 0.0) for r in rows}
        return sum(by_event.values()), by_event

    async def get_open_positions(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? AND status = 'OPEN' ORDER BY end_date ASC, id ASC",
            (self.bot_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_open_groups(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM arb_groups WHERE bot_id = ? AND status = 'OPEN' ORDER BY opened_at ASC, id ASC",
            (self.bot_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_positions_for_group(self, arb_group_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? AND arb_group_id = ? ORDER BY leg_index ASC, id ASC",
            (self.bot_id, arb_group_id),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def open_arb_bundle_atomic(
        self,
        *,
        strategy_kind: str,
        arb_group_key: str,
        title: str,
        event_slug: str,
        quote: BundleQuote,
        max_payout_per_set: float = 1.0,
        pair_id: int | None = None,
        note: str = "",
    ) -> tuple[str, list[int], float]:
        """Atomically open ALL legs of an arbitrage bundle in one SQLite transaction."""
        if not quote.ok or not quote.legs:
            raise ValueError("Cannot open non-ok or empty BundleQuote")

        state = await self.get_bot_state()
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {self.bot_id}")

        if await self.has_open_group_key(arb_group_key):
            raise ValueError(f"Duplicate open arb_group_key={arb_group_key}")

        # Exact sum of per-leg costs guarantees 0 rounding drift in accounting
        leg_costs = [round(w.cost_usd, 4) for _, w in quote.legs]
        leg_fees = [round(w.fee_usd, 4) for _, w in quote.legs]
        total_cost = round(sum(leg_costs), 4)
        total_fee = round(sum(leg_fees), 4)

        cash_before = float(state["cash_usd"])
        cash_after = cash_before - total_cost
        if cash_after < -1e-6:
            raise ValueError(f"Insufficient cash: {cash_before:.2f} < {total_cost:.2f}")
        cash_after = max(0.0, round(cash_after, 6))

        now = utc_now_iso()
        arb_group_id = f"arb_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
        legs_total = len(quote.legs)
        pos_ids: list[int] = []

        try:
            await self.conn.execute(
                """
                INSERT INTO arb_groups (
                    arb_group_id, arb_group_key, bot_id, strategy_kind, title, event_slug,
                    legs_count, shares_per_leg, cost_per_set, fee_per_set,
                    guaranteed_min_payout_per_set, max_payout_per_set, expected_min_edge,
                    apy_pct, days_to_expiry, total_cost_usd, total_fee_usd,
                    status, pair_id, opened_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
                """,
                (
                    arb_group_id,
                    arb_group_key,
                    self.bot_id,
                    strategy_kind,
                    title,
                    event_slug,
                    legs_total,
                    float(quote.shares),
                    float(quote.cost_per_set),
                    float(quote.fee_per_set),
                    float(max_payout_per_set),
                    float(quote.net_edge),
                    float(quote.apy_pct),
                    float(quote.days_to_expiry),
                    total_cost,
                    total_fee,
                    pair_id,
                    now,
                    note,
                ),
            )

            for idx, (leg, walk) in enumerate(quote.legs):
                leg_cost = leg_costs[idx]
                leg_fee = leg_fees[idx]
                cur = await self.conn.execute(
                    """
                    INSERT INTO positions (
                        bot_id, arb_group_id, arb_group_key, strategy_kind, leg_index, legs_total,
                        event_slug, event_title, condition_id, question, outcome, side, token_id,
                        end_date, shares, entry_vwap, effective_price, fee_rate, fee_exponent,
                        model_prob, edge_at_entry, cost_usd, fee_usd,
                        exit_price, payout_usd, pnl_usd, status, opened_at, closed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 'OPEN', ?, NULL)
                    """,
                    (
                        self.bot_id,
                        arb_group_id,
                        arb_group_key,
                        strategy_kind,
                        idx,
                        legs_total,
                        leg.event_slug or event_slug,
                        leg.event_title or title,
                        leg.condition_id,
                        leg.question,
                        leg.outcome or leg.side,
                        leg.side.upper(),
                        leg.token_id,
                        leg.end_date,
                        float(walk.shares),
                        float(walk.vwap or 0.0),
                        float(walk.effective_price or 0.0),
                        float(leg.fee_rate),
                        float(leg.fee_exponent),
                        float(walk.vwap or 0.0),
                        float(quote.net_edge),
                        leg_cost,
                        leg_fee,
                        now,
                    ),
                )
                pos_ids.append(int(cur.lastrowid))

                leg_note = (
                    f"group={arb_group_id};kind={strategy_kind};leg={idx + 1}/{legs_total};"
                    f"set_cost={quote.cost_per_set:.4f};edge={quote.net_edge * 100:.2f}%;apy={quote.apy_pct:.1f}%"
                )
                if note:
                    leg_note = f"{leg_note};{note}"

                await self.conn.execute(
                    """
                    INSERT INTO trades_log (
                        bot_id, timestamp, action, arb_group_id, strategy_kind,
                        condition_id, question, side, token_id, end_date,
                        market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
                    ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        self.bot_id,
                        now,
                        arb_group_id,
                        strategy_kind,
                        leg.condition_id,
                        leg.question,
                        leg.side.upper(),
                        leg.token_id,
                        leg.end_date,
                        float(walk.vwap or 0.0),
                        float(quote.net_edge),
                        leg_cost,
                        float(walk.shares),
                        leg_fee,
                        leg_note,
                    ),
                )

            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (cash_after, now, self.bot_id),
            )
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise

        self._enforce_permissions()
        return arb_group_id, pos_ids, cash_after

    async def resolve_position(
        self,
        *,
        position: dict[str, Any],
        settlement_price: float,
        note: str = "",
    ) -> tuple[float, float, float]:
        """Settle a single OPEN leg on market resolution (0% settlement fee) and update group if all legs closed."""
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = round(shares * float(settlement_price), 4)
        pnl_usd = round(payout_usd - cost_usd, 4)

        state = await self.get_bot_state()
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {self.bot_id}")
        cash_after = round(float(state["cash_usd"]) + payout_usd, 6)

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
            (cash_after, now, self.bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, arb_group_id, strategy_kind,
                condition_id, question, side, token_id, end_date,
                market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
            """,
            (
                self.bot_id,
                now,
                position["arb_group_id"],
                position["strategy_kind"],
                position["condition_id"],
                position["question"],
                position["side"],
                position["token_id"],
                position["end_date"],
                float(settlement_price),
                float(position["edge_at_entry"]),
                payout_usd,
                shares,
                pnl_usd,
                note,
            ),
        )

        # Check if all legs of this arb_group are now closed
        gid = str(position["arb_group_id"])
        async with self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_cnt,
                COALESCE(SUM(payout_usd), 0.0) AS tot_payout,
                COALESCE(SUM(pnl_usd), 0.0) AS tot_pnl
              FROM positions
             WHERE bot_id = ? AND arb_group_id = ?
            """,
            (self.bot_id, gid),
        ) as gcur:
            grow = await gcur.fetchone()
            if grow is not None and int(grow["open_cnt"] or 0) == 0:
                await self.conn.execute(
                    """
                    UPDATE arb_groups
                       SET status = 'CLOSED_RESOLVED',
                           total_payout_usd = ?,
                           total_pnl_usd = ?,
                           closed_at = ?
                     WHERE arb_group_id = ? AND status = 'OPEN'
                    """,
                    (round(float(grow["tot_payout"]), 4), round(float(grow["tot_pnl"]), 4), now, gid),
                )

        await self.conn.commit()
        return payout_usd, pnl_usd, cash_after

    async def close_group_early_exit(
        self,
        *,
        arb_group_id: str,
        leg_sells: Sequence[tuple[dict[str, Any], LegSellWalk]],
        note: str = "",
    ) -> tuple[float, float, float]:
        """Atomically close ALL open legs of an arb_group via `ARB_EARLY_EXIT`."""
        if not leg_sells:
            raise ValueError("Empty leg_sells")

        state = await self.get_bot_state()
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {self.bot_id}")

        now = utc_now_iso()
        total_payout = 0.0
        total_pnl = 0.0

        try:
            for pos, sell in leg_sells:
                if not sell.ok:
                    raise ValueError(f"Cannot early-exit leg #{pos['id']}: {sell.reason}")
                cost_usd = float(pos["cost_usd"])
                gross_usd = round(sell.gross_usd, 4)
                fee_usd = round(sell.fee_usd, 4)
                net_payout = round(max(0.0, gross_usd - fee_usd), 4)
                pnl_usd = round(net_payout - cost_usd, 4)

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
                    (float(sell.vwap or 0.0), net_payout, pnl_usd, now, int(pos["id"])),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"Position #{pos['id']} is not OPEN")

                await self.conn.execute(
                    """
                    INSERT INTO trades_log (
                        bot_id, timestamp, action, arb_group_id, strategy_kind,
                        condition_id, question, side, token_id, end_date,
                        market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
                    ) VALUES (?, ?, 'ARB_EARLY_EXIT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.bot_id,
                        now,
                        arb_group_id,
                        pos["strategy_kind"],
                        pos["condition_id"],
                        pos["question"],
                        pos["side"],
                        pos["token_id"],
                        pos["end_date"],
                        float(sell.vwap or 0.0),
                        float(pos["edge_at_entry"]),
                        gross_usd,
                        float(pos["shares"]),
                        fee_usd,
                        pnl_usd,
                        note or f"ARB_EARLY_EXIT;group={arb_group_id}",
                    ),
                )
                total_payout += net_payout
                total_pnl += pnl_usd

            cash_after = round(float(state["cash_usd"]) + total_payout, 6)
            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (cash_after, now, self.bot_id),
            )
            await self.conn.execute(
                """
                UPDATE arb_groups
                   SET status = 'CLOSED_EARLY_EXIT',
                       total_payout_usd = ?,
                       total_pnl_usd = ?,
                       closed_at = ?
                 WHERE arb_group_id = ? AND status = 'OPEN'
                """,
                (round(total_payout, 4), round(total_pnl, 4), now, arb_group_id),
            )
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise

        return round(total_payout, 4), round(total_pnl, 4), cash_after

    async def log_skipped_signal(
        self,
        *,
        reason: str,
        strategy_kind: str,
        arb_group_key: str,
        title: str,
        cost_per_set: float | None = None,
        net_edge: float | None = None,
        min_depth_usd: float | None = None,
        days_to_expiry: float | None = None,
        note: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO skipped_signals (
                bot_id, timestamp, reason, strategy_kind, arb_group_key, title,
                cost_per_set, net_edge, min_depth_usd, days_to_expiry, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.bot_id,
                utc_now_iso(),
                str(reason).upper(),
                str(strategy_kind).upper(),
                str(arb_group_key),
                str(title)[:240],
                cost_per_set,
                net_edge,
                min_depth_usd,
                days_to_expiry,
                str(note)[:500],
            ),
        )
        await self.conn.commit()

    async def check_accounting(self, tolerance_usd: float = 0.02) -> dict[str, Any]:
        """Verify strict double-entry paper-trading invariant.

        Invariant:
          initial_balance_usd + sum(closed pnl_usd) == cash_usd + sum(OPEN positions.cost_usd)
          AND sum(BUY.size_usd) == sum(ALL positions.cost_usd)
          AND cash_usd >= -1e-6
        """
        state = await self.get_bot_state()
        if state is None:
            return {"accounting_ok": False, "error": "missing_bot_state"}

        init_bal = float(state["initial_balance_usd"])
        cash_usd = float(state["cash_usd"])

        async with self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS open_cost FROM positions WHERE bot_id = ? AND status = 'OPEN'",
            (self.bot_id,),
        ) as cur:
            open_cost = float((await cur.fetchone())["open_cost"])

        async with self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS all_cost FROM positions WHERE bot_id = ?",
            (self.bot_id,),
        ) as cur:
            all_pos_cost = float((await cur.fetchone())["all_cost"])

        async with self.conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN action = 'BUY' THEN size_usd ELSE 0.0 END), 0.0) AS buy_sum,
                COALESCE(SUM(CASE WHEN action IN ('RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'SELL') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl
              FROM trades_log
             WHERE bot_id = ?
            """,
            (self.bot_id,),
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
