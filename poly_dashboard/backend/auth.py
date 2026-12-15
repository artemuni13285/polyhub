from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .registry import BASE_DIR

DEFAULT_USERS_DB_PATH = BASE_DIR / "data" / "users.db"
SESSION_COOKIE_NAME = "polyhub_session"
SESSION_TTL_DAYS = 30
PBKDF2_ITERATIONS = 260_000

ALLOWED_LANGUAGES = {"ru", "en", "fr", "vi"}
ALLOWED_ROLES = {"owner", "viewer"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

DEMO_USER_EMAIL = "demo@polyhub.local"
DEMO_USER_PASSWORD = "DemoUser2026!"


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class LoginRateLimiter:
    """In-memory per-IP sliding-window rate limiter for login attempts."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 300,
        block_seconds: int = 300,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(10, int(window_seconds))
        self.block_seconds = max(10, int(block_seconds))
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._failures.get(key)
        if dq is None:
            dq = deque()
            self._failures[key] = dq
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def check(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            until = self._blocked_until.get(key, 0.0)
            if until > now:
                return False, max(1, int(until - now))
            if until > 0.0:
                self._blocked_until.pop(key, None)
            self._prune(key, now)
            return True, 0

    def record_failure(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            dq = self._prune(key, now)
            dq.append(now)
            if len(dq) >= self.max_attempts:
                self._blocked_until[key] = now + self.block_seconds
                return self.block_seconds
            return 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._blocked_until.pop(key, None)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_password(password: str, salt: bytes | None = None) -> str:
    use_salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), use_salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${use_salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iters_s, salt_hex, dk_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_device_label(user_agent: str | None) -> str:
    ua = (user_agent or "").strip()
    if not ua:
        return "Web Browser"
    browser = "Browser"
    if "Edg/" in ua:
        browser = "Microsoft Edge"
    elif "Chrome/" in ua and "Chromium" not in ua:
        browser = "Google Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        browser = "Safari"

    os_name = "Desktop"
    if "Windows" in ua:
        os_name = "Windows"
    elif "Macintosh" in ua or "Mac OS" in ua:
        os_name = "macOS"
    elif "Android" in ua:
        os_name = "Android"
    elif "iPhone" in ua or "iPad" in ua:
        os_name = "iOS"
    elif "Linux" in ua:
        os_name = "Linux"
    return f"{browser} · {os_name}"


class AuthStore:
    """Local isolated SQLite store for PolyHub user accounts, profiles, and sessions."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_USERS_DB_PATH,
        *,
        disable_demo: bool | None = None,
        owner_email: str | None = None,
        owner_password: str | None = None,
        owner_first_name: str | None = None,
        owner_last_name: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        prod_mode = env_flag("POLYHUB_PROD_MODE", False)
        self.disable_demo = env_flag("POLYHUB_DISABLE_DEMO", prod_mode) if disable_demo is None else bool(disable_demo)
        self._owner_email = (
            owner_email if owner_email is not None else os.getenv("POLYHUB_OWNER_EMAIL", "")
        ).strip().lower()
        self._owner_password = (
            owner_password if owner_password is not None else os.getenv("POLYHUB_OWNER_PASSWORD", "")
        )
        self._owner_first_name = (
            owner_first_name if owner_first_name is not None else os.getenv("POLYHUB_OWNER_FIRST_NAME", "Артём")
        ).strip() or "Owner"
        self._owner_last_name = (
            owner_last_name if owner_last_name is not None else os.getenv("POLYHUB_OWNER_LAST_NAME", "Владелец")
        ).strip() or "Admin"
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
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    first_name TEXT NOT NULL,
                    last_name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    plan_name TEXT NOT NULL DEFAULT 'Pro Demo',
                    language TEXT NOT NULL DEFAULT 'ru',
                    timezone TEXT NOT NULL DEFAULT 'Asia/Tomsk',
                    two_factor_enabled INTEGER NOT NULL DEFAULT 0,
                    is_demo INTEGER NOT NULL DEFAULT 0,
                    role TEXT NOT NULL DEFAULT 'viewer',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    token_hash TEXT NOT NULL UNIQUE,
                    device_label TEXT NOT NULL DEFAULT 'Web Browser',
                    ip_address TEXT NOT NULL DEFAULT '127.0.0.1',
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
                """
            )
            user_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "role" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'viewer';")
            # Ensure existing Owner Pro / configured owner email rows carry owner role
            conn.execute("UPDATE users SET role = 'owner' WHERE plan_name = 'Owner Pro' AND is_demo = 0")
            if self._owner_email:
                conn.execute(
                    "UPDATE users SET role = 'owner' WHERE LOWER(email) = ? AND is_demo = 0",
                    (self._owner_email,),
                )
            if self.disable_demo:
                # Production mode: strictly remove any demo user & sessions so demo@polyhub.local can never sign in
                conn.execute(
                    "DELETE FROM users WHERE is_demo = 1 OR LOWER(email) = ?",
                    (DEMO_USER_EMAIL,),
                )
            else:
                # Pre-seed owner demo account in local development mode only
                existing = conn.execute(
                    "SELECT id FROM users WHERE LOWER(email) = ?", (DEMO_USER_EMAIL,)
                ).fetchone()
                if existing is None:
                    now = utc_now_iso()
                    conn.execute(
                        """
                        INSERT INTO users (
                            first_name, last_name, email, password_hash, plan_name,
                            language, timezone, two_factor_enabled, is_demo, role, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, 'owner', ?, ?)
                        """,
                        (
                            "Артём",
                            "Владелец",
                            DEMO_USER_EMAIL,
                            hash_password(DEMO_USER_PASSWORD),
                            "Pro Demo",
                            "ru",
                            "Asia/Tomsk",
                            now,
                            now,
                        ),
                    )
                else:
                    conn.execute("UPDATE users SET role = 'owner' WHERE id = ?", (existing["id"],))
            conn.commit()
        finally:
            conn.close()

        if self._owner_email and self._owner_password:
            self.ensure_owner_account(
                email=self._owner_email,
                password=self._owner_password,
                first_name=self._owner_first_name,
                last_name=self._owner_last_name,
            )

    def ensure_owner_account(
        self,
        *,
        email: str,
        password: str,
        first_name: str = "Артём",
        last_name: str = "Владелец",
        language: str = "ru",
        timezone_name: str = "Asia/Tomsk",
    ) -> dict[str, Any]:
        """Idempotently provision or sync the real owner account from chmod-600 .env."""
        em = email.strip().lower()
        if not EMAIL_RE.match(em):
            raise ValueError("owner_email_invalid")
        if len(password) < 12:
            raise ValueError("owner_password_too_short")
        now = utc_now_iso()
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM users WHERE LOWER(email) = ?", (em,)).fetchone()
            if row is None:
                cur = conn.execute(
                    """
                    INSERT INTO users (
                        first_name, last_name, email, password_hash, plan_name,
                        language, timezone, two_factor_enabled, is_demo, role, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'Owner Pro', ?, ?, 0, 0, 'owner', ?, ?)
                    """,
                    (
                        first_name.strip() or "Owner",
                        last_name.strip() or "Admin",
                        em,
                        hash_password(password),
                        language,
                        timezone_name,
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            else:
                pw_changed = not verify_password(password, str(row["password_hash"]))
                role_changed = str(row["role"] or "").lower() != "owner"
                if pw_changed or role_changed:
                    new_hash = hash_password(password) if pw_changed else str(row["password_hash"])
                    conn.execute(
                        "UPDATE users SET password_hash = ?, is_demo = 0, role = 'owner', updated_at = ? WHERE id = ?",
                        (new_hash, now, row["id"]),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            assert row is not None
            return self._serialize_user(row)
        finally:
            conn.close()

    @staticmethod
    def _serialize_user(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "first_name": str(row["first_name"]),
            "last_name": str(row["last_name"]),
            "email": str(row["email"]),
            "plan_name": str(row["plan_name"]),
            "language": str(row["language"]),
            "timezone": str(row["timezone"]),
            "two_factor_enabled": bool(row["two_factor_enabled"]),
            "is_demo": bool(row["is_demo"]),
            "role": str(row["role"] or "viewer").lower() if "role" in row.keys() else "viewer",
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def register_user(
        self,
        *,
        first_name: str,
        last_name: str,
        email: str,
        password: str,
        confirm_password: str,
        language: str = "ru",
        timezone_name: str = "Asia/Tomsk",
    ) -> dict[str, Any]:
        fn = first_name.strip()
        ln = last_name.strip()
        em = email.strip().lower()
        lang = language.strip().lower() if language in ALLOWED_LANGUAGES else "ru"
        tz = timezone_name.strip() or "Asia/Tomsk"

        if len(fn) < 1 or len(fn) > 60:
            raise ValueError("first_name_invalid")
        if len(ln) < 1 or len(ln) > 60:
            raise ValueError("last_name_invalid")
        if not EMAIL_RE.match(em) or len(em) > 120:
            raise ValueError("email_invalid")
        if len(password) < 6:
            raise ValueError("password_too_short")
        if password != confirm_password:
            raise ValueError("password_mismatch")

        now = utc_now_iso()
        conn = self._connect()
        try:
            dup = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (em,)).fetchone()
            if dup is not None:
                raise FileExistsError("email_exists")
            cur = conn.execute(
                """
                INSERT INTO users (
                    first_name, last_name, email, password_hash, plan_name,
                    language, timezone, two_factor_enabled, is_demo, role, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'Pro Demo', ?, ?, 0, 0, 'viewer', ?, ?)
                """,
                (fn, ln, em, hash_password(password), lang, tz, now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return self._serialize_user(row)
        finally:
            conn.close()

    def authenticate(self, email: str, password: str) -> dict[str, Any] | None:
        em = email.strip().lower()
        if not em or not password:
            return None
        if self.disable_demo and em == DEMO_USER_EMAIL:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM users WHERE LOWER(email) = ?", (em,)).fetchone()
            if row is None:
                return None
            if self.disable_demo and bool(row["is_demo"]):
                return None
            if not verify_password(password, str(row["password_hash"])):
                return None
            return self._serialize_user(row)
        finally:
            conn.close()

    def get_demo_user(self) -> dict[str, Any]:
        if self.disable_demo:
            raise PermissionError("demo_disabled")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE is_demo = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                raise RuntimeError("Demo user not initialized")
            return self._serialize_user(row)
        finally:
            conn.close()

    def create_session(
        self,
        user_id: int,
        *,
        user_agent: str | None = None,
        ip_address: str = "127.0.0.1",
    ) -> tuple[str, dict[str, Any]]:
        raw_token = secrets.token_urlsafe(32)
        tok_hash = hash_token(raw_token)
        now_dt = datetime.now(timezone.utc)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires = (now_dt + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        device = parse_device_label(user_agent)

        conn = self._connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO sessions (user_id, token_hash, device_label, ip_address, created_at, last_seen_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, tok_hash, device, ip_address or "127.0.0.1", now, now, expires),
            )
            conn.commit()
            return raw_token, {
                "id": int(cur.lastrowid),
                "device_label": device,
                "ip_address": ip_address or "127.0.0.1",
                "created_at": now,
                "last_seen_at": now,
                "expires_at": expires,
            }
        finally:
            conn.close()

    def get_session_and_user(self, raw_token: str | None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if not raw_token:
            return None
        tok_hash = hash_token(raw_token)
        now = utc_now_iso()
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT s.id AS session_id, s.device_label, s.ip_address, s.created_at AS session_created_at,
                       s.last_seen_at, s.expires_at, u.*
                  FROM sessions s
                  JOIN users u ON u.id = s.user_id
                 WHERE s.token_hash = ?
                """,
                (tok_hash,),
            ).fetchone()
            if row is None:
                return None
            if str(row["expires_at"]) < now:
                conn.execute("DELETE FROM sessions WHERE id = ?", (row["session_id"],))
                conn.commit()
                return None
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
                (now, row["session_id"]),
            )
            conn.commit()
            session_info = {
                "id": int(row["session_id"]),
                "device_label": str(row["device_label"]),
                "ip_address": str(row["ip_address"]),
                "created_at": str(row["session_created_at"]),
                "last_seen_at": now,
                "expires_at": str(row["expires_at"]),
            }
            return session_info, self._serialize_user(row)
        finally:
            conn.close()

    def delete_session(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        tok_hash = hash_token(raw_token)
        conn = self._connect()
        try:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (tok_hash,))
            conn.commit()
        finally:
            conn.close()

    def update_profile(
        self,
        user_id: int,
        *,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        language: str | None = None,
        timezone_name: str | None = None,
        two_factor_enabled: bool | None = None,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise LookupError("user_not_found")

            new_fn = row["first_name"] if first_name is None else first_name.strip()
            new_ln = row["last_name"] if last_name is None else last_name.strip()
            new_em = row["email"] if email is None else email.strip().lower()
            new_lang = row["language"] if language is None else language.strip().lower()
            new_tz = row["timezone"] if timezone_name is None else timezone_name.strip()
            new_2fa = (
                int(row["two_factor_enabled"])
                if two_factor_enabled is None
                else (1 if two_factor_enabled else 0)
            )

            if len(new_fn) < 1 or len(new_fn) > 60:
                raise ValueError("first_name_invalid")
            if len(new_ln) < 1 or len(new_ln) > 60:
                raise ValueError("last_name_invalid")
            if not EMAIL_RE.match(new_em) or len(new_em) > 120:
                raise ValueError("email_invalid")
            if new_lang not in ALLOWED_LANGUAGES:
                raise ValueError("language_invalid")
            if not new_tz or len(new_tz) > 64:
                raise ValueError("timezone_invalid")

            dup = conn.execute(
                "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
                (new_em, user_id),
            ).fetchone()
            if dup is not None:
                raise FileExistsError("email_exists")

            now = utc_now_iso()
            conn.execute(
                """
                UPDATE users
                   SET first_name = ?, last_name = ?, email = ?, language = ?,
                       timezone = ?, two_factor_enabled = ?, updated_at = ?
                 WHERE id = ?
                """,
                (new_fn, new_ln, new_em, new_lang, new_tz, new_2fa, now, user_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            assert updated is not None
            return self._serialize_user(updated)
        finally:
            conn.close()

    def change_password(
        self,
        user_id: int,
        *,
        current_password: str,
        new_password: str,
        confirm_password: str,
    ) -> None:
        if len(new_password) < 6:
            raise ValueError("password_too_short")
        if new_password != confirm_password:
            raise ValueError("password_mismatch")

        conn = self._connect()
        try:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise LookupError("user_not_found")
            if not verify_password(current_password, str(row["password_hash"])):
                raise PermissionError("current_password_invalid")
            now = utc_now_iso()
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(new_password), now, user_id),
            )
            conn.commit()
        finally:
            conn.close()

    def list_sessions(self, user_id: int, current_session_id: int) -> list[dict[str, Any]]:
        now = utc_now_iso()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, device_label, ip_address, created_at, last_seen_at, expires_at
                  FROM sessions
                 WHERE user_id = ? AND expires_at >= ?
                 ORDER BY (id = ?) DESC, last_seen_at DESC
                """,
                (user_id, now, current_session_id),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "device_label": str(r["device_label"]),
                    "ip_address": str(r["ip_address"]),
                    "created_at": str(r["created_at"]),
                    "last_seen_at": str(r["last_seen_at"]),
                    "is_current": int(r["id"]) == current_session_id,
                }
                for r in rows
            ]
        finally:
            conn.close()

    def revoke_other_sessions(self, user_id: int, current_session_id: int) -> int:
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND id != ?",
                (user_id, current_session_id),
            )
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()
