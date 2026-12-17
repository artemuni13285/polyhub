"""Dedicated SQLite store for periodic real Mark-to-Market (MTM) snapshots.

Writes strictly inside the dashboard's own :rw data volume (`/app/data/mtm_history.db`,
WAL mode, busy_timeout, chmod 0600). Never writes to any trading bot database.
Enforces strict `env='paper'|'live'` isolation and `micro_live_only` portfolio scoping.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .registry import BASE_DIR, normalize_env

DEFAULT_MTM_DB_PATH = BASE_DIR / "data" / "mtm_history.db"
DEFAULT_RETENTION_DAYS = 90
DEFAULT_RECORD_INTERVAL_SECONDS = 600  # 10 minutes
MICRO_LIVE_MODES = frozenset({"MICRO_LIVE", "LIVE"})

try:
    _TOMSK_TZ = ZoneInfo("Asia/Tomsk")
except ZoneInfoNotFoundError:
    _TOMSK_TZ = timezone(timedelta(hours=7))


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        num = float(val)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def parse_utc_iso(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T00:00:00+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime | None = None) -> str:
    target = dt if dt is not None else datetime.now(timezone.utc)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_ts_utc(raw: str | datetime | None) -> str:
    if isinstance(raw, datetime):
        return format_utc_iso(raw)
    if isinstance(raw, str):
        parsed = parse_utc_iso(raw)
        if parsed is not None:
            return format_utc_iso(parsed)
    return format_utc_iso()


def _normalize_execution_mode(env_key: str, raw_mode: Any) -> str:
    if env_key == "paper":
        return "PAPER"
    mode = str(raw_mode or "").strip().upper()
    if not mode:
        return "LIVE_DRY_RUN"
    return mode


def _compact_mtm_series(
    points: list[dict[str, Any]],
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Keep full 10-min fidelity for last 48h while bounding older 90d payload size.

    Always preserves:
    - The very first snapshot (`points[0]`) so `first_mtm_ts` is always exact
    - Every raw point within the last 48 hours (exact `today`, `24h`, `<48h all`)
    - Last snapshot of each 6h UTC bucket for 48h..7d
    - Last snapshot of each `Asia/Tomsk` (UTC+7) day and each `UTC` day for >48h
    """
    if len(points) <= 320:
        return points

    ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_48h = ref_now - timedelta(hours=48)
    cutoff_7d = ref_now - timedelta(days=7)

    keep_indices: set[int] = {0, len(points) - 1}
    last_by_tomsk_day: dict[str, int] = {}
    last_by_utc_day: dict[str, int] = {}
    last_by_6h_bucket: dict[str, int] = {}

    for idx, pt in enumerate(points):
        dt = parse_utc_iso(pt.get("ts_utc"))
        if dt is None:
            continue
        if dt >= cutoff_48h:
            keep_indices.add(idx)
            continue
        tomsk_day = dt.astimezone(_TOMSK_TZ).strftime("%Y-%m-%d")
        utc_day = dt.strftime("%Y-%m-%d")
        last_by_tomsk_day[tomsk_day] = idx
        last_by_utc_day[utc_day] = idx
        if dt >= cutoff_7d:
            b6 = f"{utc_day}:{dt.hour // 6}"
            last_by_6h_bucket[b6] = idx

    keep_indices.update(last_by_tomsk_day.values())
    keep_indices.update(last_by_utc_day.values())
    keep_indices.update(last_by_6h_bucket.values())

    return [points[i] for i in sorted(keep_indices)]


class MtmHistoryStore:
    """SQLite-backed store for 10-minute real MTM snapshots per env and bot."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        if db_path is not None:
            self.db_path = Path(db_path)
        else:
            env_path = os.getenv("POLYHUB_MTM_DB_PATH", "").strip()
            self.db_path = Path(env_path) if env_path else DEFAULT_MTM_DB_PATH
        self.retention_days = max(1, int(retention_days))
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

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

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS bot_mtm_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts_utc TEXT NOT NULL,
                        env TEXT NOT NULL,
                        bot_id TEXT NOT NULL,
                        execution_mode TEXT NOT NULL,
                        realized_pnl REAL NOT NULL,
                        unrealized_mtm REAL NOT NULL,
                        total_mtm_pnl REAL NOT NULL,
                        equity_usd REAL NOT NULL,
                        cash_usd REAL NOT NULL,
                        open_cost_usd REAL NOT NULL,
                        open_count INTEGER NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_mtm_env_bot_ts
                        ON bot_mtm_snapshots (env, bot_id, ts_utc);
                    CREATE INDEX IF NOT EXISTS idx_bot_mtm_env_ts
                        ON bot_mtm_snapshots (env, ts_utc);
                    """
                )
                conn.commit()
            finally:
                conn.close()
            self._enforce_permissions()

    def record_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        ts_utc: str | datetime | None = None,
    ) -> int:
        """Persist one timestamped MTM row per bot present in `snapshot`."""
        if not isinstance(snapshot, dict):
            return 0
        bots = snapshot.get("bots")
        if not isinstance(bots, list) or not bots:
            return 0

        env_key = normalize_env(snapshot.get("env"))
        ts_iso = normalize_ts_utc(ts_utc if ts_utc is not None else snapshot.get("collected_at"))

        rows: list[tuple[Any, ...]] = []
        for bot in bots:
            if not isinstance(bot, dict):
                continue
            bot_id = str(bot.get("id") or "").strip()
            if not bot_id:
                continue
            metrics = bot.get("metrics")
            if not isinstance(metrics, dict):
                continue
            if bot.get("error") and not metrics:
                continue

            exec_mode = _normalize_execution_mode(env_key, bot.get("execution_mode"))
            realized_pnl = round(_safe_float(metrics.get("realized_pnl_usd")), 2)
            unrealized_mtm = round(_safe_float(metrics.get("unrealized_pnl_usd")), 2)
            total_mtm_pnl = round(realized_pnl + unrealized_mtm, 2)
            equity_usd = round(_safe_float(metrics.get("mtm_equity_usd")), 2)
            cash_usd = round(_safe_float(metrics.get("cash_usd")), 2)
            open_cost_usd = round(_safe_float(metrics.get("open_cost_usd")), 2)
            open_count = max(0, _safe_int(metrics.get("open_positions_count")))

            rows.append(
                (
                    ts_iso,
                    env_key,
                    bot_id,
                    exec_mode,
                    realized_pnl,
                    unrealized_mtm,
                    total_mtm_pnl,
                    equity_usd,
                    cash_usd,
                    open_cost_usd,
                    open_count,
                )
            )

        if not rows:
            return 0

        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT INTO bot_mtm_snapshots (
                        ts_utc, env, bot_id, execution_mode,
                        realized_pnl, unrealized_mtm, total_mtm_pnl,
                        equity_usd, cash_usd, open_cost_usd, open_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(env, bot_id, ts_utc) DO UPDATE SET
                        execution_mode = excluded.execution_mode,
                        realized_pnl = excluded.realized_pnl,
                        unrealized_mtm = excluded.unrealized_mtm,
                        total_mtm_pnl = excluded.total_mtm_pnl,
                        equity_usd = excluded.equity_usd,
                        cash_usd = excluded.cash_usd,
                        open_cost_usd = excluded.open_cost_usd,
                        open_count = excluded.open_count
                    """,
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
            self._enforce_permissions()
        return len(rows)

    def prune_older_than(
        self,
        days: int | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """Delete MTM snapshots older than `days` (default 90 days)."""
        keep_days = max(1, int(days if days is not None else self.retention_days))
        ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff_iso = format_utc_iso(ref_now - timedelta(days=keep_days))

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM bot_mtm_snapshots WHERE ts_utc < ?",
                    (cutoff_iso,),
                )
                deleted = int(cur.rowcount or 0)
                conn.commit()
            finally:
                conn.close()
            self._enforce_permissions()
        return deleted

    def _query_bot_history_conn(
        self,
        conn: sqlite3.Connection,
        env_key: str,
        bot_id: str,
        *,
        since_utc: str | None = None,
        compact: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if since_utc:
            rows = conn.execute(
                """
                SELECT ts_utc, realized_pnl, unrealized_mtm, total_mtm_pnl
                FROM bot_mtm_snapshots
                WHERE env = ? AND bot_id = ? AND ts_utc >= ?
                ORDER BY ts_utc ASC
                """,
                (env_key, bot_id, normalize_ts_utc(since_utc)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT ts_utc, realized_pnl, unrealized_mtm, total_mtm_pnl
                FROM bot_mtm_snapshots
                WHERE env = ? AND bot_id = ?
                ORDER BY ts_utc ASC
                """,
                (env_key, bot_id),
            ).fetchall()

        series = [
            {
                "ts_utc": str(r["ts_utc"]),
                "realized_pnl": round(_safe_float(r["realized_pnl"]), 2),
                "unrealized_mtm": round(_safe_float(r["unrealized_mtm"]), 2),
                "total_mtm_pnl": round(_safe_float(r["total_mtm_pnl"]), 2),
            }
            for r in rows
        ]
        return _compact_mtm_series(series, now_utc=now_utc) if compact else series

    def _query_portfolio_history_conn(
        self,
        conn: sqlite3.Connection,
        env_key: str,
        *,
        scope: str = "all",
        allowed_bot_ids: Sequence[str] | None = None,
        since_utc: str | None = None,
        compact: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["env = ?"]
        params: list[Any] = [env_key]

        if allowed_bot_ids is not None:
            clean_ids = [str(bid).strip() for bid in allowed_bot_ids if str(bid).strip()]
            if not clean_ids:
                return []
            placeholders = ", ".join("?" for _ in clean_ids)
            clauses.append(f"bot_id IN ({placeholders})")
            params.extend(clean_ids)

        if env_key == "live" and scope == "micro_live_only":
            clauses.append("UPPER(execution_mode) IN ('MICRO_LIVE', 'LIVE')")
        if since_utc:
            clauses.append("ts_utc >= ?")
            params.append(normalize_ts_utc(since_utc))

        where_sql = " AND ".join(clauses)
        rows = conn.execute(
            f"""
            SELECT
                ts_utc,
                SUM(realized_pnl) AS realized_pnl,
                SUM(unrealized_mtm) AS unrealized_mtm,
                SUM(total_mtm_pnl) AS total_mtm_pnl
            FROM bot_mtm_snapshots
            WHERE {where_sql}
            GROUP BY ts_utc
            ORDER BY ts_utc ASC
            """,
            params,
        ).fetchall()

        series: list[dict[str, Any]] = []
        for r in rows:
            realized = round(_safe_float(r["realized_pnl"]), 2)
            unreal = round(_safe_float(r["unrealized_mtm"]), 2)
            total = round(realized + unreal, 2)
            series.append(
                {
                    "ts_utc": str(r["ts_utc"]),
                    "realized_pnl": realized,
                    "unrealized_mtm": unreal,
                    "total_mtm_pnl": total,
                }
            )
        return _compact_mtm_series(series, now_utc=now_utc) if compact else series

    def get_bot_history(
        self,
        env: str,
        bot_id: str,
        *,
        since_utc: str | None = None,
        compact: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        env_key = normalize_env(env)
        with self._lock:
            conn = self._connect()
            try:
                return self._query_bot_history_conn(
                    conn,
                    env_key,
                    bot_id,
                    since_utc=since_utc,
                    compact=compact,
                    now_utc=now_utc,
                )
            finally:
                conn.close()

    def get_portfolio_history(
        self,
        env: str,
        *,
        scope: str = "all",
        allowed_bot_ids: Sequence[str] | None = None,
        since_utc: str | None = None,
        compact: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        env_key = normalize_env(env)
        with self._lock:
            conn = self._connect()
            try:
                return self._query_portfolio_history_conn(
                    conn,
                    env_key,
                    scope=scope,
                    allowed_bot_ids=allowed_bot_ids,
                    since_utc=since_utc,
                    compact=compact,
                    now_utc=now_utc,
                )
            finally:
                conn.close()

    def get_snapshot_histories(
        self,
        env: str,
        *,
        bot_ids: list[str],
        scope: str = "all",
        compact: bool = True,
        now_utc: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """Read portfolio and per-bot MTM histories in a single SQLite read session."""
        env_key = normalize_env(env)
        clean_bot_ids = [str(bid).strip() for bid in bot_ids if str(bid).strip()]
        with self._lock:
            conn = self._connect()
            try:
                portfolio = self._query_portfolio_history_conn(
                    conn,
                    env_key,
                    scope=scope,
                    allowed_bot_ids=clean_bot_ids,
                    compact=compact,
                    now_utc=now_utc,
                )
                per_bot: dict[str, list[dict[str, Any]]] = {}
                for bid in clean_bot_ids:
                    per_bot[bid] = self._query_bot_history_conn(
                        conn,
                        env_key,
                        bid,
                        compact=compact,
                        now_utc=now_utc,
                    )
                return portfolio, per_bot
            finally:
                conn.close()

    def count_rows(self, env: str | None = None) -> int:
        with self._lock:
            conn = self._connect()
            try:
                if env is not None:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM bot_mtm_snapshots WHERE env = ?",
                        (normalize_env(env),),
                    ).fetchone()
                else:
                    row = conn.execute("SELECT COUNT(*) AS cnt FROM bot_mtm_snapshots").fetchone()
                return int(row["cnt"] if row else 0)
            finally:
                conn.close()
