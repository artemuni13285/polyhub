"""Async SQLite WAL persistence and double-entry accounting for sim_poly_bonds."""

from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .orderbook import BondBuyQuote, BondSellQuote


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

CREATE TABLE IF NOT EXISTS bond_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    condition_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    question TEXT NOT NULL,
    event_slug TEXT NOT NULL DEFAULT '',
    end_date TEXT NOT NULL DEFAULT '',
    uma_status TEXT NOT NULL DEFAULT '',
    target_price REAL NOT NULL DEFAULT 0.0,
    fact_confirmed INTEGER NOT NULL DEFAULT 0,
    confirmed_outcome TEXT NOT NULL DEFAULT 'NONE',
    dispute_risk TEXT NOT NULL DEFAULT 'HIGH',
    confidence REAL NOT NULL DEFAULT 0.0,
    source_url TEXT NOT NULL DEFAULT '',
    expected_settlement_hours REAL,
    reason TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    used_grounding INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT NOT NULL,
    ttl_until TEXT,
    UNIQUE(condition_id, outcome)
);

CREATE INDEX IF NOT EXISTS idx_bond_verif_cid_out ON bond_verifications(condition_id, outcome);
CREATE INDEX IF NOT EXISTS idx_bond_verif_checked ON bond_verifications(checked_at DESC);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL DEFAULT 'poly_bonds',
    condition_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    event_slug TEXT NOT NULL DEFAULT '',
    market_slug TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    entry_vwap REAL NOT NULL,
    best_ask_at_entry REAL NOT NULL DEFAULT 0.0,
    fee_rate REAL NOT NULL DEFAULT 0.01,
    fee_exponent REAL NOT NULL DEFAULT 1.0,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    shares REAL NOT NULL,
    cost_usd REAL NOT NULL,
    expected_net_roi REAL NOT NULL DEFAULT 0.0,
    source_url TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.0,
    dispute_risk TEXT NOT NULL DEFAULT 'LOW',
    end_date TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    settlement_price REAL,
    payout_usd REAL,
    realized_pnl_usd REAL,
    close_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_positions_cid ON positions(condition_id);
CREATE INDEX IF NOT EXISTS idx_positions_event ON positions(event_slug);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT,
    token_id TEXT,
    question TEXT,
    outcome TEXT,
    side TEXT,
    price REAL,
    shares REAL,
    size_usd REAL,
    fee_usd REAL DEFAULT 0.0,
    pnl_usd REAL,
    cash_after REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_log_ts ON trades_log(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_trades_log_action ON trades_log(action);

CREATE TABLE IF NOT EXISTS skipped_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    bot_id TEXT NOT NULL DEFAULT 'poly_bonds',
    condition_id TEXT,
    event_slug TEXT,
    question TEXT,
    outcome TEXT,
    reason TEXT NOT NULL,
    price REAL,
    net_roi REAL,
    volume_usd REAL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_skipped_ts ON skipped_signals(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_skipped_reason ON skipped_signals(reason);
"""


class BondsDB:
    """Async SQLite WAL store for sim_poly_bonds with strict double-entry accounting."""

    def __init__(self, db_path: str | Path, *, bot_id: str = "poly_bonds") -> None:
        self.db_path = Path(db_path)
        self.bot_id = bot_id
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("BondsDB is not connected. Call connect() first.")
        return self._conn

    async def connect(self, *, initial_balance_usd: float = 2000.0) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=10.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA synchronous = NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()
        self._enforce_file_permissions()
        await self.ensure_bot_state(initial_balance_usd=initial_balance_usd)

    def _enforce_file_permissions(self) -> None:
        if os.name == "nt":
            return
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                try:
                    os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def ensure_bot_state(self, *, initial_balance_usd: float = 2000.0) -> dict[str, Any]:
        cur = await self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (self.bot_id,))
        row = await cur.fetchone()
        if row is None:
            now = utc_now_iso()
            today = now[:10]
            await self.conn.execute(
                """
                INSERT INTO bots_state (
                    bot_id, initial_balance_usd, cash_usd, peak_equity_usd,
                    daily_start_equity_usd, is_active, pause_reason, updated_at, daily_reset_date
                ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (self.bot_id, initial_balance_usd, initial_balance_usd, initial_balance_usd, initial_balance_usd, now, today),
            )
            await self.conn.commit()
            cur = await self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (self.bot_id,))
            row = await cur.fetchone()
        return dict(row) if row is not None else {}

    async def get_bot_state(self) -> dict[str, Any]:
        cur = await self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (self.bot_id,))
        row = await cur.fetchone()
        return dict(row) if row is not None else {}

    async def set_bot_active(self, is_active: bool, pause_reason: str | None = None) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            "UPDATE bots_state SET is_active = ?, pause_reason = ?, updated_at = ? WHERE bot_id = ?",
            (1 if is_active else 0, pause_reason, now, self.bot_id),
        )
        await self.conn.commit()

    async def update_watermarks(
        self,
        *,
        peak_equity_usd: float,
        daily_start_equity_usd: float,
        daily_reset_date: str,
    ) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            UPDATE bots_state
            SET peak_equity_usd = ?, daily_start_equity_usd = ?, daily_reset_date = ?, updated_at = ?
            WHERE bot_id = ?
            """,
            (round(peak_equity_usd, 4), round(daily_start_equity_usd, 4), daily_reset_date, now, self.bot_id),
        )
        await self.conn.commit()

    async def set_meta(self, key: str, value: str) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO bot_meta (bot_id, meta_key, meta_value, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(bot_id, meta_key) DO UPDATE SET meta_value = excluded.meta_value, updated_at = excluded.updated_at
            """,
            (self.bot_id, key, str(value), now),
        )
        await self.conn.commit()

    async def get_meta(self, key: str, default: str = "") -> str:
        cur = await self.conn.execute(
            "SELECT meta_value FROM bot_meta WHERE bot_id = ? AND meta_key = ?",
            (self.bot_id, key),
        )
        row = await cur.fetchone()
        return str(row["meta_value"]) if row is not None else default

    # ------------------------------------------------------------------
    # Verification Cache (`bond_verifications`)
    # ------------------------------------------------------------------

    async def get_cached_verification(
        self,
        condition_id: str,
        outcome: str,
        *,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        """Return fresh cached verification if present and not expired (`ttl_until IS NULL` = permanent)."""
        cur = await self.conn.execute(
            """
            SELECT * FROM bond_verifications
            WHERE lower(condition_id) = lower(?) AND upper(outcome) = upper(?)
            LIMIT 1
            """,
            (condition_id.strip(), outcome.strip()),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        rec = dict(row)
        ttl = rec.get("ttl_until")
        if ttl is None or str(ttl).strip() == "":
            # Permanent cache (e.g. dispute_risk == 'HIGH')
            return rec
        ref_now = now_iso or utc_now_iso()
        if str(ttl) > ref_now:
            return rec
        return None

    async def upsert_verification(
        self,
        *,
        condition_id: str,
        outcome: str,
        question: str,
        event_slug: str,
        end_date: str,
        uma_status: str,
        target_price: float,
        fact_confirmed: bool,
        confirmed_outcome: str,
        dispute_risk: str,
        confidence: float,
        source_url: str,
        expected_settlement_hours: float | None,
        reason: str,
        model_name: str,
        tokens_in: int,
        tokens_out: int,
        used_grounding: bool,
        checked_at: str,
        ttl_until: str | None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO bond_verifications (
                condition_id, outcome, question, event_slug, end_date, uma_status,
                target_price, fact_confirmed, confirmed_outcome, dispute_risk,
                confidence, source_url, expected_settlement_hours, reason,
                model_name, tokens_in, tokens_out, used_grounding, checked_at, ttl_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(condition_id, outcome) DO UPDATE SET
                question = excluded.question,
                event_slug = excluded.event_slug,
                end_date = excluded.end_date,
                uma_status = excluded.uma_status,
                target_price = excluded.target_price,
                fact_confirmed = excluded.fact_confirmed,
                confirmed_outcome = excluded.confirmed_outcome,
                dispute_risk = excluded.dispute_risk,
                confidence = excluded.confidence,
                source_url = excluded.source_url,
                expected_settlement_hours = excluded.expected_settlement_hours,
                reason = excluded.reason,
                model_name = excluded.model_name,
                tokens_in = excluded.tokens_in,
                tokens_out = excluded.tokens_out,
                used_grounding = excluded.used_grounding,
                checked_at = excluded.checked_at,
                ttl_until = excluded.ttl_until
            """,
            (
                condition_id.strip(),
                outcome.strip().upper(),
                question[:300],
                event_slug[:180],
                end_date,
                uma_status,
                round(target_price, 6),
                1 if fact_confirmed else 0,
                confirmed_outcome.strip().upper(),
                dispute_risk.strip().upper(),
                round(confidence, 4),
                source_url[:400],
                expected_settlement_hours,
                reason[:350],
                model_name[:80],
                int(tokens_in),
                int(tokens_out),
                1 if used_grounding else 0,
                checked_at,
                ttl_until,
            ),
        )
        await self.conn.commit()

    async def get_verification_stats(self) -> dict[str, int]:
        cur = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN fact_confirmed = 1 AND upper(dispute_risk) = 'LOW' AND confidence >= 0.98 THEN 1 ELSE 0 END) AS approved,
                SUM(CASE WHEN upper(dispute_risk) = 'HIGH' THEN 1 ELSE 0 END) AS high_risk,
                SUM(CASE WHEN fact_confirmed = 0 THEN 1 ELSE 0 END) AS not_confirmed
            FROM bond_verifications
            """
        )
        row = await cur.fetchone()
        return {
            "total": int(row["total"] or 0),
            "approved": int(row["approved"] or 0),
            "high_risk": int(row["high_risk"] or 0),
            "not_confirmed": int(row["not_confirmed"] or 0),
        }

    # ------------------------------------------------------------------
    # Positions & Exposure Queries
    # ------------------------------------------------------------------

    async def get_open_positions(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def has_open_or_recent_market(self, condition_id: str) -> bool:
        """Prevent duplicate entry on the same market (`condition_id`)."""
        cur = await self.conn.execute(
            "SELECT 1 FROM positions WHERE lower(condition_id) = lower(?) AND status = 'OPEN' LIMIT 1",
            (condition_id.strip(),),
        )
        return (await cur.fetchone()) is not None

    async def get_open_exposure_totals(self) -> tuple[float, dict[str, float]]:
        cur = await self.conn.execute(
            "SELECT event_slug, SUM(cost_usd) AS c FROM positions WHERE status = 'OPEN' GROUP BY event_slug"
        )
        by_event: dict[str, float] = {}
        total = 0.0
        for r in await cur.fetchall():
            amt = float(r["c"] or 0.0)
            slug = str(r["event_slug"] or "").strip()
            if slug:
                by_event[slug] = round(amt, 4)
            total += amt
        return round(total, 4), by_event

    # ------------------------------------------------------------------
    # Atomic Paper Trade Open, Close (Early Exit / Dispute Stop) & Resolve
    # ------------------------------------------------------------------

    async def open_bond_position(
        self,
        *,
        condition_id: str,
        token_id: str,
        event_slug: str,
        market_slug: str,
        question: str,
        outcome: str,
        quote: BondBuyQuote,
        fee_rate: float,
        fee_exponent: float,
        source_url: str,
        confidence: float,
        dispute_risk: str,
        end_date: str,
    ) -> tuple[int, float]:
        """Atomically deduct `quote.total_cost_usd`, insert OPEN position, and log BUY in trades_log."""
        now = utc_now_iso()
        total_cost = round(quote.total_cost_usd, 4)
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute("SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,))
            row = await cur.fetchone()
            cash_before = float(row["cash_usd"]) if row else 0.0
            if cash_before + 1e-6 < total_cost:
                raise ValueError(f"Insufficient cash: need ${total_cost:.2f}, have ${cash_before:.2f}")

            cash_after = round(cash_before - total_cost, 4)
            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (cash_after, now, self.bot_id),
            )

            side_up = outcome.strip().upper()
            cur = await self.conn.execute(
                """
                INSERT INTO positions (
                    bot_id, condition_id, token_id, event_slug, market_slug, question,
                    outcome, side, status, entry_vwap, best_ask_at_entry,
                    fee_rate, fee_exponent, fee_usd, shares, cost_usd,
                    expected_net_roi, source_url, confidence, dispute_risk,
                    end_date, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.bot_id,
                    condition_id.strip(),
                    token_id.strip(),
                    event_slug[:180],
                    market_slug[:180],
                    question[:300],
                    side_up,
                    side_up,
                    round(quote.entry_vwap, 6),
                    round(quote.best_ask, 6),
                    round(fee_rate, 6),
                    round(fee_exponent, 4),
                    round(quote.fee_usd, 4),
                    round(quote.shares, 6),
                    total_cost,
                    round(quote.net_roi, 6),
                    source_url[:400],
                    round(confidence, 4),
                    dispute_risk.strip().upper(),
                    end_date,
                    now,
                ),
            )
            pos_id = int(cur.lastrowid)

            note = (
                f"BOND_BUY;roi={quote.net_roi * 100:.2f}%;conf={confidence:.2f};"
                f"risk={dispute_risk};vwap={quote.entry_vwap:.4f};fee={quote.fee_usd:.4f}"
            )
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    timestamp, bot_id, action, condition_id, token_id, question,
                    outcome, side, price, shares, size_usd, fee_usd, pnl_usd, cash_after, note
                ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    condition_id.strip(),
                    token_id.strip(),
                    question[:300],
                    side_up,
                    side_up,
                    round(quote.entry_vwap, 6),
                    round(quote.shares, 6),
                    total_cost,
                    round(quote.fee_usd, 4),
                    cash_after,
                    note,
                ),
            )
            await self.conn.commit()
            return pos_id, cash_after
        except Exception:
            await self.conn.rollback()
            raise

    async def close_position_market_exit(
        self,
        *,
        position: dict[str, Any],
        sell_quote: BondSellQuote,
        action: str,  # 'BOND_DISPUTE_STOP' | 'BOND_EARLY_EXIT'
        note: str,
    ) -> tuple[float, float, float]:
        """Atomically close an OPEN position via CLOB bid exit (dispute stop or early profit lock)."""
        now = utc_now_iso()
        pos_id = int(position["id"])
        cost_usd = float(position["cost_usd"])
        gross_usd = round(sell_quote.gross_usd, 4)
        fee_usd = round(sell_quote.fee_usd, 4)
        net_payout = round(sell_quote.net_payout_usd, 4)
        realized_pnl = round(net_payout - cost_usd, 4)

        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute("SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,))
            row = await cur.fetchone()
            cash_before = float(row["cash_usd"]) if row else 0.0
            cash_after = round(cash_before + net_payout, 4)

            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (cash_after, now, self.bot_id),
            )
            await self.conn.execute(
                """
                UPDATE positions
                SET status = 'CLOSED', closed_at = ?, settlement_price = ?,
                    payout_usd = ?, realized_pnl_usd = ?, close_reason = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (now, round(sell_quote.exit_vwap, 6), net_payout, realized_pnl, action, pos_id),
            )
            # Store size_usd = gross_usd and fee_usd = fee_usd so hub_collector payout = size_usd - fee_usd == net_payout
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    timestamp, bot_id, action, condition_id, token_id, question,
                    outcome, side, price, shares, size_usd, fee_usd, pnl_usd, cash_after, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    action,
                    position["condition_id"],
                    position["token_id"],
                    position["question"],
                    position["outcome"],
                    position["side"],
                    round(sell_quote.exit_vwap, 6),
                    round(float(position["shares"]), 6),
                    gross_usd,
                    fee_usd,
                    realized_pnl,
                    cash_after,
                    note[:320],
                ),
            )
            await self.conn.commit()
            return net_payout, realized_pnl, cash_after
        except Exception:
            await self.conn.rollback()
            raise

    async def resolve_position(
        self,
        *,
        position: dict[str, Any],
        settlement_price: float,
        note: str,
    ) -> tuple[float, float, float]:
        """Settle an OPEN position upon binary market resolution ($1.00 win or $0.00 loss)."""
        now = utc_now_iso()
        pos_id = int(position["id"])
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = round(shares * settlement_price, 4)
        realized_pnl = round(payout_usd - cost_usd, 4)
        close_reason = "RESOLVE_WIN" if settlement_price >= 0.5 else "RESOLVE_LOSS"

        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await self.conn.execute("SELECT cash_usd FROM bots_state WHERE bot_id = ?", (self.bot_id,))
            row = await cur.fetchone()
            cash_before = float(row["cash_usd"]) if row else 0.0
            cash_after = round(cash_before + payout_usd, 4)

            await self.conn.execute(
                "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
                (cash_after, now, self.bot_id),
            )
            await self.conn.execute(
                """
                UPDATE positions
                SET status = 'CLOSED', closed_at = ?, settlement_price = ?,
                    payout_usd = ?, realized_pnl_usd = ?, close_reason = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (now, round(settlement_price, 6), payout_usd, realized_pnl, close_reason, pos_id),
            )
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    timestamp, bot_id, action, condition_id, token_id, question,
                    outcome, side, price, shares, size_usd, fee_usd, pnl_usd, cash_after, note
                ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    position["condition_id"],
                    position["token_id"],
                    position["question"],
                    position["outcome"],
                    position["side"],
                    round(settlement_price, 6),
                    round(shares, 6),
                    payout_usd,
                    realized_pnl,
                    cash_after,
                    note[:320],
                ),
            )
            await self.conn.commit()
            return payout_usd, realized_pnl, cash_after
        except Exception:
            await self.conn.rollback()
            raise

    async def log_skip(
        self,
        *,
        reason: str,
        condition_id: str = "",
        event_slug: str = "",
        question: str = "",
        outcome: str = "",
        price: float | None = None,
        net_roi: float | None = None,
        volume_usd: float | None = None,
        details: str = "",
    ) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, bot_id, condition_id, event_slug, question, outcome,
                reason, price, net_roi, volume_usd, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                self.bot_id,
                condition_id[:100],
                event_slug[:180],
                question[:300],
                outcome[:16],
                reason[:64],
                round(price, 6) if price is not None else None,
                round(net_roi, 6) if net_roi is not None else None,
                round(volume_usd, 2) if volume_usd is not None else None,
                details[:350],
            ),
        )
        await self.conn.commit()

    async def check_accounting(self, *, tolerance_usd: float = 0.05) -> dict[str, Any]:
        """Verify strict double-entry invariant: cash + open_cost == initial_balance + realized_pnl."""
        state = await self.get_bot_state()
        init_bal = float(state.get("initial_balance_usd", 2000.0))
        cash = float(state.get("cash_usd", 0.0))

        cur_open = await self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) AS s FROM positions WHERE status = 'OPEN'")
        open_cost = float((await cur_open.fetchone())["s"] or 0.0)

        cur_closed = await self.conn.execute(
            "SELECT COALESCE(SUM(realized_pnl_usd), 0.0) AS p FROM positions WHERE status = 'CLOSED'"
        )
        realized_pnl = float((await cur_closed.fetchone())["p"] or 0.0)

        lhs = round(cash + open_cost, 4)
        rhs = round(init_bal + realized_pnl, 4)
        drift = round(lhs - rhs, 4)
        ok = abs(drift) <= tolerance_usd
        return {
            "accounting_ok": ok,
            "initial_balance_usd": round(init_bal, 2),
            "cash_usd": round(cash, 2),
            "open_cost_usd": round(open_cost, 2),
            "realized_pnl_usd": round(realized_pnl, 2),
            "equity_usd": round(lhs, 2),
            "expected_equity_usd": round(rhs, 2),
            "drift_usd": drift,
        }
