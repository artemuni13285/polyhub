"""Strictly read-only SQLite telemetry reader for poly_tg_hub across all 4 strategies.

- Opens strategy SQLite DBs strictly with `file:<path>?mode=ro` + `PRAGMA query_only = ON`.
- Enriches EVERY closed position directly from the FULL `trades_log` (NO LIMIT cutoff!),
  recovering original `entry_cost_usd` when `SELL` zeroes `positions.cost_usd`.
- Computes institutional financial metrics (turnover, ROI, winrate, avg win/loss, drawdown)
  matching PolyHub's frontend/backend accounting to the exact cent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import httpx

from .config import BotTarget, HubConfig

for _cand in (Path("/app"), Path(__file__).resolve().parents[2], Path(__file__).resolve().parents[1]):
    _s = str(_cand)
    if (_cand / "ai_analyst").is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)
try:
    from ai_analyst.whale_rating import enrich_and_rank_whales as _enrich_and_rank_whales
except Exception:
    _enrich_and_rank_whales = None  # type: ignore[assignment]

logger = logging.getLogger("poly_tg_hub.reader")

CLOB_MIDPOINT_URL = "https://clob.polymarket.com/midpoint"
TOMSK_TZ = ZoneInfo("Asia/Tomsk")


def safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T23:59:59+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def open_sqlite_ro(db_path: str) -> sqlite3.Connection:
    resolved = os.path.expanduser(db_path)
    if not os.path.exists(resolved):
        raise FileNotFoundError(f"SQLite DB not found: {resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 3000;")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def get_table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r["name"]) for r in rows}


def load_station_timezones(stations_path: str) -> tuple[dict[str, str], dict[str, str]]:
    by_icao: dict[str, str] = {}
    by_city: dict[str, str] = {}
    if not stations_path or not os.path.exists(stations_path):
        return by_icao, by_city
    try:
        raw = json.loads(open(stations_path, "r", encoding="utf-8").read())
        items = raw.get("stations", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        for entry in items:
            if not isinstance(entry, dict):
                continue
            tz_name = str(entry.get("timezone") or "").strip()
            if not tz_name:
                continue
            icao = str(entry.get("icao") or "").strip().upper()
            if icao:
                by_icao[icao] = tz_name
            city = str(entry.get("city") or "").strip().lower()
            if city:
                by_city[city] = tz_name
            for alias in entry.get("aliases") or []:
                a = str(alias or "").strip().lower()
                if a:
                    by_city[a] = tz_name
    except Exception:
        pass
    return by_icao, by_city


def calc_weather_settlement_utc(target_date: str | None, tz_name: str | None) -> datetime | None:
    if not target_date or not tz_name:
        return None
    try:
        parts = [int(x) for x in str(target_date).strip()[:10].split("-")]
        if len(parts) != 3:
            return None
        local_end = datetime(parts[0], parts[1], parts[2], 23, 59, 59, tzinfo=ZoneInfo(tz_name))
        return local_end.astimezone(timezone.utc)
    except Exception:
        return None


@dataclass(slots=True)
class PositionSnapshot:
    id: int
    bot_id: str
    bot_name: str
    bot_short: str
    bot_emoji: str
    condition_id: str
    market_label: str
    outcome: str
    token_id: str
    shares: float
    entry_vwap: float
    cost_usd: float
    status: str
    opened_at: str | None
    closed_at: str | None
    settlement_utc: datetime | None = None
    # Open MTM fields
    mtm_price: float = 0.0
    mtm_value_usd: float = 0.0
    unrealized_pnl_usd: float = 0.0
    win_profit_usd: float = 0.0
    # Closed enriched fields (from full trades_log)
    entry_cost_usd: float = 0.0
    payout_usd: float | None = None
    realized_pnl_usd: float | None = None
    roi_pct: float | None = None
    close_status: str = "closed"  # win | loss | sold_profit | sold_loss | manual | closed
    # Extra metadata
    source_wallet: str = ""
    source_wallet_label: str = ""
    city: str = ""
    bucket_label: str = ""
    horizon_tag: str = ""
    sport: str = ""
    asset: str = ""
    edge_at_entry: float | None = None
    exit_price: float | None = None


@dataclass(slots=True)
class BotFinancials:
    closed_count: int = 0
    open_count: int = 0
    closed_turnover_usd: float = 0.0
    open_turnover_usd: float = 0.0
    total_turnover_usd: float = 0.0
    roi_on_turnover_pct: float | None = None
    wins: int = 0
    losses: int = 0
    win_rate_pct: float | None = None
    avg_win_usd: float | None = None
    avg_loss_usd: float | None = None
    max_drawdown_usd: float = 0.0
    max_drawdown_pct: float = 0.0


@dataclass(slots=True)
class BotSnapshot:
    target: BotTarget
    is_active: bool = False
    pause_reason: str | None = None
    display_status: str = "paused"  # active | paused | standby
    initial_balance_usd: float = 2000.0
    cash_usd: float = 0.0
    peak_equity_usd: float = 2000.0
    daily_start_equity_usd: float = 2000.0
    open_cost_usd: float = 0.0
    open_mtm_value_usd: float = 0.0
    realized_equity_usd: float = 0.0
    mtm_equity_usd: float = 0.0
    realized_pnl_usd: float = 0.0
    realized_pnl_pct: float = 0.0
    unrealized_pnl_usd: float = 0.0
    unrealized_pnl_pct: float = 0.0
    accounting_ok: bool = True
    open_positions: list[PositionSnapshot] = field(default_factory=list)
    closed_positions: list[PositionSnapshot] = field(default_factory=list)
    financials: BotFinancials = field(default_factory=BotFinancials)
    # Profile extras
    top_whales: list[dict[str, Any]] = field(default_factory=list)
    weather_horizons: list[dict[str, Any]] = field(default_factory=list)
    crypto_summary: dict[str, Any] = field(default_factory=dict)
    sport_summary: dict[str, Any] = field(default_factory=dict)
    # 24h metrics
    buys_24h: int = 0
    closes_24h: int = 0
    realized_pnl_24h: float = 0.0
    execution_mode: str = "PAPER"  # PAPER | LIVE_DRY_RUN | MICRO_LIVE
    error: str = ""


@dataclass(slots=True)
class PortfolioSnapshot:
    collected_at_utc: datetime
    bots: list[BotSnapshot]
    initial_deposit_usd: float
    realized_capital_usd: float
    mtm_capital_usd: float
    cash_usd: float
    open_cost_usd: float
    realized_pnl_usd: float
    realized_pnl_pct: float
    unrealized_pnl_usd: float
    unrealized_pnl_pct: float
    total_pnl_usd: float
    open_count: int
    closed_count: int
    open_positions: list[PositionSnapshot]
    closed_positions: list[PositionSnapshot]


def enrich_closed_positions_ro(
    conn: sqlite3.Connection,
    bot_id: str,
    closed_positions: list[PositionSnapshot],
) -> None:
    """Enrich closed positions directly from the FULL trades_log (identical logic to hub_collector.py)."""
    if not closed_positions:
        return
    tbls = get_table_names(conn)
    rows: list[dict[str, Any]] = []
    if "trades_log" in tbls:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trades_log WHERE bot_id = ? "
                "AND action IN ('BUY', 'SELL', 'RESOLVE', 'TAKE_PROFIT') "
                "ORDER BY timestamp ASC, id ASC",
                (bot_id,),
            ).fetchall()
        ]

    buy_rows: list[tuple[int, datetime | None, dict[str, Any]]] = []
    close_rows: list[tuple[int, datetime | None, dict[str, Any]]] = []
    for r in rows:
        act = str(r.get("action") or "").upper()
        rid = safe_int(r.get("id"))
        dt = parse_iso_utc(r.get("timestamp"))
        if act == "BUY":
            buy_rows.append((rid, dt, r))
        elif act in ("SELL", "RESOLVE", "TAKE_PROFIT"):
            close_rows.append((rid, dt, r))

    used_buy_ids: set[int] = set()
    used_close_ids: set[int] = set()

    def _matches(pos: PositionSnapshot, row: dict[str, Any]) -> bool:
        r_wallet = str(row.get("source_wallet") or "").strip().lower()
        if pos.source_wallet and r_wallet and pos.source_wallet != r_wallet:
            return False
        r_tok = str(row.get("token_id") or "").strip()
        if pos.token_id and r_tok:
            return pos.token_id == r_tok
        r_city = str(row.get("city") or "").strip().lower()
        r_bucket = str(row.get("bucket_label") or "").strip().lower()
        r_side = str(row.get("side") or row.get("outcome") or "").strip().upper()
        if pos.city and r_city and pos.city.lower() == r_city:
            if (not pos.bucket_label or not r_bucket or pos.bucket_label.lower() == r_bucket) and (
                not pos.outcome or not r_side or pos.outcome.upper() == r_side
            ):
                return True
        return False

    ordered = sorted(
        closed_positions,
        key=lambda p: (p.opened_at or "", p.closed_at or "", p.id),
    )

    for pos in ordered:
        opened_dt = parse_iso_utc(pos.opened_at)
        closed_dt = parse_iso_utc(pos.closed_at)
        win_start = (opened_dt - timedelta(seconds=5)) if opened_dt is not None else None
        win_end = (closed_dt + timedelta(seconds=15)) if closed_dt is not None else None

        matched_closes: list[dict[str, Any]] = []
        if win_start is not None and win_end is not None:
            for rid, rdt, r in close_rows:
                if rid in used_close_ids or not _matches(pos, r):
                    continue
                if rdt is not None and win_start <= rdt <= win_end:
                    matched_closes.append(r)
                    used_close_ids.add(rid)

        if not matched_closes:
            best: tuple[float, int, dict[str, Any]] | None = None
            ref_dt = closed_dt or opened_dt
            for rid, rdt, r in close_rows:
                if rid in used_close_ids or not _matches(pos, r):
                    continue
                diff = abs((rdt - ref_dt).total_seconds()) if (ref_dt and rdt) else 0.0
                if best is None or diff < best[0]:
                    best = (diff, rid, r)
            if best is not None:
                matched_closes.append(best[2])
                used_close_ids.add(best[1])

        matched_buys: list[dict[str, Any]] = []
        if win_start is not None:
            buy_end = (closed_dt + timedelta(seconds=5)) if closed_dt is not None else None
            for rid, rdt, r in buy_rows:
                if rid in used_buy_ids or not _matches(pos, r):
                    continue
                if rdt is not None and rdt >= win_start and (buy_end is None or rdt <= buy_end):
                    matched_buys.append(r)
                    used_buy_ids.add(rid)

        raw_cost = pos.cost_usd
        buy_sum = sum(safe_float(r.get("size_usd")) for r in matched_buys)

        realized_pnl: float | None = None
        payout: float | None = None

        if matched_closes:
            pnl_parts = [safe_float(r.get("pnl_usd")) for r in matched_closes if r.get("pnl_usd") is not None]
            if pnl_parts:
                realized_pnl = sum(pnl_parts)
            size_parts = [
                max(0.0, safe_float(r.get("size_usd")) - safe_float(r.get("fee_usd")))
                for r in matched_closes
                if r.get("size_usd") is not None
            ]
            if size_parts and len(size_parts) == len(matched_closes):
                payout = sum(size_parts)

        if realized_pnl is None and pos.realized_pnl_usd is not None:
            realized_pnl = pos.realized_pnl_usd
        if payout is None and pos.payout_usd is not None:
            payout = max(0.0, pos.payout_usd)

        if raw_cost > 0.004:
            entry_cost = raw_cost
        elif buy_sum > 0.004:
            entry_cost = buy_sum
        elif payout is not None and realized_pnl is not None:
            entry_cost = max(0.0, payout - realized_pnl)
        else:
            entry_cost = 0.0

        if payout is None and realized_pnl is not None:
            if pos.exit_price is not None and pos.shares > 0:
                payout = max(0.0, pos.shares * pos.exit_price)
            else:
                payout = max(0.0, entry_cost + realized_pnl)

        roi_pct = (
            round((realized_pnl / entry_cost) * 100.0, 1)
            if (realized_pnl is not None and entry_cost > 0.004)
            else None
        )

        st_upper = (pos.status or "").upper()
        close_actions = {str(r.get("action") or "").upper() for r in matched_closes}
        if "MANUAL" in st_upper:
            close_status = "manual"
        elif close_actions and close_actions.issubset({"SELL", "TAKE_PROFIT"}):
            if realized_pnl is not None and realized_pnl > 0.004:
                close_status = "sold_profit"
            elif realized_pnl is not None and realized_pnl < -0.004:
                close_status = "sold_loss"
            else:
                close_status = "closed"
        elif realized_pnl is not None:
            if realized_pnl > 0.004:
                close_status = "win"
            elif realized_pnl < -0.004:
                close_status = "loss"
            else:
                close_status = "closed"
        else:
            close_status = "closed"

        if not pos.closed_at and matched_closes:
            pos.closed_at = matched_closes[-1].get("timestamp")

        pos.entry_cost_usd = round(entry_cost, 2)
        pos.cost_usd = round(entry_cost, 2)
        pos.payout_usd = round(max(0.0, payout), 2) if payout is not None else None
        pos.realized_pnl_usd = round(realized_pnl, 2) if realized_pnl is not None else None
        pos.roi_pct = roi_pct
        pos.close_status = close_status


def compute_financials(
    initial_balance: float,
    open_positions: list[PositionSnapshot],
    closed_positions: list[PositionSnapshot],
) -> BotFinancials:
    closed_turnover = round(sum(p.entry_cost_usd or p.cost_usd for p in closed_positions), 2)
    open_turnover = round(sum(p.cost_usd for p in open_positions), 2)
    total_turnover = round(closed_turnover + open_turnover, 2)

    wins = 0
    losses = 0
    wins_sum = 0.0
    losses_sum = 0.0
    realized_sum = 0.0
    for p in closed_positions:
        if p.realized_pnl_usd is None:
            continue
        realized_sum += p.realized_pnl_usd
        if p.realized_pnl_usd > 0.004:
            wins += 1
            wins_sum += p.realized_pnl_usd
        elif p.realized_pnl_usd < -0.004:
            losses += 1
            losses_sum += p.realized_pnl_usd

    decided = wins + losses
    win_rate = round((wins / decided) * 100.0, 1) if decided > 0 else None
    roi_turnover = round((realized_sum / closed_turnover) * 100.0, 1) if closed_turnover > 0.004 else None
    avg_win = round(wins_sum / wins, 2) if wins > 0 else None
    avg_loss = round(losses_sum / losses, 2) if losses > 0 else None

    # Closed-trade equity curve drawdown
    chron = sorted(
        [p for p in closed_positions if p.realized_pnl_usd is not None],
        key=lambda x: x.closed_at or "",
    )
    eq = initial_balance
    peak = initial_balance
    max_dd = 0.0
    max_dd_pct = 0.0
    for p in chron:
        eq += p.realized_pnl_usd or 0.0
        if eq > peak:
            peak = eq
        dd = max(0.0, peak - eq)
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / peak * 100.0) if peak > 0 else 0.0

    return BotFinancials(
        closed_count=len(closed_positions),
        open_count=len(open_positions),
        closed_turnover_usd=closed_turnover,
        open_turnover_usd=open_turnover,
        total_turnover_usd=total_turnover,
        roi_on_turnover_pct=roi_turnover,
        wins=wins,
        losses=losses,
        win_rate_pct=win_rate,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        max_drawdown_usd=round(max_dd, 2),
        max_drawdown_pct=round(max_dd_pct, 1),
    )


def _normalize_exec_mode(raw: str | None) -> str:
    val = (raw or "").strip().upper()
    if val in ("MICRO_LIVE", "LIVE"):
        return "MICRO_LIVE"
    if val in ("LIVE_DRY_RUN", "DRY_RUN", "DRY-RUN"):
        return "LIVE_DRY_RUN"
    if val == "PAPER":
        return "PAPER"
    return ""


def _env_exec_mode_for_target(target: BotTarget) -> str:
    """Resolve optional per-bot execution mode from live compose env vars (e.g. COPY_EXECUTION_MODE)."""
    mtype = target.module_type.strip().lower()
    prefix_map = {
        "poly_copy": "COPY",
        "poly_weather": "WEATHER",
        "poly_crypto": "CRYPTO",
        "poly_sport": "SPORT",
    }
    pref = prefix_map.get(mtype)
    if not pref:
        return ""
    explicit = _normalize_exec_mode(os.getenv(f"{pref}_EXECUTION_MODE"))
    if explicit:
        return explicit
    dry_raw = os.getenv(f"{pref}_LIVE_DRY_RUN")
    if dry_raw is not None and dry_raw.strip():
        return "MICRO_LIVE" if dry_raw.strip().lower() in ("0", "false", "no") else "LIVE_DRY_RUN"
    return ""


def detect_bot_execution_mode(
    target: BotTarget,
    conn: sqlite3.Connection | None,
    tbls: set[str],
    bot_meta: dict[str, str],
) -> str:
    """Detect actual execution mode (`PAPER` | `LIVE_DRY_RUN` | `MICRO_LIVE`) strictly read-only."""
    is_live_bot = target.id.strip().lower().startswith("live_") or _normalize_exec_mode(target.execution_mode) in (
        "MICRO_LIVE",
        "LIVE_DRY_RUN",
    )
    if not is_live_bot:
        return "PAPER"

    cfg_mode = _normalize_exec_mode(target.execution_mode)
    if cfg_mode in ("MICRO_LIVE", "LIVE_DRY_RUN"):
        return cfg_mode

    env_mode = _env_exec_mode_for_target(target)
    if env_mode in ("MICRO_LIVE", "LIVE_DRY_RUN"):
        return env_mode

    meta_mode = _normalize_exec_mode(bot_meta.get("execution_mode"))
    if meta_mode in ("MICRO_LIVE", "LIVE_DRY_RUN"):
        return meta_mode

    if conn is not None:
        try:
            if "trades_log" in tbls:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(trades_log)").fetchall()}
                if "execution_status" in cols:
                    row = conn.execute(
                        "SELECT execution_status, note FROM trades_log "
                        "WHERE bot_id = ? AND action IN ('BUY', 'SELL') ORDER BY id DESC LIMIT 1",
                        (target.id,),
                    ).fetchone()
                    if row is not None:
                        es = str(row["execution_status"] or "").strip().lower()
                        note = str(row["note"] or "").lower()
                        if es == "live" or "exec=live" in note:
                            return "MICRO_LIVE"
                        if es == "dry_run" or "exec=dry_run" in note:
                            return "LIVE_DRY_RUN"
                else:
                    row = conn.execute(
                        "SELECT note FROM trades_log "
                        "WHERE bot_id = ? AND action IN ('BUY', 'SELL') ORDER BY id DESC LIMIT 1",
                        (target.id,),
                    ).fetchone()
                    if row is not None:
                        note = str(row["note"] or "").lower()
                        if "exec=live" in note:
                            return "MICRO_LIVE"
                        if "exec=dry_run" in note:
                            return "LIVE_DRY_RUN"
            if "pending_orders" in tbls:
                cnt_row = conn.execute("SELECT COUNT(*) AS c FROM pending_orders").fetchone()
                if cnt_row and safe_int(cnt_row["c"]) > 0:
                    return "MICRO_LIVE"
        except Exception:
            pass

    return "LIVE_DRY_RUN"


def _probe_bot_mode_and_active_sync(target: BotTarget) -> tuple[bool, str]:
    """Lightweight read-only probe of (is_active, execution_mode) without full portfolio aggregation."""
    if not os.path.exists(target.db_path):
        return False, detect_bot_execution_mode(target, None, set(), {})
    conn = open_sqlite_ro(target.db_path)
    try:
        tbls = get_table_names(conn)
        is_active = False
        if "bots_state" in tbls:
            st_row = conn.execute("SELECT is_active FROM bots_state WHERE bot_id = ? LIMIT 1", (target.id,)).fetchone()
            if st_row is None:
                st_row = conn.execute("SELECT is_active FROM bots_state LIMIT 1").fetchone()
            if st_row is not None:
                is_active = bool(st_row["is_active"])
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            bot_meta = {
                str(r["meta_key"]): str(r["meta_value"])
                for r in conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (target.id,)).fetchall()
            }
        mode = detect_bot_execution_mode(target, conn, tbls, bot_meta)
        return is_active, mode
    except Exception:
        return False, detect_bot_execution_mode(target, None, set(), {})
    finally:
        conn.close()


def resolve_dynamic_env_badge(
    cfg: HubConfig,
    bots: Sequence[BotSnapshot] | None = None,
) -> str:
    """Dynamically determine Live hub badge (`[LIVE · MICRO-LIVE]` vs `[LIVE · DRY-RUN]`, or `""` for Paper).

    - Paper hub (`not cfg.is_live_hub`): always returns `""`.
    - Live hub: inspects active bots' actual `execution_mode` (falls back to all configured bots if all are paused).
      If any bot is in `MICRO_LIVE` / `LIVE` -> `[LIVE · MICRO-LIVE]`; if all are in `DRY-RUN` -> `[LIVE · DRY-RUN]`.
    """
    if not cfg.is_live_hub:
        return ""

    raw_badge = (cfg.env_badge or "").strip()
    dynamic_tokens = {"", "AUTO", "[LIVE]", "[LIVE · DRY-RUN]", "[LIVE · MICRO-LIVE]"}
    if raw_badge and raw_badge.upper() not in {t.upper() for t in dynamic_tokens}:
        return raw_badge

    if bots is not None:
        states = [(b.is_active, b.execution_mode) for b in bots]
    else:
        states = [_probe_bot_mode_and_active_sync(t) for t in cfg.bots]

    active_states = [st for st in states if st[0]]
    pool = active_states or states
    if any(str(mode or "").upper() in ("MICRO_LIVE", "LIVE") for _, mode in pool):
        return "[LIVE · MICRO-LIVE]"
    return "[LIVE · DRY-RUN]"


class TelemetryReader:
    def __init__(
        self,
        bots: tuple[BotTarget, ...],
        clob_cache_ttl_seconds: int = 15,
        enable_network: bool = True,
    ) -> None:
        self.bots = bots
        self.clob_cache_ttl = clob_cache_ttl_seconds
        self.enable_network = enable_network
        self._mid_cache: dict[str, tuple[float, float]] = {}
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0),
            headers={"User-Agent": "PolyTgHub/1.0", "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _fetch_midpoints(self, token_ids: list[str]) -> dict[str, float]:
        if not self.enable_network or not token_ids:
            return {}
        now = time.monotonic()
        result: dict[str, float] = {}
        missing: list[str] = []
        for tid in set(token_ids):
            if not tid:
                continue
            cached = self._mid_cache.get(tid)
            if cached and (now - cached[1]) < self.clob_cache_ttl:
                result[tid] = cached[0]
            else:
                missing.append(tid)

        if not missing:
            return result

        sem = asyncio.Semaphore(10)

        async def _one(tid: str) -> None:
            async with sem:
                try:
                    resp = await self._http.get(CLOB_MIDPOINT_URL, params={"token_id": tid})
                    if resp.status_code == 200:
                        mid = float(resp.json().get("mid"))
                        if 0.0 <= mid <= 1.0:
                            result[tid] = mid
                            self._mid_cache[tid] = (mid, time.monotonic())
                except Exception:
                    pass

        await asyncio.gather(*(_one(tid) for tid in missing))
        return result

    def _read_bot_sync(self, target: BotTarget, now_utc: datetime) -> BotSnapshot:
        snap = BotSnapshot(target=target)
        if not os.path.exists(target.db_path):
            snap.error = "db_not_found"
            return snap

        conn = open_sqlite_ro(target.db_path)
        try:
            tbls = get_table_names(conn)
            st_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (target.id,)).fetchone()
            if st_row is None:
                st_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
            st = dict(st_row) if st_row else {}

            snap.initial_balance_usd = round(safe_float(st.get("initial_balance_usd"), 2000.0), 2)
            snap.cash_usd = round(safe_float(st.get("cash_usd"), 0.0), 2)
            snap.peak_equity_usd = round(safe_float(st.get("peak_equity_usd"), snap.initial_balance_usd), 2)
            snap.daily_start_equity_usd = round(
                safe_float(st.get("daily_start_equity_usd"), snap.initial_balance_usd), 2
            )
            snap.is_active = bool(st.get("is_active", 0))
            snap.pause_reason = st.get("pause_reason")
            snap.display_status = "active" if snap.is_active else "paused"

            bot_meta: dict[str, str] = {}
            if "bot_meta" in tbls:
                bot_meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (target.id,)).fetchall()
                }
            snap.accounting_ok = bot_meta.get("accounting_ok") != "0"
            snap.execution_mode = detect_bot_execution_mode(target, conn, tbls, bot_meta)

            last_scan: dict[str, Any] = {}
            if bot_meta.get("last_scan_summary_json"):
                try:
                    parsed = json.loads(bot_meta["last_scan_summary_json"])
                    if isinstance(parsed, dict):
                        last_scan = parsed
                except Exception:
                    pass

            wallet_labels: dict[str, str] = {}
            if target.module_type == "poly_copy" and "tracked_wallets" in tbls:
                for r in conn.execute("SELECT address, label FROM tracked_wallets").fetchall():
                    wallet_labels[str(r["address"]).lower()] = str(r["label"] or r["address"][:10])

            tz_by_icao, tz_by_city = (
                load_station_timezones(target.stations_path)
                if target.module_type == "poly_weather"
                else ({}, {})
            )

            pos_rows = conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? ORDER BY opened_at DESC, id DESC",
                (target.id,),
            ).fetchall()

            horizons_map: dict[str, dict[str, Any]] = {}
            for r in pos_rows:
                d = dict(r)
                shares = safe_float(d.get("shares"))
                cost = safe_float(d.get("cost_usd"))
                entry_vwap = safe_float(d.get("entry_vwap"), safe_float(d.get("avg_entry_price")))
                status = str(d.get("status") or "OPEN")

                if target.module_type == "poly_weather":
                    city = str(d.get("city") or "")
                    bucket = str(d.get("bucket_label") or "")
                    tdate = str(d.get("target_date") or "")
                    h_tag = f"+{safe_int(d.get('horizon_days'))}d"
                    label = f"{city} · {bucket} ({tdate}, {h_tag})"
                    outcome = str(d.get("side") or "")
                    station_tz = tz_by_icao.get(str(d.get("station_icao") or "").upper()) or tz_by_city.get(city.lower())
                    settle_dt = calc_weather_settlement_utc(tdate, station_tz)
                elif target.module_type == "poly_crypto":
                    asset = str(d.get("asset") or "").upper()
                    s_lbl = str(d.get("strike_label") or "")
                    label = f"{asset} · {s_lbl}" if (asset and s_lbl) else str(d.get("question") or "")
                    outcome = str(d.get("side") or "")
                    settle_dt = parse_iso_utc(d.get("end_date"))
                    city = bucket = h_tag = ""
                elif target.module_type == "poly_sport":
                    label = str(d.get("match_title") or d.get("question") or "")
                    outcome = str(d.get("outcome") or "")
                    settle_dt = parse_iso_utc(d.get("start_time_utc"))
                    city = bucket = h_tag = ""
                else:
                    label = str(d.get("market_question") or d.get("question") or "")
                    outcome = str(d.get("outcome") or d.get("side") or "")
                    settle_dt = parse_iso_utc(d.get("end_date") or d.get("end_date_iso"))
                    city = bucket = h_tag = ""

                w_addr = str(d.get("source_wallet") or "").lower()
                pos = PositionSnapshot(
                    id=int(d["id"]),
                    bot_id=target.id,
                    bot_name=target.name,
                    bot_short=target.short_name,
                    bot_emoji=target.emoji,
                    condition_id=str(d.get("condition_id") or ""),
                    market_label=label,
                    outcome=outcome,
                    token_id=str(d.get("token_id") or ""),
                    shares=round(shares, 4),
                    entry_vwap=round(entry_vwap, 4),
                    cost_usd=round(cost, 2),
                    entry_cost_usd=round(cost, 2),
                    status=status,
                    opened_at=d.get("opened_at"),
                    closed_at=d.get("closed_at"),
                    settlement_utc=settle_dt,
                    win_profit_usd=round(max(0.0, shares) - cost, 2),
                    payout_usd=safe_float(d["payout_usd"]) if d.get("payout_usd") is not None else None,
                    realized_pnl_usd=safe_float(d["pnl_usd"]) if d.get("pnl_usd") is not None else None,
                    exit_price=safe_float(d["exit_price"]) if d.get("exit_price") is not None else None,
                    source_wallet=w_addr,
                    source_wallet_label=wallet_labels.get(w_addr, w_addr[:10] if w_addr else ""),
                    city=city,
                    bucket_label=bucket,
                    horizon_tag=h_tag,
                    sport=str(d.get("sport") or "").upper(),
                    asset=str(d.get("asset") or "").upper(),
                    edge_at_entry=safe_float(d["edge_at_entry"]) if d.get("edge_at_entry") is not None else None,
                )
                if status == "OPEN":
                    snap.open_positions.append(pos)
                    if target.module_type == "poly_weather" and h_tag:
                        hc = horizons_map.setdefault(h_tag, {"horizon": h_tag, "count": 0, "cost_usd": 0.0})
                        hc["count"] += 1
                        hc["cost_usd"] = round(hc["cost_usd"] + cost, 2)
                else:
                    snap.closed_positions.append(pos)

            enrich_closed_positions_ro(conn, target.id, snap.closed_positions)
            snap.closed_positions.sort(key=lambda p: (p.closed_at or "", p.id), reverse=True)

            # 24h activity metrics
            since_24h = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if "trades_log" in tbls:
                r24 = conn.execute(
                    """
                    SELECT SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                           SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') THEN 1 ELSE 0 END) AS closes,
                           COALESCE(SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') THEN pnl_usd ELSE 0.0 END), 0.0) AS pnl
                      FROM trades_log
                     WHERE bot_id = ? AND timestamp >= ?
                    """,
                    (target.id, since_24h),
                ).fetchone()
                if r24:
                    snap.buys_24h = safe_int(r24["buys"])
                    snap.closes_24h = safe_int(r24["closes"])
                    snap.realized_pnl_24h = round(safe_float(r24["pnl"]), 2)

            # Strategy-specific profile extras
            if target.module_type == "poly_copy" and "trades_log" in tbls:
                tracked_active: dict[str, bool] = {}
                if "tracked_wallets" in tbls:
                    for tr in conn.execute("SELECT LOWER(address) AS a, label, is_active FROM tracked_wallets").fetchall():
                        addr_l = str(tr["a"])
                        tracked_active[addr_l] = bool(tr["is_active"])
                        wallet_labels.setdefault(addr_l, str(tr["label"] or addr_l[:10]))

                w_rows = conn.execute(
                    """
                    SELECT LOWER(source_wallet) AS wallet,
                           SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                           SUM(CASE WHEN action = 'SKIP_SLIPPAGE' THEN 1 ELSE 0 END) AS skip_slippage,
                           AVG(CASE WHEN action = 'BUY' THEN slippage_pct END) AS avg_buy_slippage_pct,
                           SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                           SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd < 0 THEN 1 ELSE 0 END) AS losses,
                           COALESCE(SUM(CASE WHEN action IN ('SELL', 'RESOLVE') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl
                      FROM trades_log
                     WHERE bot_id = ? AND source_wallet IS NOT NULL AND source_wallet != ''
                     GROUP BY LOWER(source_wallet)
                    """,
                    (target.id,),
                ).fetchall()
                w_log_map = {str(wr["wallet"]): dict(wr) for wr in w_rows}

                # Aggregate unique markets, closed_markets, closed turnover, and W/L from enriched positions
                pos_by_w: dict[str, dict[str, Any]] = {}
                for p in snap.open_positions:
                    wa = p.source_wallet
                    if not wa:
                        continue
                    ent = pos_by_w.setdefault(
                        wa,
                        {"all_conds": set(), "closed_conds": set(), "closed_turn": 0.0, "c_wins": 0, "c_losses": 0, "open_cnt": 0, "closed_cnt": 0},
                    )
                    if p.condition_id:
                        ent["all_conds"].add(p.condition_id)
                    ent["open_cnt"] += 1
                for p in snap.closed_positions:
                    wa = p.source_wallet
                    if not wa:
                        continue
                    ent = pos_by_w.setdefault(
                        wa,
                        {"all_conds": set(), "closed_conds": set(), "closed_turn": 0.0, "c_wins": 0, "c_losses": 0, "open_cnt": 0, "closed_cnt": 0},
                    )
                    if p.condition_id:
                        ent["all_conds"].add(p.condition_id)
                        ent["closed_conds"].add(p.condition_id)
                    ent["closed_turn"] += float(p.entry_cost_usd or p.cost_usd or 0.0)
                    ent["closed_cnt"] += 1
                    if p.realized_pnl_usd is not None:
                        if p.realized_pnl_usd > 0.004:
                            ent["c_wins"] += 1
                        else:
                            ent["c_losses"] += 1

                all_w_addrs = set(tracked_active.keys()) | set(w_log_map.keys()) | set(pos_by_w.keys())
                whales_list: list[dict[str, Any]] = []
                for wa in sorted(all_w_addrs):
                    wr = w_log_map.get(wa, {})
                    pe = pos_by_w.get(wa, {})
                    wins_n = pe["c_wins"] if pe.get("closed_cnt", 0) > 0 else safe_int(wr.get("wins"))
                    losses_n = pe["c_losses"] if pe.get("closed_cnt", 0) > 0 else safe_int(wr.get("losses"))
                    realized_val = round(safe_float(wr.get("realized_pnl")), 2)
                    avg_sl_raw = wr.get("avg_buy_slippage_pct")
                    whales_list.append(
                        {
                            "address": wa,
                            "label": wallet_labels.get(wa, wa[:10]),
                            "is_active": tracked_active.get(wa, False),
                            "buys": safe_int(wr.get("buys")),
                            "skip_slippage": safe_int(wr.get("skip_slippage")),
                            "avg_buy_slippage_pct": round(safe_float(avg_sl_raw), 3) if avg_sl_raw is not None else None,
                            "unique_markets": len(pe.get("all_conds", set())),
                            "closed_markets": len(pe.get("closed_conds", set())),
                            "closed_positions_count": pe.get("closed_cnt", 0),
                            "open_positions_count": pe.get("open_cnt", 0),
                            "closed_turnover_usd": round(pe.get("closed_turn", 0.0), 2),
                            "wins": wins_n,
                            "losses": losses_n,
                            "realized_pnl": realized_val,
                            "realized_pnl_usd": realized_val,
                            "unrealized_pnl": 0.0,
                            "unrealized_pnl_usd": 0.0,
                            "total_pnl": realized_val,
                            "total_pnl_usd": realized_val,
                        }
                    )
                snap.top_whales = whales_list

            elif target.module_type == "poly_weather":
                snap.weather_horizons = sorted(horizons_map.values(), key=lambda x: x["horizon"])

            elif target.module_type == "poly_crypto":
                snap.crypto_summary = last_scan

            elif target.module_type == "poly_sport":
                snap.sport_summary = last_scan
                if snap.is_active and (
                    last_scan.get("mode") == "standby_awaiting_sharp_odds"
                    or "blocked_403" in str(last_scan.get("provider_status") or "")
                ):
                    snap.display_status = "standby"

        finally:
            conn.close()

        return snap

    async def collect_portfolio(self, now_utc: datetime | None = None) -> PortfolioSnapshot:
        now = now_utc or datetime.now(timezone.utc)
        bot_snaps: list[BotSnapshot] = []
        for target in self.bots:
            bot_snaps.append(await asyncio.to_thread(self._read_bot_sync, target, now))

        # Fetch live CLOB midpoints once across all open positions
        all_tids = [p.token_id for b in bot_snaps for p in b.open_positions if p.token_id]
        midpoints = await self._fetch_midpoints(all_tids)

        all_open: list[PositionSnapshot] = []
        all_closed: list[PositionSnapshot] = []

        tot_init = tot_cash = tot_open_cost = tot_open_mtm = tot_realized = tot_unreal = 0.0

        for b in bot_snaps:
            b_open_cost = 0.0
            b_open_mtm = 0.0
            whale_unreal: dict[str, float] = {}

            for p in b.open_positions:
                mtm_p = midpoints.get(p.token_id, p.entry_vwap)
                mtm_val = p.shares * mtm_p
                unreal = mtm_val - p.cost_usd
                p.mtm_price = round(mtm_p, 4)
                p.mtm_value_usd = round(mtm_val, 2)
                p.unrealized_pnl_usd = round(unreal, 2)
                b_open_cost += p.cost_usd
                b_open_mtm += mtm_val
                if p.source_wallet:
                    whale_unreal[p.source_wallet] = whale_unreal.get(p.source_wallet, 0.0) + unreal

            if b.top_whales:
                for w in b.top_whales:
                    u = round(whale_unreal.get(w["address"], 0.0), 2)
                    w["unrealized_pnl"] = u
                    w["unrealized_pnl_usd"] = u
                    w["total_pnl"] = round(w["realized_pnl"] + u, 2)
                    w["total_pnl_usd"] = w["total_pnl"]
                if _enrich_and_rank_whales is not None:
                    _enrich_and_rank_whales(b.top_whales)
                else:
                    b.top_whales.sort(key=lambda x: x["total_pnl"], reverse=True)

            b.open_cost_usd = round(b_open_cost, 2)
            b.open_mtm_value_usd = round(b_open_mtm, 2)
            b.realized_equity_usd = round(b.cash_usd + b_open_cost, 2)
            b.mtm_equity_usd = round(b.cash_usd + b_open_mtm, 2)
            b.realized_pnl_usd = round(b.realized_equity_usd - b.initial_balance_usd, 2)
            b.realized_pnl_pct = (
                round((b.realized_pnl_usd / b.initial_balance_usd) * 100.0, 2)
                if b.initial_balance_usd > 0
                else 0.0
            )
            b.unrealized_pnl_usd = round(b_open_mtm - b_open_cost, 2)
            b.unrealized_pnl_pct = (
                round((b.unrealized_pnl_usd / b_open_cost) * 100.0, 2)
                if b_open_cost > 0
                else 0.0
            )
            b.financials = compute_financials(b.initial_balance_usd, b.open_positions, b.closed_positions)

            tot_init += b.initial_balance_usd
            tot_cash += b.cash_usd
            tot_open_cost += b_open_cost
            tot_open_mtm += b_open_mtm
            tot_realized += b.realized_pnl_usd
            tot_unreal += b.unrealized_pnl_usd
            all_open.extend(b.open_positions)
            all_closed.extend(b.closed_positions)

        # Sort open positions by nearest settlement first
        all_open.sort(
            key=lambda p: (
                0 if p.settlement_utc is not None else 1,
                p.settlement_utc.timestamp() if p.settlement_utc is not None else float("inf"),
                p.bot_id,
                p.id,
            )
        )
        all_closed.sort(key=lambda p: (p.closed_at or "", p.id), reverse=True)

        realized_cap = round(tot_cash + tot_open_cost, 2)
        mtm_cap = round(tot_cash + tot_open_mtm, 2)
        return PortfolioSnapshot(
            collected_at_utc=now,
            bots=bot_snaps,
            initial_deposit_usd=round(tot_init, 2),
            realized_capital_usd=realized_cap,
            mtm_capital_usd=mtm_cap,
            cash_usd=round(tot_cash, 2),
            open_cost_usd=round(tot_open_cost, 2),
            realized_pnl_usd=round(tot_realized, 2),
            realized_pnl_pct=round((tot_realized / tot_init) * 100.0, 2) if tot_init > 0 else 0.0,
            unrealized_pnl_usd=round(tot_unreal, 2),
            unrealized_pnl_pct=round((tot_unreal / tot_open_cost) * 100.0, 2) if tot_open_cost > 0 else 0.0,
            total_pnl_usd=round(tot_realized + tot_unreal, 2),
            open_count=len(all_open),
            closed_count=len(all_closed),
            open_positions=all_open,
            closed_positions=all_closed,
        )
