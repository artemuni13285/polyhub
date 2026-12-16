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
    "ai_daily_brief": True,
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

CREATE TABLE IF NOT EXISTS ai_chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_chat_history_chat ON ai_chat_history (chat_id, id DESC);
"""


class HubStateDB:
    def __init__(self, db_path: str | Path, known_bot_ids: tuple[str, ...] = ()) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._known_bot_pref_keys: frozenset[str] = frozenset(f"bot_{bid}" for bid in known_bot_ids if bid)
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._seed_default_prefs()

    def close(self) -> None:
        self._conn.close()

    def _is_valid_pref_key(self, pref_key: str) -> bool:
        return pref_key in DEFAULT_PREFS or pref_key in self._known_bot_pref_keys or pref_key.startswith("bot_")

    def _seed_default_prefs(self) -> None:
        now = utc_now_iso()
        seed_map = dict(DEFAULT_PREFS)
        for bk in self._known_bot_pref_keys:
            seed_map.setdefault(bk, True)
        for key, default_val in seed_map.items():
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
        for bk in self._known_bot_pref_keys:
            prefs.setdefault(bk, True)
        for r in rows:
            k = str(r["pref_key"])
            prefs[k] = True if k in LOCKED_ON_PREFS else bool(r["enabled"])
        return prefs

    def toggle_pref(self, pref_key: str) -> dict[str, bool]:
        if pref_key in LOCKED_ON_PREFS:
            return self.get_prefs()
        prefs = self.get_prefs()
        if not self._is_valid_pref_key(pref_key):
            return prefs
        new_val = not prefs.get(pref_key, True)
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
        if not self._is_valid_pref_key(pref_key):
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

    def get_ai_history(self, chat_id: int, limit: int = 10) -> list[dict[str, str]]:
        rows = self._conn.execute(
            """
            SELECT role, content FROM ai_chat_history
             WHERE chat_id = ?
             ORDER BY id DESC
             LIMIT ?
            """,
            (int(chat_id), int(limit)),
        ).fetchall()
        return [{"role": str(r["role"]), "content": str(r["content"])} for r in reversed(rows)]

    def append_ai_message(self, chat_id: int, role: str, content: str) -> None:
        self._conn.execute(
            "INSERT INTO ai_chat_history (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (int(chat_id), str(role), str(content), utc_now_iso()),
        )
        self._conn.commit()

    def clear_ai_history(self, chat_id: int) -> None:
        self._conn.execute("DELETE FROM ai_chat_history WHERE chat_id = ?", (int(chat_id),))
        self._conn.commit()
