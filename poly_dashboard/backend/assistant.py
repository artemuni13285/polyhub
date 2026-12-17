"""PolyHub Web AI Assistant service: SQLite chat history + rate limit + Read-Only Vertex AI analyst."""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .auth import DEFAULT_USERS_DB_PATH
from .registry import BASE_DIR, parse_hidden_bots

# Ensure shared `ai_analyst` package is importable both in Docker (/app/ai_analyst) and local dev (repo root)
for _cand in (BASE_DIR, BASE_DIR.parent):
    _s = str(_cand)
    if (_cand / "ai_analyst").is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)

from ai_analyst import PortfolioAnalyst, build_facts_from_snapshot  # noqa: E402

MAX_MESSAGE_CHARS = 800
HISTORY_CONTEXT_LIMIT = 20


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AssistantRateLimiter:
    """Sliding-window per-user rate limiter to protect Google Vertex AI quota."""

    def __init__(self, max_requests: int = 12, window_seconds: int = 60) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(5, int(window_seconds))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            cutoff = now - self.window_seconds
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0


class AssistantStore:
    """SQLite persistence for per-user PolyHub Assistant chat history."""

    def __init__(self, db_path: Path | str = DEFAULT_USERS_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS assistant_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    env TEXT NOT NULL DEFAULT 'paper',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_assistant_messages_user
                    ON assistant_messages (user_id, id DESC);
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(assistant_messages)").fetchall()}
            if "env" not in cols:
                conn.execute("ALTER TABLE assistant_messages ADD COLUMN env TEXT NOT NULL DEFAULT 'paper';")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assistant_messages_user_env ON assistant_messages (user_id, env, id DESC);"
            )
            conn.commit()
        finally:
            conn.close()

    def get_history(self, user_id: int, limit: int = HISTORY_CONTEXT_LIMIT, *, env: str = "paper") -> list[dict[str, Any]]:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, env, role, content, model, latency_ms, created_at
                  FROM assistant_messages
                 WHERE user_id = ? AND COALESCE(env, 'paper') = ?
                 ORDER BY id DESC
                 LIMIT ?
                """,
                (int(user_id), env_key, int(limit)),
            ).fetchall()
            items = [
                {
                    "id": int(r["id"]),
                    "env": str(r["env"] or "paper"),
                    "role": str(r["role"]),
                    "content": str(r["content"]),
                    "model": str(r["model"] or ""),
                    "latency_ms": int(r["latency_ms"] or 0),
                    "created_at": str(r["created_at"]),
                }
                for r in reversed(rows)
            ]
            return items
        finally:
            conn.close()

    def append_message(
        self,
        user_id: int,
        role: str,
        content: str,
        *,
        env: str = "paper",
        model: str = "",
        latency_ms: int = 0,
    ) -> dict[str, Any]:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        now = utc_now_iso()
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO assistant_messages (user_id, env, role, content, model, latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(user_id), env_key, role, content, model, int(latency_ms), now),
            )
            conn.commit()
            return {
                "id": int(cur.lastrowid),
                "env": env_key,
                "role": role,
                "content": content,
                "model": model,
                "latency_ms": int(latency_ms),
                "created_at": now,
            }
        finally:
            conn.close()

    def clear_history(self, user_id: int, *, env: str = "paper") -> int:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM assistant_messages WHERE user_id = ? AND COALESCE(env, 'paper') = ?",
                (int(user_id), env_key),
            )
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()


class AssistantService:
    """Read-only coordinator between TelemetryManager, AssistantStore, and shared PortfolioAnalyst."""

    def __init__(
        self,
        *,
        db_path: Path | str = DEFAULT_USERS_DB_PATH,
        analyst: PortfolioAnalyst | None = None,
        rate_limiter: AssistantRateLimiter | None = None,
    ) -> None:
        self.store = AssistantStore(db_path)
        self.analyst = analyst or PortfolioAnalyst()
        self.rate_limiter = rate_limiter or AssistantRateLimiter(max_requests=12, window_seconds=60)

    def get_status(self) -> dict[str, Any]:
        return self.analyst.status_info

    def get_history(self, user_id: int, *, env: str = "paper") -> dict[str, Any]:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        return {
            "ok": True,
            "env": env_key,
            "status": self.get_status(),
            "messages": self.store.get_history(user_id, limit=HISTORY_CONTEXT_LIMIT, env=env_key),
        }

    def clear_history(self, user_id: int, *, env: str = "paper") -> dict[str, Any]:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        deleted = self.store.clear_history(user_id, env=env_key)
        return {
            "ok": True,
            "env": env_key,
            "deleted": deleted,
            "status": self.get_status(),
            "messages": [],
        }

    async def chat(
        self,
        user_id: int,
        message: str,
        snapshot: dict[str, Any],
        *,
        env: str = "paper",
    ) -> dict[str, Any]:
        env_key = "live" if str(env or "").strip().lower() == "live" else "paper"
        text = (message or "").strip()
        if not text:
            raise ValueError("empty_message")
        if len(text) > MAX_MESSAGE_CHARS:
            raise ValueError("message_too_long")

        allowed, retry_after = self.rate_limiter.allow(f"u:{user_id}")
        if not allowed:
            raise PermissionError(f"rate_limited:{retry_after}")

        prev_history = self.store.get_history(user_id, limit=HISTORY_CONTEXT_LIMIT, env=env_key)
        snap_with_env = dict(snapshot)
        snap_with_env["env"] = env_key
        facts = build_facts_from_snapshot(snap_with_env, hidden_bots=parse_hidden_bots())

        self.store.append_message(user_id, "user", text, env=env_key)
        reply = await self.analyst.ask(
            text,
            facts,
            history=[{"role": m["role"], "content": m["content"]} for m in prev_history],
            channel="web",
        )
        assistant_msg = self.store.append_message(
            user_id,
            "assistant",
            reply.answer,
            env=env_key,
            model=reply.model,
            latency_ms=reply.latency_ms,
        )
        return {
            "ok": reply.ok,
            "env": env_key,
            "status": self.get_status(),
            "reply": assistant_msg,
            "error": reply.error or None,
            "messages": self.store.get_history(user_id, limit=HISTORY_CONTEXT_LIMIT, env=env_key),
        }

    async def aclose(self) -> None:
        await self.analyst.aclose()
