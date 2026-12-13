from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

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
    daily_realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    llm_calls_today INTEGER NOT NULL DEFAULT 0,
    llm_tokens_in_today INTEGER NOT NULL DEFAULT 0,
    llm_tokens_out_today INTEGER NOT NULL DEFAULT 0,
    llm_cost_today_usd REAL NOT NULL DEFAULT 0.0,
    articles_scanned_today INTEGER NOT NULL DEFAULT 0,
    day_key TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    pause_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_articles (
    article_hash TEXT PRIMARY KEY,
    title_hash TEXT NOT NULL,
    url TEXT NOT NULL,
    guid TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT,
    seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_seen_articles_title_hash
    ON seen_articles(title_hash);
CREATE INDEX IF NOT EXISTS idx_seen_articles_url
    ON seen_articles(url);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    question TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    news_title TEXT NOT NULL,
    news_url TEXT NOT NULL,
    news_source TEXT NOT NULL,
    adjusted_prob REAL NOT NULL,
    entry_vwap REAL NOT NULL,
    effective_price REAL NOT NULL,
    edge_at_entry REAL NOT NULL,
    shares REAL NOT NULL,
    cost_usd REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,
    exit_price REAL,
    pnl_usd REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_bot_status
    ON positions(bot_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_bot_cond
    ON positions(bot_id, condition_id, status);

CREATE TABLE IF NOT EXISTS signals_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    question TEXT NOT NULL,
    side TEXT,
    event_type TEXT,
    news_source TEXT,
    news_title TEXT,
    news_url TEXT,
    stage1_prob REAL,
    stage1_confidence REAL,
    adjusted_prob REAL,
    market_vwap REAL,
    effective_price REAL,
    net_edge REAL,
    size_usd REAL,
    shares REAL,
    fee_usd REAL,
    pnl_usd REAL,
    summary_ru TEXT,
    rule_check TEXT,
    skeptic_note_ru TEXT,
    risk_flags_json TEXT,
    grounding_urls_json TEXT,
    model_name TEXT,
    tokens_in INTEGER DEFAULT 0,
    tokens_out INTEGER DEFAULT 0,
    est_cost_usd REAL DEFAULT 0.0,
    latency_ms INTEGER DEFAULT 0,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_signals_bot_ts
    ON signals_log(bot_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_signals_bot_action
    ON signals_log(bot_id, action);

CREATE TABLE IF NOT EXISTS market_cooldowns (
    bot_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, condition_id)
);

CREATE TABLE IF NOT EXISTS bot_meta (
    bot_id TEXT NOT NULL,
    meta_key TEXT NOT NULL,
    meta_value TEXT NOT NULL,
    PRIMARY KEY (bot_id, meta_key)
);
"""


class NewsDB:
    """Async SQLite (WAL mode) persistence for poly_news paper trading simulator."""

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
            raise RuntimeError("NewsDB not connected. Call connect() first.")
        return self._conn

    # ------------------------------------------------------------------
    # Bot state, daily counters & metadata
    # ------------------------------------------------------------------
    async def init_bot_state(self, bot_id: str, initial_balance_usd: float, day_key: str) -> dict[str, Any]:
        row = await self.get_bot_state(bot_id)
        if row is not None:
            return row
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO bots_state (
                bot_id, initial_balance_usd, cash_usd, peak_equity_usd,
                daily_start_equity_usd, daily_realized_pnl_usd,
                llm_calls_today, llm_tokens_in_today, llm_tokens_out_today,
                llm_cost_today_usd, articles_scanned_today, day_key,
                is_active, pause_reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0.0, 0, 0, 0, 0.0, 0, ?, 1, NULL, ?)
            """,
            (
                bot_id,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                initial_balance_usd,
                day_key,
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

    async def ensure_day_rollover(
        self,
        bot_id: str,
        current_day_key: str,
        current_realized_equity_usd: float,
    ) -> bool:
        state = await self.get_bot_state(bot_id)
        if state is None:
            return False
        if str(state.get("day_key") or "") == current_day_key:
            return False

        # Auto-resume ONLY if paused exclusively due to previous day's LLM call budget
        pause_reason = str(state.get("pause_reason") or "")
        is_active = int(state.get("is_active", 1))
        new_active = is_active
        new_reason = state.get("pause_reason")
        if is_active == 0 and pause_reason.startswith("LLM_DAILY_LIMIT"):
            new_active = 1
            new_reason = None

        await self.conn.execute(
            """
            UPDATE bots_state
               SET day_key = ?,
                   daily_start_equity_usd = ?,
                   daily_realized_pnl_usd = 0.0,
                   llm_calls_today = 0,
                   llm_tokens_in_today = 0,
                   llm_tokens_out_today = 0,
                   llm_cost_today_usd = 0.0,
                   articles_scanned_today = 0,
                   is_active = ?,
                   pause_reason = ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (
                current_day_key,
                float(current_realized_equity_usd),
                new_active,
                new_reason,
                utc_now_iso(),
                bot_id,
            ),
        )
        await self.conn.commit()
        return True

    async def update_peak_equity(self, bot_id: str, peak_equity_usd: float) -> None:
        await self.conn.execute(
            "UPDATE bots_state SET peak_equity_usd = ?, updated_at = ? WHERE bot_id = ?",
            (float(peak_equity_usd), utc_now_iso(), bot_id),
        )
        await self.conn.commit()

    async def increment_articles_scanned(self, bot_id: str, count: int) -> None:
        if count <= 0:
            return
        await self.conn.execute(
            """
            UPDATE bots_state
               SET articles_scanned_today = articles_scanned_today + ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (int(count), utc_now_iso(), bot_id),
        )
        await self.conn.commit()

    async def record_llm_usage(
        self,
        bot_id: str,
        *,
        calls: int = 1,
        tokens_in: int = 0,
        tokens_out: int = 0,
        est_cost_usd: float = 0.0,
    ) -> int:
        """Atomically increment daily LLM counters and return updated `llm_calls_today`."""
        await self.conn.execute(
            """
            UPDATE bots_state
               SET llm_calls_today = llm_calls_today + ?,
                   llm_tokens_in_today = llm_tokens_in_today + ?,
                   llm_tokens_out_today = llm_tokens_out_today + ?,
                   llm_cost_today_usd = llm_cost_today_usd + ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (
                int(calls),
                int(tokens_in),
                int(tokens_out),
                float(est_cost_usd),
                utc_now_iso(),
                bot_id,
            ),
        )
        await self.conn.commit()
        state = await self.get_bot_state(bot_id)
        return int(state["llm_calls_today"]) if state else 0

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
    # Seen articles deduplication
    # ------------------------------------------------------------------
    async def count_seen_articles(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) AS cnt FROM seen_articles") as cur:
            row = await cur.fetchone()
            return int(row["cnt"]) if row else 0

    async def is_article_seen(self, article_hash: str, title_hash: str, url: str) -> bool:
        if url:
            async with self.conn.execute(
                """
                SELECT 1 FROM seen_articles
                 WHERE article_hash = ? OR title_hash = ? OR url = ?
                 LIMIT 1
                """,
                (article_hash, title_hash, url),
            ) as cur:
                return (await cur.fetchone()) is not None
        async with self.conn.execute(
            """
            SELECT 1 FROM seen_articles
             WHERE article_hash = ? OR title_hash = ?
             LIMIT 1
            """,
            (article_hash, title_hash),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def mark_articles_seen(self, rows: Sequence[tuple[str, str, str, str, str, str, str | None]]) -> int:
        """Batch-insert tuples `(article_hash, title_hash, url, guid, source, title, published_at)`."""
        if not rows:
            return 0
        now = utc_now_iso()
        await self.conn.executemany(
            """
            INSERT OR IGNORE INTO seen_articles (
                article_hash, title_hash, url, guid, source, title, published_at, seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], now) for r in rows],
        )
        await self.conn.commit()
        return len(rows)

    # ------------------------------------------------------------------
    # Market cooldowns (45 min)
    # ------------------------------------------------------------------
    async def is_market_on_cooldown(
        self,
        bot_id: str,
        condition_id: str,
        cooldown_minutes: int,
        now_utc: datetime | None = None,
    ) -> bool:
        now = now_utc or datetime.now(timezone.utc)
        async with self.conn.execute(
            "SELECT last_checked_at FROM market_cooldowns WHERE bot_id = ? AND condition_id = ?",
            (bot_id, condition_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
        try:
            last_dt = datetime.fromisoformat(str(row["last_checked_at"]))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        return (now - last_dt) < timedelta(minutes=cooldown_minutes)

    async def set_market_cooldown(
        self,
        bot_id: str,
        condition_id: str,
        now_utc: datetime | None = None,
    ) -> None:
        ts = (now_utc or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        await self.conn.execute(
            """
            INSERT INTO market_cooldowns (bot_id, condition_id, last_checked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(bot_id, condition_id) DO UPDATE SET last_checked_at = excluded.last_checked_at
            """,
            (bot_id, condition_id, ts),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Positions & Trade execution logs
    # ------------------------------------------------------------------
    async def get_open_positions(self, bot_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             ORDER BY opened_at DESC, id DESC
            """,
            (bot_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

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

    async def get_total_open_exposure_usd(self, bot_id: str) -> float:
        async with self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total_cost FROM positions WHERE bot_id = ? AND status = 'OPEN'",
            (bot_id,),
        ) as cur:
            row = await cur.fetchone()
            return float(row["total_cost"] or 0.0) if row else 0.0

    async def log_signal(
        self,
        *,
        bot_id: str,
        action: str,
        condition_id: str,
        question: str,
        side: str | None = None,
        event_type: str | None = None,
        news_source: str | None = None,
        news_title: str | None = None,
        news_url: str | None = None,
        stage1_prob: float | None = None,
        stage1_confidence: float | None = None,
        adjusted_prob: float | None = None,
        market_vwap: float | None = None,
        effective_price: float | None = None,
        net_edge: float | None = None,
        size_usd: float | None = None,
        shares: float | None = None,
        fee_usd: float | None = None,
        pnl_usd: float | None = None,
        summary_ru: str | None = None,
        rule_check: str | None = None,
        skeptic_note_ru: str | None = None,
        risk_flags: Sequence[str] | None = None,
        grounding_urls: Sequence[str] | None = None,
        model_name: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        est_cost_usd: float = 0.0,
        latency_ms: int = 0,
        note: str = "",
    ) -> int:
        now = utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO signals_log (
                bot_id, timestamp, action, condition_id, question, side, event_type,
                news_source, news_title, news_url,
                stage1_prob, stage1_confidence, adjusted_prob,
                market_vwap, effective_price, net_edge,
                size_usd, shares, fee_usd, pnl_usd,
                summary_ru, rule_check, skeptic_note_ru,
                risk_flags_json, grounding_urls_json,
                model_name, tokens_in, tokens_out, est_cost_usd, latency_ms, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bot_id,
                now,
                action,
                condition_id,
                question,
                side,
                event_type,
                news_source,
                news_title,
                news_url,
                stage1_prob,
                stage1_confidence,
                adjusted_prob,
                market_vwap,
                effective_price,
                net_edge,
                size_usd,
                shares,
                fee_usd,
                pnl_usd,
                summary_ru,
                rule_check,
                skeptic_note_ru,
                json.dumps(list(risk_flags or []), ensure_ascii=False),
                json.dumps(list(grounding_urls or []), ensure_ascii=False),
                model_name,
                int(tokens_in),
                int(tokens_out),
                float(est_cost_usd),
                int(latency_ms),
                note,
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def open_position_and_log_buy(
        self,
        *,
        bot_id: str,
        condition_id: str,
        event_slug: str,
        question: str,
        side: str,
        token_id: str,
        event_type: str,
        news_title: str,
        news_url: str,
        news_source: str,
        stage1_prob: float,
        stage1_confidence: float,
        adjusted_prob: float,
        entry_vwap: float,
        effective_price: float,
        net_edge: float,
        shares: float,
        cost_usd: float,
        fee_usd: float,
        summary_ru: str,
        rule_check: str,
        skeptic_note_ru: str,
        risk_flags: Sequence[str],
        grounding_urls: Sequence[str],
        model_name: str,
        tokens_in: int,
        tokens_out: int,
        est_cost_usd: float,
        latency_ms: int,
        note: str = "",
    ) -> tuple[int, float]:
        """Atomically debit cash, open position, and log BUY in signals_log."""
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
                bot_id, condition_id, event_slug, question, side, token_id,
                event_type, news_title, news_url, news_source,
                adjusted_prob, entry_vwap, effective_price, edge_at_entry,
                shares, cost_usd, fee_usd, status, exit_price, pnl_usd,
                opened_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, NULL, ?, NULL)
            """,
            (
                bot_id,
                condition_id,
                event_slug,
                question,
                side,
                token_id,
                event_type,
                news_title,
                news_url,
                news_source,
                adjusted_prob,
                entry_vwap,
                effective_price,
                net_edge,
                shares,
                cost_usd,
                fee_usd,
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
            INSERT INTO signals_log (
                bot_id, timestamp, action, condition_id, question, side, event_type,
                news_source, news_title, news_url,
                stage1_prob, stage1_confidence, adjusted_prob,
                market_vwap, effective_price, net_edge,
                size_usd, shares, fee_usd, pnl_usd,
                summary_ru, rule_check, skeptic_note_ru,
                risk_flags_json, grounding_urls_json,
                model_name, tokens_in, tokens_out, est_cost_usd, latency_ms, note
            ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bot_id,
                now,
                condition_id,
                question,
                side,
                event_type,
                news_source,
                news_title,
                news_url,
                stage1_prob,
                stage1_confidence,
                adjusted_prob,
                entry_vwap,
                effective_price,
                net_edge,
                cost_usd,
                shares,
                fee_usd,
                summary_ru,
                rule_check,
                skeptic_note_ru,
                json.dumps(list(risk_flags), ensure_ascii=False),
                json.dumps(list(grounding_urls), ensure_ascii=False),
                model_name,
                int(tokens_in),
                int(tokens_out),
                float(est_cost_usd),
                int(latency_ms),
                note,
            ),
        )
        await self.conn.commit()
        return pos_id, cash_after

    async def close_position_resolve(
        self,
        *,
        bot_id: str,
        position: dict[str, Any],
        settlement_price: float,
        note: str = "",
    ) -> tuple[float, float, float]:
        """Close OPEN position via Gamma expiration (0% fee). Returns (payout_usd, pnl_usd, cash_after)."""
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        payout_usd = shares * settlement_price
        pnl_usd = payout_usd - cost_usd

        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) + payout_usd
        daily_pnl_after = float(state["daily_realized_pnl_usd"]) + pnl_usd

        await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED_RESOLVED',
                   exit_price = ?,
                   pnl_usd = ?,
                   closed_at = ?
             WHERE id = ? AND status = 'OPEN'
            """,
            (settlement_price, pnl_usd, now, int(position["id"])),
        )
        await self.conn.execute(
            """
            UPDATE bots_state
               SET cash_usd = ?,
                   daily_realized_pnl_usd = ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (cash_after, daily_pnl_after, now, bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO signals_log (
                bot_id, timestamp, action, condition_id, question, side, event_type,
                news_source, news_title, news_url, adjusted_prob, market_vwap,
                size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'RESOLVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
            """,
            (
                bot_id,
                now,
                position["condition_id"],
                position["question"],
                position["side"],
                position["event_type"],
                position["news_source"],
                position["news_title"],
                position["news_url"],
                float(position["adjusted_prob"]),
                settlement_price,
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
        sell_vwap: float,
        net_proceeds_usd: float,
        fee_usd: float,
        note: str = "",
    ) -> tuple[float, float, float]:
        """Close OPEN STRONG_CATALYST position via Take-Profit on live bids. Returns (net_proceeds, pnl_usd, cash_after)."""
        now = utc_now_iso()
        shares = float(position["shares"])
        cost_usd = float(position["cost_usd"])
        pnl_usd = net_proceeds_usd - cost_usd

        state = await self.get_bot_state(bot_id)
        if state is None:
            raise RuntimeError(f"Bot state not initialized for {bot_id}")
        cash_after = float(state["cash_usd"]) + net_proceeds_usd
        daily_pnl_after = float(state["daily_realized_pnl_usd"]) + pnl_usd

        await self.conn.execute(
            """
            UPDATE positions
               SET status = 'CLOSED_TP',
                   exit_price = ?,
                   pnl_usd = ?,
                   closed_at = ?
             WHERE id = ? AND status = 'OPEN'
            """,
            (sell_vwap, pnl_usd, now, int(position["id"])),
        )
        await self.conn.execute(
            """
            UPDATE bots_state
               SET cash_usd = ?,
                   daily_realized_pnl_usd = ?,
                   updated_at = ?
             WHERE bot_id = ?
            """,
            (cash_after, daily_pnl_after, now, bot_id),
        )
        await self.conn.execute(
            """
            INSERT INTO signals_log (
                bot_id, timestamp, action, condition_id, question, side, event_type,
                news_source, news_title, news_url, adjusted_prob, market_vwap,
                size_usd, shares, fee_usd, pnl_usd, note
            ) VALUES (?, ?, 'TAKE_PROFIT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bot_id,
                now,
                position["condition_id"],
                position["question"],
                position["side"],
                position["event_type"],
                position["news_source"],
                position["news_title"],
                position["news_url"],
                float(position["adjusted_prob"]),
                sell_vwap,
                net_proceeds_usd,
                shares,
                fee_usd,
                pnl_usd,
                note,
            ),
        )
        await self.conn.commit()
        return net_proceeds_usd, pnl_usd, cash_after

    # ------------------------------------------------------------------
    # Analytics & Reporting (/stats, /last, daily summary)
    # ------------------------------------------------------------------
    async def get_last_llm_signals(self, bot_id: str, limit: int = 5) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM signals_log
             WHERE bot_id = ?
               AND model_name IS NOT NULL
               AND model_name != ''
             ORDER BY id DESC
             LIMIT ?
            """,
            (bot_id, int(limit)),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_stats(self, bot_id: str) -> dict[str, Any]:
        # Action counts
        async with self.conn.execute(
            """
            SELECT action, COUNT(*) AS cnt, COALESCE(SUM(est_cost_usd), 0.0) AS llm_cost
              FROM signals_log
             WHERE bot_id = ?
             GROUP BY action
            """,
            (bot_id,),
        ) as cur:
            action_rows = await cur.fetchall()

        action_counts = {str(r["action"]): int(r["cnt"]) for r in action_rows}
        total_llm_cost = sum(float(r["llm_cost"] or 0.0) for r in action_rows)

        # Closed positions summary overall and by event_type
        async with self.conn.execute(
            """
            SELECT event_type,
                   status,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END) AS losses,
                   COALESCE(SUM(pnl_usd), 0.0) AS total_pnl,
                   COALESCE(SUM(cost_usd), 0.0) AS total_cost
              FROM positions
             WHERE bot_id = ? AND status != 'OPEN'
             GROUP BY event_type, status
            """,
            (bot_id,),
        ) as cur:
            closed_rows = await cur.fetchall()

        by_type: dict[str, dict[str, Any]] = {
            "CONFIRMED_RESOLUTION": {"closed": 0, "wins": 0, "losses": 0, "pnl": 0.0, "cost": 0.0},
            "STRONG_CATALYST": {"closed": 0, "wins": 0, "losses": 0, "pnl": 0.0, "cost": 0.0},
        }
        total_closed = 0
        total_wins = 0
        total_losses = 0
        total_realized_pnl = 0.0
        tp_closes = 0
        resolve_closes = 0

        for r in closed_rows:
            et = str(r["event_type"] or "")
            st = str(r["status"] or "")
            cnt = int(r["cnt"] or 0)
            wins = int(r["wins"] or 0)
            losses = int(r["losses"] or 0)
            pnl = float(r["total_pnl"] or 0.0)
            cost = float(r["total_cost"] or 0.0)

            total_closed += cnt
            total_wins += wins
            total_losses += losses
            total_realized_pnl += pnl
            if st == "CLOSED_TP":
                tp_closes += cnt
            elif st == "CLOSED_RESOLVED":
                resolve_closes += cnt

            if et not in by_type:
                by_type[et] = {"closed": 0, "wins": 0, "losses": 0, "pnl": 0.0, "cost": 0.0}
            by_type[et]["closed"] += cnt
            by_type[et]["wins"] += wins
            by_type[et]["losses"] += losses
            by_type[et]["pnl"] += pnl
            by_type[et]["cost"] += cost

        # Open count by event_type
        async with self.conn.execute(
            """
            SELECT event_type, COUNT(*) AS cnt
              FROM positions
             WHERE bot_id = ? AND status = 'OPEN'
             GROUP BY event_type
            """,
            (bot_id,),
        ) as cur:
            open_rows = await cur.fetchall()
        open_by_type = {str(r["event_type"]): int(r["cnt"]) for r in open_rows}

        return {
            "action_counts": action_counts,
            "total_llm_cost_usd": total_llm_cost,
            "total_closed": total_closed,
            "total_wins": total_wins,
            "total_losses": total_losses,
            "winrate_pct": (total_wins / total_closed * 100.0) if total_closed > 0 else 0.0,
            "total_realized_pnl_usd": total_realized_pnl,
            "tp_closes": tp_closes,
            "resolve_closes": resolve_closes,
            "by_type": by_type,
            "open_by_type": open_by_type,
        }
