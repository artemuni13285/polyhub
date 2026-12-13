"""Local WAL-SQLite state store (poly_tg_hub/data/state.db) for cursors & notification prefs."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PREFS: dict[str, bool] = {
    "event_buy": True,
    "event_close": True,
    "event_kill_switch": True,  # Always locked ON
    "daily_summary": True,
    "bot_poly_copy": True,
    "bot_poly_weather": True,
    "bot_poly_crypto": True,
    "bot_poly_sport": True,
}

LOCKED_ON_PREFS = frozenset({"event_kill_switch"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class BotCursor:
    bot_id: str
    last_trade_id: int
    last_is_active: bool
    last_pause_reason: str | None
    updated_at: str


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS watcher_cursors (
    bot_id TEXT PRIMARY KEY,
    last_trade_id INTEGER NOT NULL DEFAULT 0,
    last_is_active INTEGER NOT NULL DEFAULT 1,
    last_pause_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_prefs (
    pref_key TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_meta (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);
"""


class HubStateDB:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._seed_default_prefs()

    def close(self) -> None:
        self._conn.close()

    def _seed_default_prefs(self) -> None:
        now = utc_now_iso()
        for key, default_val in DEFAULT_PREFS.items():
            self._conn.execute(
                """
                INSERT OR IGNORE INTO notification_prefs (pref_key, enabled, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, 1 if default_val else 0, now),
            )
        self._conn.commit()

    def get_prefs(self) -> dict[str, bool]:
        rows = self._conn.execute("SELECT pref_key, enabled FROM notification_prefs").fetchall()
        prefs = dict(DEFAULT_PREFS)
        for r in rows:
            k = str(r["pref_key"])
            prefs[k] = True if k in LOCKED_ON_PREFS else bool(r["enabled"])
        return prefs

    def toggle_pref(self, pref_key: str) -> dict[str, bool]:
        if pref_key in LOCKED_ON_PREFS:
            return self.get_prefs()
        prefs = self.get_prefs()
        if pref_key not in DEFAULT_PREFS:
            return prefs
        new_val = not prefs[pref_key]
        self._conn.execute(
            """
            INSERT INTO notification_prefs (pref_key, enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(pref_key) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
            """,
            (pref_key, 1 if new_val else 0, utc_now_iso()),
        )
        self._conn.commit()
        return self.get_prefs()

    def set_pref(self, pref_key: str, enabled: bool) -> dict[str, bool]:
        if pref_key in LOCKED_ON_PREFS:
            enabled = True
        if pref_key not in DEFAULT_PREFS:
            return self.get_prefs()
        self._conn.execute(
            """
            INSERT INTO notification_prefs (pref_key, enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(pref_key) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
            """,
            (pref_key, 1 if enabled else 0, utc_now_iso()),
        )
        self._conn.commit()
        return self.get_prefs()

    def should_notify_trade(self, bot_id: str, action: str) -> bool:
        prefs = self.get_prefs()
        if not prefs.get(f"bot_{bot_id}", True):
            return False
        act = action.strip().upper()
        if act == "BUY":
            return bool(prefs.get("event_buy", True))
        if act in ("RESOLVE", "SELL", "TAKE_PROFIT"):
            return bool(prefs.get("event_close", True))
        return False

    def get_cursor(self, bot_id: str) -> BotCursor | None:
        row = self._conn.execute(
            "SELECT * FROM watcher_cursors WHERE bot_id = ?",
            (bot_id,),
        ).fetchone()
        if row is None:
            return None
        return BotCursor(
            bot_id=str(row["bot_id"]),
            last_trade_id=int(row["last_trade_id"]),
            last_is_active=bool(row["last_is_active"]),
            last_pause_reason=row["last_pause_reason"],
            updated_at=str(row["updated_at"]),
        )

    def upsert_cursor(
        self,
        bot_id: str,
        last_trade_id: int,
        last_is_active: bool,
        last_pause_reason: str | None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO watcher_cursors (bot_id, last_trade_id, last_is_active, last_pause_reason, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(bot_id) DO UPDATE SET
                last_trade_id = excluded.last_trade_id,
                last_is_active = excluded.last_is_active,
                last_pause_reason = excluded.last_pause_reason,
                updated_at = excluded.updated_at
            """,
            (bot_id, int(last_trade_id), 1 if last_is_active else 0, last_pause_reason, utc_now_iso()),
        )
        self._conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT meta_value FROM hub_meta WHERE meta_key = ?", (key,)).fetchone()
        return str(row["meta_value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO hub_meta (meta_key, meta_value)
            VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (key, value),
        )
        self._conn.commit()
