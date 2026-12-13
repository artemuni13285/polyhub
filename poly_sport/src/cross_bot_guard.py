"""Read-only cross-bot guard preventing opposite-side bets on the same Polymarket condition_id."""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass

logger = logging.getLogger("poly_sport.cross_bot_guard")


@dataclass(frozen=True, slots=True)
class CrossBotCheck:
    blocked: bool
    conflicting_bot: str = ""
    existing_token_id: str = ""
    existing_outcome: str = ""
    existing_position_id: int | None = None
    note: str = ""


def check_sibling_opposite_position(
    sibling_db_path: str,
    sibling_bot_name: str,
    condition_id: str,
    incoming_token_id: str,
) -> CrossBotCheck:
    """Strictly read-only SQLite check against a sibling bot's open positions.

    Rules:
    - Same condition_id + SAME token_id -> ALLOWED (blocked=False).
    - Same condition_id + DIFFERENT token_id -> HARD BLOCK (blocked=True, SKIP_CROSS_BOT_OPPOSITE).
    - Missing/unreadable sibling DB -> fails open safely with a warning log so bots stay resilient.
    """
    cid = str(condition_id or "").strip()
    tid = str(incoming_token_id or "").strip()
    if not cid or not tid or not sibling_db_path:
        return CrossBotCheck(blocked=False)

    resolved = os.path.expanduser(sibling_db_path)
    if not os.path.exists(resolved):
        return CrossBotCheck(blocked=False)

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 2000;")
        conn.execute("PRAGMA query_only = ON;")

        cols = {str(r["name"]) for r in conn.execute('PRAGMA table_info("positions")').fetchall()}
        if not cols or "condition_id" not in cols or "token_id" not in cols or "status" not in cols:
            return CrossBotCheck(blocked=False)

        outcome_col = "outcome" if "outcome" in cols else ("side" if "side" in cols else None)
        select_cols = ["id", "token_id"]
        if outcome_col:
            select_cols.append(f"{outcome_col} AS outcome_lbl")

        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM positions WHERE condition_id = ? AND status = 'OPEN'",
            (cid,),
        ).fetchall()

        for r in rows:
            existing_tid = str(r["token_id"] or "").strip()
            if existing_tid and existing_tid != tid:
                existing_out = str(r["outcome_lbl"] if outcome_col else "")
                pos_id = int(r["id"])
                note = (
                    f"cross_bot_opposite ({sibling_bot_name}: pos_id={pos_id}, "
                    f"existing_outcome={existing_out or '?'}, existing_token={existing_tid[:12]}..)"
                )
                return CrossBotCheck(
                    blocked=True,
                    conflicting_bot=sibling_bot_name,
                    existing_token_id=existing_tid,
                    existing_outcome=existing_out,
                    existing_position_id=pos_id,
                    note=note,
                )
        return CrossBotCheck(blocked=False)
    except Exception as exc:
        logger.warning("Cross-bot guard read-only check failed (%s): %s", sibling_db_path, exc)
        return CrossBotCheck(blocked=False)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
