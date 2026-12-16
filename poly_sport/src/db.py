"""Async WAL-SQLite storage layer for sim_poly_sport with strict accounting_ok checks."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger("poly_sport.db")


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


@dataclass(slots=True)
class OpenPosition:
    id: int
    bot_id: str
    condition_id: str
    event_slug: str
    question: str
    sport: str
    league: str
    match_title: str
    home_team: str
    away_team: str
    start_time_utc: str
    outcome: str
    token_id: str
    odds_provider: str
    sharp_book: str
    sharp_decimal_odds: float
    overround: float
    fair_prob: float
    entry_vwap: float
    effective_price: float
    edge_at_entry: float
    shares: float
    cost_usd: float
    fee_usd: float
    opened_at: str
    sharp_fair_entry: float | None = None
    sharp_fair_close: float | None = None
    sharp_close_captured_at: str | None = None
    clv_prob_diff: float | None = None


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS bots_state (
    bot_id TEXT PRIMARY KEY,
    initial_balance_usd REAL NOT NULL DEFAULT 2000.0,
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

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    question TEXT NOT NULL,
    sport TEXT NOT NULL,
    league TEXT NOT NULL,
    match_title TEXT NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    start_time_utc TEXT NOT NULL,
    outcome TEXT NOT NULL,
    token_id TEXT NOT NULL,
    odds_provider TEXT NOT NULL,
    sharp_book TEXT NOT NULL,
    sharp_decimal_odds REAL NOT NULL,
    overround REAL NOT NULL,
    fair_prob REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    effective_price REAL NOT NULL,
    edge_at_entry REAL NOT NULL,
    shares REAL NOT NULL,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    exit_price REAL,
    payout_usd REAL,
    pnl_usd REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    sharp_fair_entry REAL,
    sharp_fair_close REAL,
    sharp_close_captured_at TEXT,
    clv_prob_diff REAL
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_cond_status ON positions(condition_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_event_status ON positions(bot_id, event_slug, status);

CREATE TABLE IF NOT EXISTS trades_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT,
    question TEXT,
    sport TEXT,
    league TEXT,
    match_title TEXT,
    start_time_utc TEXT,
    outcome TEXT,
    token_id TEXT,
    sharp_book TEXT,
    sharp_decimal_odds REAL,
    overround REAL,
    fair_prob REAL,
    market_vwap REAL,
    net_edge REAL,
    size_usd REAL,
    shares REAL,
    fee_usd REAL,
    pnl_usd REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_bot_ts ON trades_log(bot_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_trades_bot_action ON trades_log(bot_id, action);
"""


class SportDB:
    def __init__(self, db_path: str | Path, bot_id: str = "poly_sport") -> None:
        self.db_path = Path(db_path)
        self.bot_id = bot_id
        self._conn: aiosqlite.Connection | None = None

    async def connect(self, initial_balance_usd: float = 2000.0) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=5.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._run_safe_migrations()
        await self._conn.commit()

        now = utc_now_iso()
        row = await (await self._conn.execute("SELECT bot_id FROM bots_state WHERE bot_id = ?", (self.bot_id,))).fetchone()
        if row is None:
            await self._conn.execute(
                """
                INSERT INTO bots_state (bot_id, initial_balance_usd, cash_usd, peak_equity_usd, daily_start_equity_usd, is_active, pause_reason, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, NULL, ?)
                """,
                (self.bot_id, initial_balance_usd, initial_balance_usd, initial_balance_usd, initial_balance_usd, now),
            )
            await self._conn.commit()
        await self.verify_accounting()

    async def _run_safe_migrations(self) -> None:
        """Idempotent additive schema migrations (preserves all existing rows)."""
        assert self._conn is not None
        rows = await (await self._conn.execute("PRAGMA table_info(positions)")).fetchall()
        existing = {str(r["name"]) for r in rows}
        additions = (
            ("sharp_fair_entry", "REAL"),
            ("sharp_fair_close", "REAL"),
            ("sharp_close_captured_at", "TEXT"),
            ("clv_prob_diff", "REAL"),
        )
        for col, col_type in additions:
            if col not in existing:
                await self._conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {col_type}")
                logger.info("DB migration applied: ALTER TABLE positions ADD COLUMN %s %s", col, col_type)
        # Backfill sharp_fair_entry on historical rows where missing
        await self._conn.execute(
            "UPDATE positions SET sharp_fair_entry = fair_prob WHERE sharp_fair_entry IS NULL"
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "DB not connected"
        return self._conn

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO bot_meta (bot_id, meta_key, meta_value)
            VALUES (?, ?, ?)
            ON CONFLICT(bot_id, meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (self.bot_id, key, value),
        )
        await self.conn.commit()

    async def get_meta(self, key: str, default: str = "") -> str:
        row = await (
            await self.conn.execute(
                "SELECT meta_value FROM bot_meta WHERE bot_id = ? AND meta_key = ?",
                (self.bot_id, key),
            )
        ).fetchone()
        return str(row["meta_value"]) if row else default

    async def get_state(self) -> BotState:
        row = await (
            await self.conn.execute("SELECT * FROM bots_state WHERE bot_id = ?", (self.bot_id,))
        ).fetchone()
        assert row is not None
        return BotState(
            bot_id=str(row["bot_id"]),
            initial_balance_usd=float(row["initial_balance_usd"]),
            cash_usd=float(row["cash_usd"]),
            peak_equity_usd=float(row["peak_equity_usd"]),
            daily_start_equity_usd=float(row["daily_start_equity_usd"]),
            is_active=bool(row["is_active"]),
            pause_reason=row["pause_reason"],
            updated_at=str(row["updated_at"]),
        )

    async def set_active(self, is_active: bool, pause_reason: str | None = None) -> None:
        await self.conn.execute(
            "UPDATE bots_state SET is_active = ?, pause_reason = ?, updated_at = ? WHERE bot_id = ?",
            (1 if is_active else 0, pause_reason, utc_now_iso(), self.bot_id),
        )
        await self.conn.commit()

    async def update_watermarks(self, equity_usd: float, today_key: str) -> None:
        st = await self.get_state()
        last_reset = await self.get_meta("daily_reset_date")
        new_peak = max(st.peak_equity_usd, equity_usd)
        new_daily = equity_usd if last_reset != today_key else st.daily_start_equity_usd
        await self.conn.execute(
            "UPDATE bots_state SET peak_equity_usd = ?, daily_start_equity_usd = ?, updated_at = ? WHERE bot_id = ?",
            (new_peak, new_daily, utc_now_iso(), self.bot_id),
        )
        if last_reset != today_key:
            await self.conn.execute(
                """
                INSERT INTO bot_meta (bot_id, meta_key, meta_value)
                VALUES (?, 'daily_reset_date', ?)
                ON CONFLICT(bot_id, meta_key) DO UPDATE SET meta_value = excluded.meta_value
                """,
                (self.bot_id, today_key),
            )
        await self.conn.commit()

    async def get_open_positions(self) -> list[OpenPosition]:
        rows = await (
            await self.conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? AND status = 'OPEN' ORDER BY start_time_utc ASC, id ASC",
                (self.bot_id,),
            )
        ).fetchall()
        return [
            OpenPosition(
                id=int(r["id"]),
                bot_id=str(r["bot_id"]),
                condition_id=str(r["condition_id"]),
                event_slug=str(r["event_slug"]),
                question=str(r["question"]),
                sport=str(r["sport"]),
                league=str(r["league"]),
                match_title=str(r["match_title"]),
                home_team=str(r["home_team"]),
                away_team=str(r["away_team"]),
                start_time_utc=str(r["start_time_utc"]),
                outcome=str(r["outcome"]),
                token_id=str(r["token_id"]),
                odds_provider=str(r["odds_provider"]),
                sharp_book=str(r["sharp_book"]),
                sharp_decimal_odds=float(r["sharp_decimal_odds"]),
                overround=float(r["overround"]),
                fair_prob=float(r["fair_prob"]),
                entry_vwap=float(r["entry_vwap"]),
                effective_price=float(r["effective_price"]),
                edge_at_entry=float(r["edge_at_entry"]),
                shares=float(r["shares"]),
                cost_usd=float(r["cost_usd"]),
                fee_usd=float(r["fee_usd"]),
                opened_at=str(r["opened_at"]),
                sharp_fair_entry=float(r["sharp_fair_entry"]) if r["sharp_fair_entry"] is not None else None,
                sharp_fair_close=float(r["sharp_fair_close"]) if r["sharp_fair_close"] is not None else None,
                sharp_close_captured_at=str(r["sharp_close_captured_at"])
                if r["sharp_close_captured_at"] is not None
                else None,
                clv_prob_diff=float(r["clv_prob_diff"]) if r["clv_prob_diff"] is not None else None,
            )
            for r in rows
        ]

    async def has_open_condition(self, condition_id: str) -> bool:
        row = await (
            await self.conn.execute(
                "SELECT 1 FROM positions WHERE bot_id = ? AND condition_id = ? AND status = 'OPEN' LIMIT 1",
                (self.bot_id, condition_id),
            )
        ).fetchone()
        return row is not None

    async def has_open_event(self, event_slug: str) -> bool:
        """Prevent duplicate or opposite legs on the same sports match across scan cycles."""
        if not event_slug:
            return False
        row = await (
            await self.conn.execute(
                "SELECT 1 FROM positions WHERE bot_id = ? AND event_slug = ? AND status = 'OPEN' LIMIT 1",
                (self.bot_id, event_slug),
            )
        ).fetchone()
        return row is not None

    async def update_position_clv(
        self,
        position_id: int,
        sharp_fair_close: float,
        captured_at: str | None = None,
    ) -> float | None:
        """Persist closing sharp fair probability and compute CLV = sharp_fair_close - sharp_fair_entry."""
        row = await (
            await self.conn.execute(
                "SELECT sharp_fair_entry, fair_prob FROM positions WHERE id = ? AND bot_id = ?",
                (position_id, self.bot_id),
            )
        ).fetchone()
        if row is None:
            return None
        entry_fair = float(row["sharp_fair_entry"] if row["sharp_fair_entry"] is not None else row["fair_prob"])
        close_val = round(float(sharp_fair_close), 4)
        clv_diff = round(close_val - entry_fair, 4)
        ts = captured_at or utc_now_iso()
        await self.conn.execute(
            """
            UPDATE positions
               SET sharp_fair_entry = COALESCE(sharp_fair_entry, fair_prob),
                   sharp_fair_close = ?,
                   sharp_close_captured_at = ?,
                   clv_prob_diff = ?
             WHERE id = ? AND bot_id = ?
            """,
            (close_val, ts, clv_diff, position_id, self.bot_id),
        )
        await self.conn.commit()
        return clv_diff

    async def get_open_cost_usd(self) -> float:
        row = await (
            await self.conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS tot FROM positions WHERE bot_id = ? AND status = 'OPEN'",
                (self.bot_id,),
            )
        ).fetchone()
        return float(row["tot"]) if row else 0.0

    async def get_daily_realized_pnl_usd(self, today_prefix: str) -> float:
        row = await (
            await self.conn.execute(
                """
                SELECT COALESCE(SUM(pnl_usd), 0.0) AS tot
                  FROM trades_log
                 WHERE bot_id = ? AND action IN ('RESOLVE', 'SELL') AND timestamp LIKE ?
                """,
                (self.bot_id, f"{today_prefix}%"),
            )
        ).fetchone()
        return float(row["tot"]) if row else 0.0

    async def open_position(
        self,
        *,
        condition_id: str,
        event_slug: str,
        question: str,
        sport: str,
        league: str,
        match_title: str,
        home_team: str,
        away_team: str,
        start_time_utc: str,
        outcome: str,
        token_id: str,
        odds_provider: str,
        sharp_book: str,
        sharp_decimal_odds: float,
        overround: float,
        fair_prob: float,
        entry_vwap: float,
        effective_price: float,
        edge_at_entry: float,
        shares: float,
        cost_usd: float,
        fee_usd: float,
        note: str = "",
    ) -> int:
        now = utc_now_iso()
        st = await self.get_state()
        if cost_usd > st.cash_usd + 1e-6:
            raise ValueError(f"insufficient_cash:{cost_usd}>{st.cash_usd}")

        new_cash = st.cash_usd - cost_usd
        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (new_cash, now, self.bot_id),
        )
        cur = await self.conn.execute(
            """
            INSERT INTO positions (
                bot_id, condition_id, event_slug, question, sport, league, match_title,
                home_team, away_team, start_time_utc, outcome, token_id, odds_provider,
                sharp_book, sharp_decimal_odds, overround, fair_prob, sharp_fair_entry, entry_vwap,
                effective_price, edge_at_entry, shares, cost_usd, fee_usd, status, opened_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (
                self.bot_id, condition_id, event_slug, question, sport, league, match_title,
                home_team, away_team, start_time_utc, outcome, token_id, odds_provider,
                sharp_book, sharp_decimal_odds, overround, fair_prob, fair_prob, entry_vwap,
                effective_price, edge_at_entry, shares, cost_usd, fee_usd, now,
            ),
        )
        pos_id = int(cur.lastrowid)
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, sport, league, match_title,
                start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround,
                fair_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                self.bot_id, now, condition_id, question, sport, league, match_title,
                start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround,
                fair_prob, entry_vwap, edge_at_entry, cost_usd, shares, fee_usd, note,
            ),
        )
        await self.conn.commit()
        await self.verify_accounting()
        return pos_id

    async def resolve_position(
        self,
        pos: OpenPosition,
        payout_per_share: float,
        source: str = "clob",
    ) -> tuple[float, float]:
        now = utc_now_iso()
        payout_usd = max(0.0, pos.shares * payout_per_share)
        pnl_usd = payout_usd - pos.cost_usd
        st = await self.get_state()
        new_cash = st.cash_usd + payout_usd

        await self.conn.execute(
            "UPDATE bots_state SET cash_usd = ?, updated_at = ? WHERE bot_id = ?",
            (new_cash, now, self.bot_id),
        )
        await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED', exit_price = ?, payout_usd = ?, pnl_usd = ?, closed_at = ?
             WHERE id = ? AND bot_id = ?
            """,
            (payout_per_share, payout_usd, pnl_usd, now, pos.id, self.bot_id),
        )
        res_tag = "WIN" if payout_per_share > 0.5 else "LOSS"
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, sport, league, match_title,
                start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround,
                fair_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
            """,
            (
                self.bot_id, now, pos.condition_id, pos.question, pos.sport, pos.league, pos.match_title,
                pos.start_time_utc, pos.outcome, pos.token_id, pos.sharp_book, pos.sharp_decimal_odds,
                pos.overround, pos.fair_prob, payout_per_share, pos.edge_at_entry, payout_usd,
                pos.shares, pnl_usd, f"resolved_{source} ({res_tag})",
            ),
        )
        await self.conn.commit()
        await self.verify_accounting()
        return payout_usd, pnl_usd

    async def log_skip(
        self,
        *,
        action: str,
        condition_id: str = "",
        question: str = "",
        sport: str = "",
        league: str = "",
        match_title: str = "",
        start_time_utc: str = "",
        outcome: str = "",
        token_id: str = "",
        sharp_book: str = "",
        sharp_decimal_odds: float | None = None,
        overround: float | None = None,
        fair_prob: float | None = None,
        market_vwap: float | None = None,
        net_edge: float | None = None,
        note: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO trades_log (
                bot_id, timestamp, action, condition_id, question, sport, league, match_title,
                start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds, overround,
                fair_prob, market_vwap, net_edge, size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 0.0, NULL, ?)
            """,
            (
                self.bot_id, utc_now_iso(), action, condition_id, question, sport, league,
                match_title, start_time_utc, outcome, token_id, sharp_book, sharp_decimal_odds,
                overround, fair_prob, market_vwap, net_edge, note,
            ),
        )
        await self.conn.commit()

    async def verify_accounting(self) -> bool:
        st = await self.get_state()
        open_cost = await self.get_open_cost_usd()
        row = await (
            await self.conn.execute(
                "SELECT COALESCE(SUM(pnl_usd), 0.0) AS tot FROM positions WHERE bot_id = ? AND status != 'OPEN' AND pnl_usd IS NOT NULL",
                (self.bot_id,),
            )
        ).fetchone()
        realized_pnl = float(row["tot"]) if row else 0.0
        expected_eq = st.initial_balance_usd + realized_pnl
        actual_eq = st.cash_usd + open_cost
        ok = abs(actual_eq - expected_eq) <= 0.02
        await self.set_meta("accounting_ok", "1" if ok else "0")
        if not ok:
            logger.error(
                "ACCOUNTING MISMATCH: actual_eq=%.4f != expected_eq=%.4f (cash=%.4f, open=%.4f, realized=%.4f)",
                actual_eq, expected_eq, st.cash_usd, open_cost, realized_pnl,
            )
        return ok

    async def get_stats_summary(self) -> dict[str, Any]:
        rows = await (
            await self.conn.execute(
                "SELECT action, COUNT(*) AS cnt FROM trades_log WHERE bot_id = ? GROUP BY action",
                (self.bot_id,),
            )
        ).fetchall()
        return {str(r["action"]): int(r["cnt"]) for r in rows}

    async def save_scan_summary(self, summary: dict[str, Any]) -> None:
        now = utc_now_iso()
        await self.set_meta("last_scan_at", now)
        await self.set_meta("last_scan_summary_json", json.dumps(summary, ensure_ascii=False))
