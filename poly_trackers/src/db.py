"""Async SQLite WAL persistence and double-entry accounting for sim_poly_trackers."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .orderbook import TrackerBuyQuote, TrackerSellQuote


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

CREATE TABLE IF NOT EXISTS tracker_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_slug TEXT NOT NULL,
    event_title TEXT NOT NULL DEFAULT '',
    tracker_key TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'X',
    window_start TEXT NOT NULL DEFAULT '',
    window_end TEXT NOT NULL DEFAULT '',
    current_count INTEGER NOT NULL,
    hours_elapsed REAL NOT NULL,
    hours_remaining REAL NOT NULL,
    proj_mean REAL NOT NULL,
    proj_std REAL NOT NULL,
    dispersion_k REAL NOT NULL,
    pace_multiplier REAL NOT NULL DEFAULT 1.0,
    best_edge REAL,
    best_bucket_label TEXT,
    best_side TEXT,
    last_synced_at TEXT,
    bucket_evals_json TEXT NOT NULL DEFAULT '[]',
    synced_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tsnap_slug_ts ON tracker_snapshots(event_slug, synced_at DESC);
CREATE INDEX IF NOT EXISTS idx_tsnap_synced ON tracker_snapshots(synced_at DESC);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL DEFAULT 'poly_trackers',
    condition_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    event_title TEXT NOT NULL DEFAULT '',
    tracker_key TEXT NOT NULL DEFAULT '',
    bucket_label TEXT NOT NULL DEFAULT '',
    bucket_lower INTEGER,
    bucket_upper INTEGER,
    question TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_kind TEXT NOT NULL DEFAULT 'PROB',
    status TEXT NOT NULL DEFAULT 'OPEN',
    entry_vwap REAL NOT NULL,
    fee_rate REAL NOT NULL DEFAULT 0.01,
    fee_exponent REAL NOT NULL DEFAULT 1.0,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    shares REAL NOT NULL,
    cost_usd REAL NOT NULL,
    model_prob_at_entry REAL NOT NULL DEFAULT 0.0,
    edge_at_entry REAL NOT NULL DEFAULT 0.0,
    count_at_entry INTEGER NOT NULL DEFAULT 0,
    end_date TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    settlement_price REAL,
    payout_usd REAL,
    realized_pnl_usd REAL,
    close_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_pos_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_pos_event ON positions(event_slug);
CREATE INDEX IF NOT EXISTS idx_pos_cid ON positions(condition_id);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT,
    token_id TEXT,
    event_slug TEXT,
    bucket_label TEXT,
    question TEXT,
    outcome TEXT,
    side TEXT,
    price REAL,
    shares REAL,
    size_usd REAL,
    fee_usd REAL DEFAULT 0.0,
    model_prob REAL,
    net_edge REAL,
    pnl_usd REAL,
    cash_after REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades_log(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_trades_action ON trades_log(action);

CREATE TABLE IF NOT EXISTS skipped_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    bot_id TEXT NOT NULL DEFAULT 'poly_trackers',
    event_slug TEXT,
    tracker_key TEXT,
    condition_id TEXT,
    bucket_label TEXT,
    question TEXT,
    side TEXT,
    reason TEXT NOT NULL,
    price REAL,
    model_prob REAL,
    net_edge REAL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_skip_ts ON skipped_signals(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_skip_reason ON skipped_signals(reason);
"""


class TrackersDB:
    """Async SQLite WAL store for sim_poly_trackers with strict double-entry accounting."""

    def __init__(self, db_path: str | Path, *, bot_id: str = "poly_trackers") -> None:
        self.db_path = Path(db_path)
        self.bot_id = bot_id
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("TrackersDB is not connected. Call connect() first.")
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
            await self.conn.execute(
                """
                INSERT INTO bots_state (
                    bot_id, initial_balance_usd, cash_usd, peak_equity_usd,
                    daily_start_equity_usd, is_active, pause_reason, updated_at, daily_reset_date
                ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (self.bot_id, initial_balance_usd, initial_balance_usd, initial_balance_usd, initial_balance_usd, now, now[:10]),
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
    # Tracker Snapshots (`tracker_snapshots`)
    # ------------------------------------------------------------------

    async def record_tracker_snapshot(
        self,
        *,
        event_slug: str,
        event_title: str,
        tracker_key: str,
        platform: str,
        window_start: str,
        window_end: str,
        current_count: int,
        hours_elapsed: float,
        hours_remaining: float,
        proj_mean: float,
        proj_std: float,
        dispersion_k: float,
        pace_multiplier: float,
        best_edge: float | None,
        best_bucket_label: str | None,
        best_side: str | None,
        last_synced_at: str | None,
        bucket_evals: list[dict[str, Any]],
        synced_at: str,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO tracker_snapshots (
                event_slug, event_title, tracker_key, platform, window_start, window_end,
                current_count, hours_elapsed, hours_remaining, proj_mean, proj_std,
                dispersion_k, pace_multiplier, best_edge, best_bucket_label, best_side,
                last_synced_at, bucket_evals_json, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_slug[:180],
                event_title[:240],
                tracker_key[:80],
                platform[:32],
                window_start,
                window_end,
                int(current_count),
                round(hours_elapsed, 3),
                round(hours_remaining, 3),
                round(proj_mean, 2),
                round(proj_std, 2),
                round(dispersion_k, 4),
                round(pace_multiplier, 4),
                round(best_edge, 6) if best_edge is not None else None,
                best_bucket_label,
                best_side,
                last_synced_at,
                json.dumps(bucket_evals, ensure_ascii=False),
                synced_at,
            ),
        )
        # Keep bounded history (~2,500 snapshots ≈ 7 days across active trackers)
        await self.conn.execute(
            "DELETE FROM tracker_snapshots WHERE id NOT IN (SELECT id FROM tracker_snapshots ORDER BY id DESC LIMIT 2500)"
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Positions & Exposure Queries
    # ------------------------------------------------------------------

    async def get_open_positions(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def has_open_condition(self, condition_id: str) -> bool:
        cur = await self.conn.execute(
            "SELECT 1 FROM positions WHERE lower(condition_id) = lower(?) AND status = 'OPEN' LIMIT 1",
            (condition_id.strip(),),
        )
        return (await cur.fetchone()) is not None

    async def get_open_exposure_stats(self) -> tuple[float, dict[str, float], dict[str, int]]:
        """Return `(total_open_cost, cost_by_event, open_bucket_count_by_event)`."""
        cur = await self.conn.execute(
            """
            SELECT event_slug, SUM(cost_usd) AS c, COUNT(*) AS n
              FROM positions
             WHERE status = 'OPEN'
             GROUP BY event_slug
            """
        )
        by_cost: dict[str, float] = {}
        by_cnt: dict[str, int] = {}
        total = 0.0
        for r in await cur.fetchall():
            slug = str(r["event_slug"] or "").strip()
            cost = float(r["c"] or 0.0)
            cnt = int(r["n"] or 0)
            if slug:
                by_cost[slug] = round(cost, 4)
                by_cnt[slug] = cnt
            total += cost
        return round(total, 4), by_cost, by_cnt

    async def get_open_prob_exposure_stats(self) -> tuple[dict[str, float], dict[str, int]]:
        """Return `(prob_cost_by_event, prob_count_by_event)` for OPEN probabilistic (`PROB`) positions only."""
        cur = await self.conn.execute(
            """
            SELECT event_slug, SUM(cost_usd) AS c, COUNT(*) AS n
              FROM positions
             WHERE status = 'OPEN'
               AND UPPER(COALESCE(entry_kind, 'PROB')) != 'DEAD_NO'
             GROUP BY event_slug
            """
        )
        by_cost: dict[str, float] = {}
        by_cnt: dict[str, int] = {}
        for r in await cur.fetchall():
            slug = str(r["event_slug"] or "").strip()
            if slug:
                by_cost[slug] = round(float(r["c"] or 0.0), 4)
                by_cnt[slug] = int(r["n"] or 0)
        return by_cost, by_cnt

    async def get_last_tp_timestamp(self, event_slug: str) -> str | None:
        """Return latest ISO UTC timestamp of a `TRACKER_TP` exit for `event_slug`, if any."""
        cur = await self.conn.execute(
            """
            SELECT MAX(timestamp) AS last_ts
              FROM trades_log
             WHERE action = 'TRACKER_TP'
               AND event_slug = ?
            """,
            (event_slug.strip(),),
        )
        row = await cur.fetchone()
        if row is None or not row["last_ts"]:
            return None
        return str(row["last_ts"])

    # ------------------------------------------------------------------
    # Atomic Open, TRACKER_TP Early Exit & Resolution
    # ------------------------------------------------------------------

    async def open_tracker_position(
        self,
        *,
        condition_id: str,
        token_id: str,
        event_slug: str,
        event_title: str,
        tracker_key: str,
        bucket_label: str,
        bucket_lower: int,
        bucket_upper: int | None,
        question: str,
        side: str,
        entry_kind: str,  # "PROB" | "DEAD_NO"
        quote: TrackerBuyQuote,
        fee_rate: float,
        fee_exponent: float,
        model_prob: float,
        count_at_entry: int,
        end_date: str,
    ) -> tuple[int, float]:
        now = utc_now_iso()
        total_cost = round(quote.total_cost_usd, 4)
        side_up = side.strip().upper()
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
            cur = await self.conn.execute(
                """
                INSERT INTO positions (
                    bot_id, condition_id, token_id, event_slug, event_title, tracker_key,
                    bucket_label, bucket_lower, bucket_upper, question, outcome, side,
                    entry_kind, status, entry_vwap, fee_rate, fee_exponent, fee_usd,
                    shares, cost_usd, model_prob_at_entry, edge_at_entry, count_at_entry,
                    end_date, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.bot_id,
                    condition_id.strip(),
                    token_id.strip(),
                    event_slug[:180],
                    event_title[:240],
                    tracker_key[:80],
                    bucket_label[:48],
                    int(bucket_lower),
                    int(bucket_upper) if bucket_upper is not None else None,
                    question[:300],
                    side_up,
                    side_up,
                    entry_kind,
                    round(quote.entry_vwap, 6),
                    round(fee_rate, 6),
                    round(fee_exponent, 4),
                    round(quote.fee_usd, 4),
                    round(quote.shares, 6),
                    total_cost,
                    round(model_prob, 6),
                    round(quote.net_edge, 6),
                    int(count_at_entry),
                    end_date,
                    now,
                ),
            )
            pos_id = int(cur.lastrowid)

            note = (
                f"TRACKER_BUY;kind={entry_kind};tracker={tracker_key};bucket={bucket_label};"
                f"n_now={count_at_entry};p_model={model_prob:.3f};edge={quote.net_edge:+.3f};vwap={quote.entry_vwap:.4f}"
            )
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    timestamp, bot_id, action, condition_id, token_id, event_slug, bucket_label,
                    question, outcome, side, price, shares, size_usd, fee_usd,
                    model_prob, net_edge, pnl_usd, cash_after, note
                ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    condition_id.strip(),
                    token_id.strip(),
                    event_slug[:180],
                    bucket_label[:48],
                    question[:300],
                    side_up,
                    side_up,
                    round(quote.entry_vwap, 6),
                    round(quote.shares, 6),
                    total_cost,
                    round(quote.fee_usd, 4),
                    round(model_prob, 6),
                    round(quote.net_edge, 6),
                    cash_after,
                    note,
                ),
            )
            await self.conn.commit()
            return pos_id, cash_after
        except Exception:
            await self.conn.rollback()
            raise

    async def close_position_take_profit(
        self,
        *,
        position: dict[str, Any],
        sell_quote: TrackerSellQuote,
        model_prob_now: float,
        note: str,
        closed_at_iso: str | None = None,
    ) -> tuple[float, float, float]:
        now = closed_at_iso or utc_now_iso()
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
                    payout_usd = ?, realized_pnl_usd = ?, close_reason = 'TRACKER_TP'
                WHERE id = ? AND status = 'OPEN'
                """,
                (now, round(sell_quote.exit_vwap, 6), net_payout, realized_pnl, pos_id),
            )
            # Store size_usd = gross_usd and fee_usd = fee_usd so hub_collector payout == net_payout
            await self.conn.execute(
                """
                INSERT INTO trades_log (
                    timestamp, bot_id, action, condition_id, token_id, event_slug, bucket_label,
                    question, outcome, side, price, shares, size_usd, fee_usd,
                    model_prob, net_edge, pnl_usd, cash_after, note
                ) VALUES (?, ?, 'TRACKER_TP', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    position["condition_id"],
                    position["token_id"],
                    position.get("event_slug"),
                    position.get("bucket_label"),
                    position["question"],
                    position["outcome"],
                    position["side"],
                    round(sell_quote.exit_vwap, 6),
                    round(float(position["shares"]), 6),
                    gross_usd,
                    fee_usd,
                    round(model_prob_now, 6),
                    round(sell_quote.net_bid_per_share - model_prob_now, 6),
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
                    timestamp, bot_id, action, condition_id, token_id, event_slug, bucket_label,
                    question, outcome, side, price, shares, size_usd, fee_usd,
                    model_prob, net_edge, pnl_usd, cash_after, note
                ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    self.bot_id,
                    position["condition_id"],
                    position["token_id"],
                    position.get("event_slug"),
                    position.get("bucket_label"),
                    position["question"],
                    position["outcome"],
                    position["side"],
                    round(settlement_price, 6),
                    round(shares, 6),
                    payout_usd,
                    position.get("model_prob_at_entry"),
                    position.get("edge_at_entry"),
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
        event_slug: str = "",
        tracker_key: str = "",
        condition_id: str = "",
        bucket_label: str = "",
        question: str = "",
        side: str = "",
        price: float | None = None,
        model_prob: float | None = None,
        net_edge: float | None = None,
        details: str = "",
    ) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO skipped_signals (
                timestamp, bot_id, event_slug, tracker_key, condition_id, bucket_label,
                question, side, reason, price, model_prob, net_edge, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                self.bot_id,
                event_slug[:180],
                tracker_key[:80],
                condition_id[:100],
                bucket_label[:48],
                question[:300],
                side[:16],
                reason[:64],
                round(price, 6) if price is not None else None,
                round(model_prob, 6) if model_prob is not None else None,
                round(net_edge, 6) if net_edge is not None else None,
                details[:350],
            ),
        )
        await self.conn.commit()

    async def check_accounting(self, *, tolerance_usd: float = 0.05) -> dict[str, Any]:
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
        return {
            "accounting_ok": abs(drift) <= tolerance_usd,
            "initial_balance_usd": round(init_bal, 2),
            "cash_usd": round(cash, 2),
            "open_cost_usd": round(open_cost, 2),
            "realized_pnl_usd": round(realized_pnl, 2),
            "equity_usd": round(lhs, 2),
            "expected_equity_usd": round(rhs, 2),
            "drift_usd": drift,
        }
