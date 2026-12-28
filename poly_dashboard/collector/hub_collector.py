#!/usr/bin/env python3
"""Lightweight read-only telemetry collector for PolyHub on equicore-server.

Uses strictly the Python standard library (sqlite3, json, subprocess, urllib).
- Default mode (--action collect): strictly read-only SQLite URI (`mode=ro`,
  `PRAGMA busy_timeout=5000`, `PRAGMA query_only=ON`) — WAL-safe and non-blocking.
- Control mode (--action pause|resume --bot <bot_id>): safely updates only
  `bots_state.is_active`, `pause_reason`, and `updated_at` with `busy_timeout=5000`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo


def _load_whale_rating_module() -> Any:
    """Load pure-stdlib whale_rating.py without importing ai_analyst/__init__.py (which needs httpx)."""
    candidates = [
        Path(__file__).resolve().parent / "ai_analyst" / "whale_rating.py",
        Path("/app/ai_analyst/whale_rating.py"),
    ]
    if len(Path(__file__).resolve().parents) >= 3:
        candidates.append(Path(__file__).resolve().parents[2] / "ai_analyst" / "whale_rating.py")
    for p in candidates:
        if p.is_file():
            spec = importlib.util.spec_from_file_location("_polyhub_whale_rating", str(p))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError(f"whale_rating.py not found in {candidates}")


_whale_rating_mod = _load_whale_rating_module()
enrich_and_rank_whales = _whale_rating_mod.enrich_and_rank_whales

TOMSK_TZ = ZoneInfo("Asia/Tomsk")

DEFAULT_BOTS: list[dict[str, Any]] = [
    {
        "id": "poly_copy",
        "name": "Копитрейдер",
        "subtitle": "Копирование сделок китов Polymarket",
        "strategy_type": "Copy Trading",
        "module_type": "poly_copy",
        "icon": "users",
        "accent_color": "#38bdf8",
        "db_path": "/root/sim_bots/poly_copy/data/sim_bots.db",
        "container_name": "sim_poly_copy",
        "enabled": True,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_copy/config.json",
        },
    },
    {
        "id": "poly_weather",
        "name": "Погода v2",
        "subtitle": "Ансамблевый прогноз температур (METAR + Open-Meteo)",
        "strategy_type": "Weather Quant",
        "module_type": "poly_weather",
        "icon": "cloud-sun",
        "accent_color": "#10b981",
        "db_path": "/root/sim_bots/poly_weather/data/sim_weather.db",
        "container_name": "sim_poly_weather",
        "enabled": True,
        "extra_files": {
            "station_bias_path": "/root/sim_bots/poly_weather/data/station_bias.json",
            "stations_path": "/root/sim_bots/poly_weather/stations.json",
            "config_path": "/root/sim_bots/poly_weather/config.json",
        },
    },
    {
        "id": "poly_crypto",
        "name": "Крипто-опционы",
        "subtitle": "Опционная поверхность IV Deribit vs Polymarket (BTC / ETH / SOL, 6ч–14д)",
        "strategy_type": "Crypto Options",
        "module_type": "poly_crypto",
        "icon": "candlestick",
        "accent_color": "#8b5cf6",
        "db_path": "/root/sim_bots/poly_crypto/data/sim_crypto.db",
        "container_name": "sim_poly_crypto",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_crypto/config.json",
        },
    },
    {
        "id": "poly_sport",
        "name": "Спорт-Value",
        "subtitle": "Перекосы спортивных рынков Polymarket против sharp-линии Pinnacle (Power Devig)",
        "strategy_type": "Sports Value",
        "module_type": "poly_sport",
        "icon": "trophy",
        "accent_color": "#f59e0b",
        "db_path": "/root/sim_bots/poly_sport/data/sim_sport.db",
        "container_name": "sim_poly_sport",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_sport/config.json",
        },
    },
    {
        "id": "poly_arb",
        "env": "paper",
        "name": "Арбитраж",
        "subtitle": "Логические пары и NegRisk",
        "strategy_type": "Cross-Market Arb",
        "module_type": "poly_arb",
        "icon": "scale",
        "accent_color": "#14b8a6",
        "db_path": "/root/sim_bots/data/sim_arb.db",
        "container_name": "sim_poly_arb",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_arb/config.json",
        },
    },
    {
        "id": "poly_bonds",
        "env": "paper",
        "name": "Пост-фактум",
        "subtitle": "Выкуп свершившихся исходов",
        "strategy_type": "Settlement Bonds",
        "module_type": "poly_bonds",
        "icon": "shield-check",
        "accent_color": "#84cc16",
        "db_path": "/root/sim_bots/data/sim_bonds.db",
        "container_name": "sim_poly_bonds",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_bonds/config.json",
        },
    },
    {
        "id": "poly_trackers",
        "env": "paper",
        "name": "Трекеры",
        "subtitle": "Счётчики и модель Пуассона",
        "strategy_type": "Count Trackers",
        "module_type": "poly_trackers",
        "icon": "activity",
        "accent_color": "#ec4899",
        "db_path": "/root/sim_bots/data/sim_trackers.db",
        "container_name": "sim_poly_trackers",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_trackers/config.json",
        },
    },
    {
        "id": "poly_maker",
        "env": "paper",
        "name": "Мейкер",
        "subtitle": "Ликвидность и награды 0% fee",
        "strategy_type": "Maker Rewards",
        "module_type": "poly_maker",
        "icon": "layers",
        "accent_color": "#06b6d4",
        "db_path": "/root/sim_bots/data/sim_maker.db",
        "container_name": "sim_poly_maker",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/sim_bots/poly_maker/config.json",
        },
    },
    {
        "id": "poly_news",
        "name": "Снайпер новостей",
        "subtitle": "RSS-триггеры + Vertex AI Stage 1 & Скептик с Grounding",
        "strategy_type": "News AI Sniper",
        "module_type": "poly_news",
        "icon": "zap",
        "accent_color": "#a855f7",
        "db_path": "/root/sim_bots/poly_news/data/sim_news.db",
        "container_name": "sim_poly_news",
        "enabled": True,
        "archived": True,
        "extra_files": {
            "feeds_path": "/root/sim_bots/poly_news/feeds.json",
            "config_path": "/root/sim_bots/poly_news/config.json",
        },
    },
    {
        "id": "live_poly_copy",
        "env": "live",
        "name": "Копитрейдер [Live]",
        "subtitle": "Изолированный Live-контур · Белый список 5 китов ($200)",
        "strategy_type": "Copy Trading",
        "module_type": "poly_copy",
        "icon": "users",
        "accent_color": "#0ea5e9",
        "db_path": "/root/live_bots/poly_copy/data/live_copy.db",
        "container_name": "live_poly_copy",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "config_path": "/root/live_bots/poly_copy/config.json",
        },
    },
    {
        "id": "live_poly_weather",
        "env": "live",
        "name": "Погода v2 [Live]",
        "subtitle": "Изолированный Live-контур · Откалиброванный ансамбль ($200)",
        "strategy_type": "Weather Quant",
        "module_type": "poly_weather",
        "icon": "cloud-sun",
        "accent_color": "#10b981",
        "db_path": "/root/live_bots/poly_weather/data/live_weather.db",
        "container_name": "live_poly_weather",
        "enabled": True,
        "archived": False,
        "extra_files": {
            "station_bias_path": "/root/live_bots/poly_weather/data/station_bias.json",
            "stations_path": "/root/sim_bots/poly_weather/stations.json",
            "config_path": "/root/live_bots/poly_weather/config.json",
        },
    },
]

GEOBLOCK_CACHE_PATH = "/tmp/poly_hub_geoblock_cache.json"
GEOBLOCK_CACHE_TTL_SEC = 600
CLOB_MIDPOINT_URL = "https://clob.polymarket.com/midpoint?token_id={token_id}"
CLOB_BOOKS_BATCH_URL = "https://clob.polymarket.com/books"
CLOB_BOOK_URL = "https://clob.polymarket.com/book?token_id={token_id}"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
PROXY_ENV_PATH = os.getenv("POLY_PROXY_ENV_PATH", "/root/sim_bots/.proxy.env")
USER_AGENT = "PolyHubCollector/1.0"
RECENT_CLOSED_LIMIT = 30


def parse_hidden_bots(raw: str | Iterable[str] | None = None) -> frozenset[str]:
    """Parse DASHBOARD_HIDDEN_BOTS (comma-separated bot ids or module_types)."""
    if raw is None:
        raw = os.getenv("DASHBOARD_HIDDEN_BOTS", "")
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = [str(item) for item in raw]
    return frozenset(tok.strip().lower() for tok in items if str(tok).strip())


def is_bot_hidden(
    bot_or_id: dict[str, Any] | str | None,
    hidden_bots: frozenset[str] | Iterable[str] | str | None = None,
) -> bool:
    hidden = (
        hidden_bots
        if isinstance(hidden_bots, frozenset)
        else parse_hidden_bots(hidden_bots)
    )
    if not hidden or not bot_or_id:
        return False
    if isinstance(bot_or_id, dict):
        bid = str(bot_or_id.get("id") or "").strip().lower()
        mtype = str(bot_or_id.get("module_type") or "").strip().lower()
    else:
        bid = str(bot_or_id).strip().lower()
        mtype = ""
    base_id = bid[5:] if bid.startswith("live_") else bid
    return bool(
        (bid and bid in hidden)
        or (mtype and mtype in hidden)
        or (base_id and base_id in hidden)
    )


def _attach_feed_position_fields(item: dict[str, Any], *, is_open: bool) -> dict[str, Any]:
    """Guarantee Trade Feed fields (`current_price`, `entry_price`, `cost_usd`, `potential_payout_usd`, `shares`)."""
    entry_p = safe_float(item.get("entry_price"))
    if entry_p <= 0.0:
        entry_p = safe_float(item.get("entry_vwap"))
    if entry_p <= 0.0:
        entry_p = safe_float(item.get("effective_price"))
    shares = safe_float(item.get("shares"))
    cost = safe_float(item.get("cost_usd"))
    if cost <= 0.0 and item.get("entry_cost_usd") is not None:
        cost = safe_float(item.get("entry_cost_usd"))
    win_pot = item.get("win_potential") if isinstance(item.get("win_potential"), dict) else None
    pot_payout = (
        safe_float(win_pot.get("payout_usd"))
        if (win_pot is not None and win_pot.get("payout_usd") is not None)
        else shares
    )

    item["entry_price"] = round(entry_p, 4) if entry_p > 0.0 else None
    item["cost_usd"] = round(cost, 2)
    item["shares"] = round(shares, 4)
    item["potential_payout_usd"] = round(max(0.0, pot_payout), 2)

    if is_open:
        mtm_src = str(item.get("mtm_source") or "")
        if item.get("current_price") is not None:
            item["current_price"] = round(safe_float(item.get("current_price")), 4)
        elif mtm_src == "clob_mid" and item.get("mtm_price") is not None:
            item["current_price"] = round(safe_float(item.get("mtm_price")), 4)
        elif mtm_src != "entry_fallback" and item.get("mtm_price") is not None:
            item["current_price"] = round(safe_float(item.get("mtm_price")), 4)
        else:
            item["current_price"] = None
    else:
        if item.get("current_price") is not None:
            item["current_price"] = round(safe_float(item.get("current_price")), 4)
        elif item.get("exit_price") is not None:
            item["current_price"] = round(safe_float(item.get("exit_price")), 4)
        else:
            item["current_price"] = None
    return item


def build_recent_closed(
    bots_output: list[dict[str, Any]],
    limit: int = RECENT_CLOSED_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Aggregate closed positions across visible bots, sorted newest-first, capped at `limit`."""
    all_closed: list[dict[str, Any]] = []
    for bot in bots_output:
        if not isinstance(bot, dict) or bot.get("error"):
            continue
        bid = str(bot.get("id") or "")
        bname = str(bot.get("name") or bid)
        bcolor = str(bot.get("accent_color") or "#6366f1")
        mtype = str(bot.get("module_type") or "")
        for pos in bot.get("closed_positions") or []:
            if not isinstance(pos, dict):
                continue
            item = dict(pos)
            item.setdefault("bot_id", bid)
            item.setdefault("bot_name", bname)
            item.setdefault("bot_color", bcolor)
            if mtype:
                item.setdefault("module_type", mtype)
            _attach_feed_position_fields(item, is_open=False)
            all_closed.append(item)

    def _closed_sort_key(pos: dict[str, Any]) -> tuple[float, int]:
        dt = _parse_iso_utc(pos.get("closed_at")) or _parse_iso_utc(pos.get("opened_at"))
        ts = dt.timestamp() if dt is not None else 0.0
        return (ts, safe_int(pos.get("id")))

    all_closed.sort(key=_closed_sort_key, reverse=True)
    return all_closed[: max(0, int(limit))], len(all_closed)


def mask_proxy_url(raw: str | None) -> str:
    """Mask username:password credentials in a proxy URL before caching or returning."""
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw.strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        if not scheme or not host:
            return "***"
        if parsed.username or parsed.password:
            return f"{scheme}://***@{host}{port}"
        return f"{scheme}://{host}{port}"
    except Exception:
        return "***"


def load_proxy_url(env_path: str | None = None) -> str:
    """Load POLY_PROXY_URL from environment or chmod-600 .proxy.env file (never logged)."""
    direct = os.getenv("POLY_PROXY_URL", "").strip()
    if direct:
        return direct
    path = env_path or os.getenv("POLY_PROXY_ENV_PATH", PROXY_ENV_PATH)
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k.strip() == "POLY_PROXY_URL":
                    val = v.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1].strip()
                    return val
    except Exception:
        return ""
    return ""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def short_addr(addr: str) -> str:
    if not addr or len(addr) < 12:
        return addr or "-"
    return f"{addr[:6]}...{addr[-4:]}"


def calc_win_potential(shares: float, cost_usd: float) -> dict[str, float]:
    payout = max(0.0, safe_float(shares))
    cost = max(0.0, safe_float(cost_usd))
    net = payout - cost
    roi_pct = (net / cost * 100.0) if cost > 0.0 else 0.0
    return {
        "payout_usd": round(payout, 2),
        "net_profit_usd": round(net, 2),
        "roi_pct": round(roi_pct, 2),
    }


def _fmt_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_tomsk_iso(dt: datetime) -> str:
    return dt.astimezone(TOMSK_TZ).isoformat(timespec="seconds")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T23:59:59+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def enrich_closed_positions_from_trades_log(
    conn: sqlite3.Connection,
    bot_id: str,
    closed_positions: list[dict[str, Any]],
    log_table: str = "trades_log",
) -> None:
    """Enrich every closed position directly from the FULL log table (no LIMIT cutoff).

    Guarantees that high-volume SKIP_* bursts never evict BUY/SELL/RESOLVE records,
    and recovers original entry_cost_usd when SELL zeroes positions.cost_usd.
    Attaches: entry_cost_usd, cost_usd (recovered), payout_usd, realized_pnl_usd,
    pnl_usd, roi_pct, close_status, closed_at.
    """
    if not closed_positions:
        return

    tbls = get_table_names(conn)
    rows: list[dict[str, Any]] = []
    if log_table in tbls:
        sql = (
            f'SELECT * FROM "{log_table}" '
            "WHERE bot_id = ? AND action IN ('BUY', 'SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP') "
            "ORDER BY timestamp ASC, id ASC"
        )
        rows = [dict(r) for r in conn.execute(sql, (bot_id,)).fetchall()]

    buy_rows: list[tuple[int, datetime | None, dict[str, Any]]] = []
    close_rows: list[tuple[int, datetime | None, dict[str, Any]]] = []
    for r in rows:
        act = str(r.get("action") or "").upper()
        rid = safe_int(r.get("id"))
        dt = _parse_iso_utc(r.get("timestamp"))
        if act == "BUY":
            buy_rows.append((rid, dt, r))
        elif act in ("SELL", "RESOLVE", "TAKE_PROFIT", "ARB_EARLY_EXIT", "BOND_EARLY_EXIT", "BOND_DISPUTE_STOP", "TRACKER_TP"):
            close_rows.append((rid, dt, r))

    used_buy_ids: set[int] = set()
    used_close_ids: set[int] = set()

    def _matches_position(pos: dict[str, Any], row: dict[str, Any]) -> bool:
        p_tok = str(pos.get("token_id") or "").strip()
        r_tok = str(row.get("token_id") or "").strip()
        p_wallet = str(pos.get("source_wallet") or "").strip().lower()
        r_wallet = str(row.get("source_wallet") or "").strip().lower()
        if p_wallet and r_wallet and p_wallet != r_wallet:
            return False
        if p_tok and r_tok:
            return p_tok == r_tok

        p_city = str(pos.get("city") or "").strip().lower()
        r_city = str(row.get("city") or "").strip().lower()
        p_bucket = str(pos.get("bucket_label") or "").strip().lower()
        r_bucket = str(row.get("bucket_label") or "").strip().lower()
        p_side = str(pos.get("side") or pos.get("outcome") or "").strip().upper()
        r_side = str(row.get("side") or row.get("outcome") or "").strip().upper()
        if p_city and r_city and p_city == r_city:
            if (not p_bucket or not r_bucket or p_bucket == r_bucket) and (
                not p_side or not r_side or p_side == r_side
            ):
                return True

        p_mkt = str(pos.get("market_question") or pos.get("question") or pos.get("market_label") or "").strip().lower()
        r_mkt = str(row.get("market_question") or row.get("question") or "").strip().lower()
        if p_mkt and r_mkt and p_mkt == r_mkt and (not p_side or not r_side or p_side == r_side):
            return True
        return False

    # Process chronologically so repeated trades on the same token_id never cross-contaminate
    ordered = sorted(
        closed_positions,
        key=lambda p: (str(p.get("opened_at") or ""), str(p.get("closed_at") or ""), safe_int(p.get("id"))),
    )

    for pos in ordered:
        opened_dt = _parse_iso_utc(pos.get("opened_at"))
        closed_dt = _parse_iso_utc(pos.get("closed_at"))
        win_start = (opened_dt - timedelta(seconds=5)) if opened_dt is not None else None
        win_end = (closed_dt + timedelta(seconds=15)) if closed_dt is not None else None

        # 1. Match close rows (SELL / RESOLVE / TAKE_PROFIT)
        matched_closes: list[dict[str, Any]] = []
        if win_start is not None and win_end is not None:
            for rid, rdt, r in close_rows:
                if rid in used_close_ids or not _matches_position(pos, r):
                    continue
                if rdt is not None and win_start <= rdt <= win_end:
                    matched_closes.append(r)
                    used_close_ids.add(rid)

        if not matched_closes:
            best_close: tuple[float, int, dict[str, Any]] | None = None
            ref_dt = closed_dt or opened_dt
            for rid, rdt, r in close_rows:
                if rid in used_close_ids or not _matches_position(pos, r):
                    continue
                if ref_dt is not None and rdt is not None:
                    diff = abs((rdt - ref_dt).total_seconds())
                else:
                    diff = 0.0
                if best_close is None or diff < best_close[0]:
                    best_close = (diff, rid, r)
            if best_close is not None:
                matched_closes.append(best_close[2])
                used_close_ids.add(best_close[1])

        # 2. Match BUY rows in the same lifecycle window to recover entry_cost_usd when SELL zeroes cost_usd
        matched_buys: list[dict[str, Any]] = []
        if win_start is not None:
            buy_end = (closed_dt + timedelta(seconds=5)) if closed_dt is not None else None
            for rid, rdt, r in buy_rows:
                if rid in used_buy_ids or not _matches_position(pos, r):
                    continue
                if rdt is not None and rdt >= win_start and (buy_end is None or rdt <= buy_end):
                    matched_buys.append(r)
                    used_buy_ids.add(rid)

        raw_cost = safe_float(pos.get("cost_usd"))
        buy_cost_sum = sum(safe_float(r.get("size_usd")) for r in matched_buys)

        # 3. Compute exact realized PnL and net payout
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

        if realized_pnl is None and pos.get("pnl_usd") is not None:
            realized_pnl = safe_float(pos.get("pnl_usd"))

        if payout is None and pos.get("payout_usd") is not None:
            payout = max(0.0, safe_float(pos.get("payout_usd")))

        # Recover entry_cost_usd
        if raw_cost > 0.004:
            entry_cost = raw_cost
        elif buy_cost_sum > 0.004:
            entry_cost = buy_cost_sum
        elif payout is not None and realized_pnl is not None:
            entry_cost = max(0.0, payout - realized_pnl)
        else:
            entry_cost = 0.0

        if payout is None and realized_pnl is not None:
            if pos.get("exit_price") is not None and safe_float(pos.get("shares")) > 0:
                payout = max(0.0, safe_float(pos.get("shares")) * safe_float(pos.get("exit_price")))
            else:
                payout = max(0.0, entry_cost + realized_pnl)

        roi_pct = (
            round((realized_pnl / entry_cost) * 100.0, 1)
            if (realized_pnl is not None and entry_cost > 0.004)
            else None
        )

        # Classify close_status
        st_upper = str(pos.get("status") or "").upper()
        close_actions = {str(r.get("action") or "").upper() for r in matched_closes}
        if "MANUAL" in st_upper:
            close_status = "manual"
        elif close_actions and close_actions.issubset({"SELL", "TAKE_PROFIT", "ARB_EARLY_EXIT", "BOND_EARLY_EXIT", "BOND_DISPUTE_STOP", "TRACKER_TP"}):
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

        final_closed_at = pos.get("closed_at")
        if not final_closed_at and matched_closes:
            final_closed_at = matched_closes[-1].get("timestamp")

        recovered_entry_price = safe_float(pos.get("entry_price")) or safe_float(pos.get("entry_vwap"))
        if recovered_entry_price <= 0.0 and matched_buys:
            w_num = 0.0
            w_den = 0.0
            for br in matched_buys:
                bp = safe_float(br.get("price")) or safe_float(br.get("effective_price"))
                bs = safe_float(br.get("size_usd"))
                if 0.0 < bp <= 1.0:
                    weight = bs if bs > 0.0 else 1.0
                    w_num += bp * weight
                    w_den += weight
            if w_den > 0.0:
                recovered_entry_price = w_num / w_den
        if recovered_entry_price <= 0.0:
            sh = safe_float(pos.get("shares"))
            if sh > 0.0 and entry_cost > 0.0:
                implied = entry_cost / sh
                if 0.0 < implied <= 1.0:
                    recovered_entry_price = implied

        pos["entry_cost_usd"] = round(entry_cost, 2)
        pos["cost_usd"] = round(entry_cost, 2)
        if recovered_entry_price > 0.0:
            pos["entry_price"] = round(recovered_entry_price, 4)
            if safe_float(pos.get("entry_vwap")) <= 0.0:
                pos["entry_vwap"] = round(recovered_entry_price, 4)
        else:
            pos["entry_price"] = None
        pos["payout_usd"] = round(max(0.0, payout), 2) if payout is not None else None
        pos["realized_pnl_usd"] = round(realized_pnl, 2) if realized_pnl is not None else None
        pos["pnl_usd"] = pos["realized_pnl_usd"]
        pos["roi_pct"] = roi_pct
        pos["close_status"] = close_status
        pos["closed_at"] = final_closed_at
        _attach_feed_position_fields(pos, is_open=False)


def fetch_split_trades_log(
    conn: sqlite3.Connection,
    bot_id: str,
    exec_limit: int = 500,
    skip_limit: int = 180,
    log_table: str = "trades_log",
) -> list[dict[str, Any]]:
    """Fetch executed non-SKIP operations separately from recent SKIP_* noise so trades are never evicted."""
    exec_rows = conn.execute(
        f'SELECT * FROM "{log_table}" WHERE bot_id = ? AND action NOT LIKE \'SKIP_%\' '
        "ORDER BY timestamp DESC, id DESC LIMIT ?",
        (bot_id, exec_limit),
    ).fetchall()
    skip_rows = conn.execute(
        f'SELECT * FROM "{log_table}" WHERE bot_id = ? AND action LIKE \'SKIP_%\' '
        "ORDER BY timestamp DESC, id DESC LIMIT ?",
        (bot_id, skip_limit),
    ).fetchall()

    seen_ids: set[int] = set()
    merged: list[dict[str, Any]] = []
    for r in list(exec_rows) + list(skip_rows):
        d = dict(r)
        rid = safe_int(d.get("id"))
        if rid not in seen_ids:
            seen_ids.add(rid)
            merged.append(d)
    merged.sort(key=lambda x: (str(x.get("timestamp") or ""), safe_int(x.get("id"))), reverse=True)
    return merged


def _unknown_settlement() -> dict[str, Any]:
    return {
        "phase": "unknown",
        "source": "unknown",
        "market_end_utc": None,
        "resolve_start_utc": None,
        "resolve_end_utc": None,
        "market_end_tomsk": None,
        "resolve_start_tomsk": None,
        "resolve_end_tomsk": None,
        "local_timezone": None,
        "local_end_str": None,
        "seconds_to_market_end": None,
        "seconds_to_resolve_start": None,
        "is_within_24h": False,
    }


def load_station_timezones(stations_path: str | None) -> tuple[dict[str, str], dict[str, str]]:
    """Load ICAO -> IANA tz and city/alias (lower) -> IANA tz from stations.json."""
    by_icao: dict[str, str] = {}
    by_city: dict[str, str] = {}
    raw = read_json_file(stations_path)
    items: list[Any] = []
    if isinstance(raw, dict) and isinstance(raw.get("stations"), list):
        items = raw["stations"]
    elif isinstance(raw, list):
        items = raw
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
    return by_icao, by_city


def calc_weather_settlement(
    target_date: str | None,
    tz_name: str | None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute exact end-of-day UTC/Tomsk settlement & oracle window (+2h..+5h) for weather station."""
    if not target_date or not tz_name:
        return _unknown_settlement()
    try:
        parts = [int(x) for x in str(target_date).strip()[:10].split("-")]
        if len(parts) != 3:
            return _unknown_settlement()
        station_tz = ZoneInfo(tz_name)
        local_end = datetime(parts[0], parts[1], parts[2], 23, 59, 59, tzinfo=station_tz)
    except Exception:
        return _unknown_settlement()

    now = now_utc or datetime.now(timezone.utc)
    market_end_utc = local_end.astimezone(timezone.utc)
    resolve_start_utc = market_end_utc + timedelta(hours=2)
    resolve_end_utc = market_end_utc + timedelta(hours=5)
    phase = "awaiting_oracle" if now >= market_end_utc else "in_progress"
    sec_to_end = int((market_end_utc - now).total_seconds())
    sec_to_res = int((resolve_start_utc - now).total_seconds())
    tz_abbr = local_end.tzname() or tz_name

    return {
        "phase": phase,
        "source": "weather_station_tz",
        "market_end_utc": _fmt_utc_iso(market_end_utc),
        "resolve_start_utc": _fmt_utc_iso(resolve_start_utc),
        "resolve_end_utc": _fmt_utc_iso(resolve_end_utc),
        "market_end_tomsk": _fmt_tomsk_iso(market_end_utc),
        "resolve_start_tomsk": _fmt_tomsk_iso(resolve_start_utc),
        "resolve_end_tomsk": _fmt_tomsk_iso(resolve_end_utc),
        "local_timezone": tz_name,
        "local_end_str": f"{local_end.strftime('%Y-%m-%d %H:%M')} {tz_abbr}",
        "seconds_to_market_end": sec_to_end,
        "seconds_to_resolve_start": sec_to_res,
        "is_within_24h": phase == "awaiting_oracle" or (0 <= sec_to_end <= 86400),
    }


def calc_db_end_date_settlement(
    end_date_raw: str | None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    end_dt = _parse_iso_utc(end_date_raw)
    if end_dt is None:
        return _unknown_settlement()
    now = now_utc or datetime.now(timezone.utc)
    resolve_start = end_dt
    resolve_end = end_dt + timedelta(hours=2)
    phase = "awaiting_oracle" if now >= end_dt else "in_progress"
    sec_to_end = int((end_dt - now).total_seconds())
    return {
        "phase": phase,
        "source": "db_end_date",
        "market_end_utc": _fmt_utc_iso(end_dt),
        "resolve_start_utc": _fmt_utc_iso(resolve_start),
        "resolve_end_utc": _fmt_utc_iso(resolve_end),
        "market_end_tomsk": _fmt_tomsk_iso(end_dt),
        "resolve_start_tomsk": _fmt_tomsk_iso(resolve_start),
        "resolve_end_tomsk": _fmt_tomsk_iso(resolve_end),
        "local_timezone": "UTC",
        "local_end_str": end_dt.strftime("%Y-%m-%d %H:%M UTC"),
        "seconds_to_market_end": sec_to_end,
        "seconds_to_resolve_start": sec_to_end,
        "is_within_24h": phase == "awaiting_oracle" or (0 <= sec_to_end <= 86400),
    }


def calc_outcome_hint(
    mtm_price: float | None,
    mtm_source: str,
    cost_usd: float,
    win_potential: dict[str, float],
    unrealized_pnl_usd: float,
    mtm_value_usd: float,
) -> dict[str, Any]:
    """Smart expected outcome classification based on live CLOB price (`clob_mid` or `empty_bids_zero`)."""
    if mtm_source not in ("clob_mid", "empty_bids_zero") or mtm_price is None:
        return {
            "outcome_hint": "in_play",
            "expected_pnl_usd": round(unrealized_pnl_usd, 2),
            "expected_payout_usd": round(mtm_value_usd, 2),
        }
    if mtm_price >= 0.85:
        return {
            "outcome_hint": "likely_win",
            "expected_pnl_usd": round(safe_float(win_potential.get("net_profit_usd")), 2),
            "expected_payout_usd": round(safe_float(win_potential.get("payout_usd")), 2),
        }
    if mtm_price <= 0.15:
        return {
            "outcome_hint": "likely_loss",
            "expected_pnl_usd": round(-abs(cost_usd), 2),
            "expected_payout_usd": 0.0,
        }
    return {
        "outcome_hint": "in_play",
        "expected_pnl_usd": round(unrealized_pnl_usd, 2),
        "expected_payout_usd": round(mtm_value_usd, 2),
    }


def _settlement_sort_key(pos: dict[str, Any]) -> tuple[int, float, int]:
    s = pos.get("settlement") or {}
    phase = s.get("phase") or "unknown"
    end_dt = _parse_iso_utc(s.get("market_end_utc"))
    ts = end_dt.timestamp() if end_dt is not None else float("inf")
    if phase == "awaiting_oracle":
        return (0, ts, safe_int(pos.get("id")))
    if phase == "in_progress":
        return (1, ts, safe_int(pos.get("id")))
    return (2, float("inf"), safe_int(pos.get("id")))


def pick_next_settlement(open_positions: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not open_positions:
        return None
    nearest = min(open_positions, key=_settlement_sort_key)
    s = nearest.get("settlement") or {}
    crypto_short = (
        f"{nearest.get('asset')} {nearest.get('strike_label')}"
        if nearest.get("asset") and nearest.get("strike_label")
        else None
    )
    short_label = (
        nearest.get("city")
        or crypto_short
        or nearest.get("match_title")
        or nearest.get("market_question")
        or nearest.get("question")
        or nearest.get("market_label")
        or "Позиция"
    )
    return {
        "position_id": nearest.get("id"),
        "label": str(short_label),
        "market_label": str(nearest.get("market_label") or short_label),
        "outcome": str(nearest.get("outcome") or ""),
        "phase": s.get("phase", "unknown"),
        "market_end_utc": s.get("market_end_utc"),
        "resolve_start_utc": s.get("resolve_start_utc"),
        "resolve_end_utc": s.get("resolve_end_utc"),
        "market_end_tomsk": s.get("market_end_tomsk"),
        "resolve_start_tomsk": s.get("resolve_start_tomsk"),
        "resolve_end_tomsk": s.get("resolve_end_tomsk"),
        "local_timezone": s.get("local_timezone"),
        "seconds_to_market_end": s.get("seconds_to_market_end"),
    }


def open_sqlite_ro(db_path: str) -> sqlite3.Connection:
    resolved = os.path.expanduser(db_path)
    if not os.path.exists(resolved):
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def get_table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r["name"]) for r in rows}


def get_table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(r["name"]) for r in rows}


def file_size_bytes(path: str) -> int:
    try:
        resolved = os.path.expanduser(path)
        total = os.path.getsize(resolved) if os.path.exists(resolved) else 0
        wal = resolved + "-wal"
        if os.path.exists(wal):
            total += os.path.getsize(wal)
        return total
    except OSError:
        return 0


def read_json_file(path: str | None) -> Any:
    if not path:
        return None
    resolved = os.path.expanduser(path)
    if not os.path.exists(resolved):
        return None
    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# External network helpers (CLOB midpoints & Geoblock, gracefully optional)
# ---------------------------------------------------------------------------


def fetch_geoblock(
    no_network: bool = False,
    proxy_url: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    effective_proxy = proxy_url.strip() if isinstance(proxy_url, str) else load_proxy_url()
    proxy_masked = mask_proxy_url(effective_proxy)

    if no_network:
        return {
            "blocked": None,
            "ip": "offline",
            "country": "-",
            "region": "-",
            "via_proxy": bool(effective_proxy),
            "proxy_masked": proxy_masked,
            "cached": False,
            "checked_at": utc_now_iso(),
        }

    now = time.time()
    if not force:
        try:
            if os.path.exists(GEOBLOCK_CACHE_PATH):
                with open(GEOBLOCK_CACHE_PATH, "r", encoding="utf-8") as fh:
                    cached = json.load(fh)
                if (
                    now - safe_float(cached.get("_ts"), 0.0) < GEOBLOCK_CACHE_TTL_SEC
                    and str(cached.get("proxy_masked") or "") == proxy_masked
                ):
                    return {
                        "blocked": cached.get("blocked"),
                        "ip": cached.get("ip", "?"),
                        "country": cached.get("country", "?"),
                        "region": cached.get("region", ""),
                        "via_proxy": bool(cached.get("via_proxy", bool(effective_proxy))),
                        "proxy_masked": proxy_masked,
                        "cached": True,
                        "checked_at": cached.get("checked_at", utc_now_iso()),
                    }
        except Exception:
            pass

    try:
        req = urllib.request.Request(GEOBLOCK_URL, headers={"User-Agent": USER_AGENT})
        if effective_proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": effective_proxy, "https": effective_proxy})
            )
            resp_ctx = opener.open(req, timeout=6.0)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=3.5)
        with resp_ctx as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        result = {
            "blocked": bool(payload.get("blocked", False)),
            "ip": str(payload.get("ip") or "?"),
            "country": str(payload.get("country") or "?"),
            "region": str(payload.get("region") or ""),
            "via_proxy": bool(effective_proxy),
            "proxy_masked": proxy_masked,
            "cached": False,
            "checked_at": utc_now_iso(),
        }
        try:
            cache_data = dict(result)
            cache_data["_ts"] = now
            with open(GEOBLOCK_CACHE_PATH, "w", encoding="utf-8") as fh:
                json.dump(cache_data, fh)
        except Exception:
            pass
        return result
    except Exception as exc:
        err_msg = str(exc)
        if effective_proxy:
            err_msg = err_msg.replace(effective_proxy, proxy_masked)
        return {
            "blocked": None,
            "ip": "error",
            "country": "?",
            "region": "",
            "via_proxy": bool(effective_proxy),
            "proxy_masked": proxy_masked,
            "error": err_msg,
            "cached": False,
            "checked_at": utc_now_iso(),
        }


def _extract_book_best_bid_ask(book: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """Extract `(best_bid, best_ask)` from a CLOB orderbook dict safely."""
    if not isinstance(book, dict):
        return None, None
    best_bid: float | None = None
    for lvl in book.get("bids") or []:
        if not isinstance(lvl, dict):
            continue
        p = safe_float(lvl.get("price"), -1.0)
        sz = safe_float(lvl.get("size"), 0.0)
        if 0.0 <= p <= 1.0 and sz > 0.0:
            if best_bid is None or p > best_bid:
                best_bid = p
    best_ask: float | None = None
    for lvl in book.get("asks") or []:
        if not isinstance(lvl, dict):
            continue
        p = safe_float(lvl.get("price"), -1.0)
        sz = safe_float(lvl.get("size"), 0.0)
        if 0.0 <= p <= 1.0 and sz > 0.0:
            if best_ask is None or p < best_ask:
                best_ask = p
    return best_bid, best_ask


def price_from_orderbook(book: dict[str, Any] | None) -> tuple[float | None, str]:
    """Compute honest liquidation MTM price from a CLOB orderbook, mirroring live_poly_copy/sim_poly_copy:

    - `book is None` (API error) -> `(None, "entry_fallback")` (never falsely zero out on API outage).
    - Valid book with active `bids` -> `(best_bid, "clob_mid")` (honest bid-MTM matching bots).
    - Valid book with `bids == []` and active `ask` (e.g. losing unsettled token `ask=$0.001`) ->
      `(0.0, "empty_bids_zero")` (never inflate dead losing tokens back to entry price!).
    - Valid book with both `bids` and `asks` empty -> `(None, "entry_fallback")`.
    """
    if book is None or not isinstance(book, dict):
        return None, "entry_fallback"
    best_bid, best_ask = _extract_book_best_bid_ask(book)
    if best_bid is not None:
        return best_bid, "clob_mid"
    if best_ask is not None:
        return 0.0, "empty_bids_zero"
    return None, "entry_fallback"


def _fetch_single_orderbook(token_id: str) -> tuple[str, dict[str, Any] | None]:
    url = CLOB_BOOK_URL.format(token_id=token_id)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if isinstance(payload, dict) and ("bids" in payload or "asks" in payload):
            return token_id, payload
    except Exception:
        pass
    return token_id, None


def fetch_clob_orderbooks(token_ids: list[str], no_network: bool = False) -> dict[str, dict[str, Any]]:
    """Batch fetch CLOB orderbooks via `POST /books` (with single `GET /book` fallback)."""
    unique_ids = sorted({str(t).strip() for t in token_ids if str(t).strip()})
    if no_network or not unique_ids:
        return {}
    books: dict[str, dict[str, Any]] = {}
    chunk_size = 40
    for i in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[i : i + chunk_size]
        body = json.dumps([{"token_id": tid} for tid in chunk]).encode("utf-8")
        req = urllib.request.Request(
            CLOB_BOOKS_BATCH_URL,
            data=body,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict):
                        aid = str(item.get("asset_id") or item.get("token_id") or "").strip()
                        if aid:
                            books[aid] = item
                continue
        except Exception:
            pass

        missing_chunk = [tid for tid in chunk if tid not in books]
        if missing_chunk:
            workers = min(8, len(missing_chunk))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for tid, book in pool.map(_fetch_single_orderbook, missing_chunk):
                    if book is not None:
                        books[tid] = book
    return books


def _fetch_single_midpoint(token_id: str) -> tuple[str, float | None]:
    url = CLOB_MIDPOINT_URL.format(token_id=token_id)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        mid = payload.get("mid")
        if mid is not None:
            val = float(mid)
            if 0.0 <= val <= 1.0:
                return token_id, val
    except Exception:
        pass
    return token_id, None


def fetch_clob_midpoints(token_ids: list[str], no_network: bool = False) -> dict[str, float]:
    unique_ids = sorted({str(t).strip() for t in token_ids if str(t).strip()})
    if no_network or not unique_ids:
        return {}
    prices: dict[str, float] = {}
    workers = min(8, len(unique_ids))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for tid, price in pool.map(_fetch_single_midpoint, unique_ids):
            if price is not None:
                prices[tid] = price
    return prices


# ---------------------------------------------------------------------------
# VPS system & Docker collectors
# ---------------------------------------------------------------------------


def _read_proc_stat_cpu() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            line = fh.readline()
        parts = line.split()
        if not parts or parts[0] != "cpu":
            return None
        nums = [int(x) for x in parts[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return idle, total
    except Exception:
        return None


def collect_system_metrics(no_network: bool = False) -> dict[str, Any]:
    cpu_cores = os.cpu_count() or 1
    cpu_pct: float | None = None
    s1 = _read_proc_stat_cpu()
    if s1 is not None:
        time.sleep(0.12)
        s2 = _read_proc_stat_cpu()
        if s2 is not None:
            d_total = s2[1] - s1[1]
            d_idle = s2[0] - s1[0]
            if d_total > 0:
                cpu_pct = round((1.0 - d_idle / d_total) * 100.0, 1)

    load_avg = [0.0, 0.0, 0.0]
    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as fh:
            parts = fh.read().split()
            load_avg = [round(float(parts[0]), 2), round(float(parts[1]), 2), round(float(parts[2]), 2)]
    except Exception:
        pass

    if cpu_pct is None and load_avg[0] > 0:
        cpu_pct = round(min(100.0, (load_avg[0] / cpu_cores) * 100.0), 1)

    uptime_seconds = 0
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            uptime_seconds = int(float(fh.read().split()[0]))
    except Exception:
        pass

    ram_total_mb = 0.0
    ram_avail_mb = 0.0
    swap_total_mb = 0.0
    swap_free_mb = 0.0
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if ":" in line:
                    k, v = line.split(":", 1)
                    num = v.strip().split()[0]
                    meminfo[k.strip()] = int(num)
        ram_total_mb = round(meminfo.get("MemTotal", 0) / 1024.0, 1)
        ram_avail_mb = round(meminfo.get("MemAvailable", meminfo.get("MemFree", 0)) / 1024.0, 1)
        swap_total_mb = round(meminfo.get("SwapTotal", 0) / 1024.0, 1)
        swap_free_mb = round(meminfo.get("SwapFree", 0) / 1024.0, 1)
    except Exception:
        pass

    ram_used_mb = round(max(0.0, ram_total_mb - ram_avail_mb), 1)
    ram_pct = round((ram_used_mb / ram_total_mb * 100.0), 1) if ram_total_mb > 0 else 0.0
    swap_used_mb = round(max(0.0, swap_total_mb - swap_free_mb), 1)
    swap_pct = round((swap_used_mb / swap_total_mb * 100.0), 1) if swap_total_mb > 0 else 0.0

    disk_total_gb = 0.0
    disk_used_gb = 0.0
    disk_free_gb = 0.0
    disk_pct = 0.0
    try:
        st = os.statvfs("/")
        total_b = st.f_blocks * st.f_frsize
        free_b = st.f_bavail * st.f_frsize
        used_b = total_b - (st.f_bfree * st.f_frsize)
        disk_total_gb = round(total_b / (1024**3), 2)
        disk_used_gb = round(used_b / (1024**3), 2)
        disk_free_gb = round(free_b / (1024**3), 2)
        disk_pct = round((used_b / total_b * 100.0), 1) if total_b > 0 else 0.0
    except Exception:
        pass

    containers = collect_docker_containers()
    geoblock = fetch_geoblock(no_network=no_network)

    return {
        "hostname": os.uname().nodename if hasattr(os, "uname") else "equicore-server",
        "collected_at": utc_now_iso(),
        "cpu": {
            "cores": cpu_cores,
            "percent": cpu_pct if cpu_pct is not None else 0.0,
            "load_avg": load_avg,
        },
        "ram": {
            "total_mb": ram_total_mb,
            "used_mb": ram_used_mb,
            "available_mb": ram_avail_mb,
            "percent": ram_pct,
        },
        "swap": {
            "total_mb": swap_total_mb,
            "used_mb": swap_used_mb,
            "percent": swap_pct,
        },
        "disk": {
            "total_gb": disk_total_gb,
            "used_gb": disk_used_gb,
            "free_gb": disk_free_gb,
            "percent": disk_pct,
        },
        "uptime_seconds": uptime_seconds,
        "geoblock": geoblock,
        "containers": containers,
    }


def _parse_mem_to_mb(mem_str: str) -> float:
    s = mem_str.strip()
    for suffix, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1.0 / 1024.0), ("GB", 1000.0), ("MB", 1.0), ("kB", 1.0 / 1000.0), ("B", 1.0 / (1024.0 * 1024.0))):
        if s.endswith(suffix):
            try:
                return round(float(s[: -len(suffix)].strip()) * factor, 2)
            except ValueError:
                return 0.0
    return 0.0


def _collect_docker_via_control_bridge() -> list[dict[str, Any]]:
    """Query read-only allowlisted container status via host control bridge (no docker.sock in dashboard)."""
    sock_path = os.getenv("CONTROL_SOCKET_PATH", "/run/poly_control/control.sock").strip()
    secret = os.getenv("CONTROL_BRIDGE_SECRET", "").strip()
    if not sock_path or not secret or not os.path.exists(sock_path) or not hasattr(socket, "AF_UNIX"):
        return []
    try:
        payload = (json.dumps({"token": secret, "action": "docker_status"}, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(8.0)
            s.connect(sock_path)
            s.sendall(payload)
            chunks: list[bytes] = []
            total = 0
            while total < 262_144:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
                total += len(data)
                if b"\n" in data:
                    break
        raw = b"".join(chunks).decode("utf-8").strip()
        parsed = json.loads(raw) if raw else {}
        if isinstance(parsed, dict) and parsed.get("ok") and isinstance(parsed.get("containers"), list):
            return list(parsed["containers"])
    except Exception:
        return []
    return []


def collect_docker_containers() -> list[dict[str, Any]]:
    ps_map: dict[str, dict[str, Any]] = {}
    try:
        out = subprocess.check_output(
            ["docker", "ps", "-a", "--format", "{{.Names}}|{{.Image}}|{{.Status}}|{{.RunningFor}}"],
            stderr=subprocess.DEVNULL,
            timeout=6,
            text=True,
        )
        for line in out.strip().splitlines():
            parts = line.split("|")
            if len(parts) >= 4:
                name = parts[0].strip()
                status = parts[2].strip()
                ps_map[name] = {
                    "name": name,
                    "image": parts[1].strip(),
                    "status": status,
                    "running": status.lower().startswith("up"),
                    "running_for": parts[3].strip(),
                    "cpu_pct": 0.0,
                    "mem_usage": "-",
                    "mem_used_mb": 0.0,
                    "mem_pct": 0.0,
                    "net_io": "-",
                }
    except Exception:
        return _collect_docker_via_control_bridge()

    try:
        stats_out = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}"],
            stderr=subprocess.DEVNULL,
            timeout=8,
            text=True,
        )
        for line in stats_out.strip().splitlines():
            parts = line.split("|")
            if len(parts) >= 5:
                name = parts[0].strip()
                if name not in ps_map:
                    ps_map[name] = {
                        "name": name,
                        "image": "",
                        "status": "Up",
                        "running": True,
                        "running_for": "",
                    }
                cpu_str = parts[1].strip().rstrip("%")
                mem_usage = parts[2].strip()
                mem_used_part = mem_usage.split("/")[0].strip() if "/" in mem_usage else mem_usage
                mem_pct_str = parts[3].strip().rstrip("%")
                ps_map[name].update(
                    {
                        "cpu_pct": round(safe_float(cpu_str), 2),
                        "mem_usage": mem_usage,
                        "mem_used_mb": _parse_mem_to_mb(mem_used_part),
                        "mem_pct": round(safe_float(mem_pct_str), 2),
                        "net_io": parts[4].strip(),
                    }
                )
    except Exception:
        pass

    result = list(ps_map.values())
    priority = {
        "sim_poly_copy": 0,
        "sim_poly_weather": 1,
        "sim_poly_crypto": 2,
        "sim_poly_sport": 3,
        "sim_poly_arb": 4,
        "sim_poly_bonds": 5,
        "sim_poly_trackers": 6,
        "sim_poly_maker": 7,
        "poly_tg_hub": 8,
        "sim_poly_news": 9,
        "n8n": 10,
    }
    result.sort(key=lambda c: (priority.get(c["name"], 99), -safe_float(c.get("mem_used_mb"), 0.0), c["name"]))
    return result


# ---------------------------------------------------------------------------
# Sparkline & daily activity helpers
# ---------------------------------------------------------------------------


def build_sparkline(
    initial_balance: float,
    realized_events: list[tuple[str, float]],
    current_realized_equity: float,
    current_mtm_equity: float,
    open_positions_count: int,
) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    running = initial_balance
    if realized_events:
        first_ts = realized_events[0][0]
        points.append({"label": first_ts[:10], "value": round(initial_balance, 2)})
        for ts, pnl in realized_events:
            running += pnl
            points.append({"label": ts[:16].replace("T", " "), "value": round(running, 2)})
    else:
        points.append({"label": "Старт", "value": round(initial_balance, 2)})
        if open_positions_count > 0:
            mid_val = (initial_balance + current_mtm_equity) / 2.0
            points.append({"label": "Вход", "value": round(current_realized_equity, 2)})
            points.append({"label": "Динамика", "value": round(mid_val, 2)})
        else:
            points.append({"label": "Ожидание", "value": round(current_realized_equity, 2)})

    points.append({"label": "Сейчас (MTM)", "value": round(current_mtm_equity, 2)})
    if len(points) > 24:
        step = max(1, len(points) // 22)
        sampled = points[::step]
        if sampled[-1] != points[-1]:
            sampled.append(points[-1])
        points = sampled
    return points


def extract_date(ts: str | None) -> str:
    if not ts or len(ts) < 10:
        return utc_now_iso()[:10]
    return str(ts)[:10]


def fetch_bot_daily_stats(
    conn: sqlite3.Connection,
    bot_id: str,
    log_table: str = "trades_log",
    include_llm_cost: bool = False,
) -> list[dict[str, Any]]:
    """Aggregate per-day execution, win/loss, turnover, payout, and realized PnL from full log table."""
    llm_col = ", COALESCE(SUM(est_cost_usd), 0.0) AS llm_cost_usd" if include_llm_cost else ""
    rows = conn.execute(
        f"""
        SELECT SUBSTR(timestamp, 1, 10) AS day,
               SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
               SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP', 'REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD') THEN 1 ELSE 0 END) AS closes,
               SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP', 'REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD') AND pnl_usd > 0.004 THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP', 'REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD') AND pnl_usd < -0.004 THEN 1 ELSE 0 END) AS losses,
               SUM(CASE WHEN action LIKE 'SKIP_%' THEN 1 ELSE 0 END) AS skips,
               COALESCE(SUM(CASE WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP', 'REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl_usd,
               COALESCE(SUM(CASE WHEN action = 'BUY' THEN size_usd ELSE 0.0 END), 0.0) AS buy_volume_usd,
               COALESCE(
                   SUM(
                       CASE
                           WHEN action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP', 'TRACKER_TP', 'REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD') THEN
                               CASE
                                   WHEN COALESCE(size_usd, 0.0) > COALESCE(fee_usd, 0.0)
                                   THEN COALESCE(size_usd, 0.0) - COALESCE(fee_usd, 0.0)
                                   ELSE 0.0
                               END
                           ELSE 0.0
                       END
                   ),
                   0.0
               ) AS payout_usd{llm_col}
          FROM "{log_table}"
         WHERE bot_id = ?
         GROUP BY SUBSTR(timestamp, 1, 10)
         ORDER BY day ASC
        """,
        (bot_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "date": str(r["day"]),
            "buys": safe_int(r["buys"]),
            "closes": safe_int(r["closes"]),
            "wins": safe_int(r["wins"]),
            "losses": safe_int(r["losses"]),
            "skips": safe_int(r["skips"]),
            "realized_pnl_usd": round(safe_float(r["realized_pnl_usd"]), 2),
            "buy_volume_usd": round(safe_float(r["buy_volume_usd"]), 2),
            "payout_usd": round(safe_float(r["payout_usd"]), 2),
        }
        if include_llm_cost:
            item["llm_cost_usd"] = round(safe_float(r["llm_cost_usd"]), 5)
        out.append(item)
    return out


def build_bot_pnl_series(
    daily_stats: list[dict[str, Any]],
    initial_balance: float,
    current_unrealized_pnl: float,
) -> list[dict[str, Any]]:
    """Build per-bot cumulative daily PnL series strictly from that bot's own daily_stats."""
    if not daily_stats:
        return []
    series: list[dict[str, Any]] = []
    cum_realized = 0.0
    for idx, day in enumerate(daily_stats):
        cum_realized = round(cum_realized + safe_float(day.get("realized_pnl_usd")), 2)
        is_last = idx == len(daily_stats) - 1
        mtm_delta = round(current_unrealized_pnl, 2) if is_last else 0.0
        series.append(
            {
                "date": day["date"],
                "realized_pnl_usd": cum_realized,
                "mtm_pnl_usd": round(cum_realized + mtm_delta, 2),
                "portfolio_mtm_usd": round(initial_balance + cum_realized + mtm_delta, 2),
                "daily_realized_pnl_usd": round(safe_float(day.get("realized_pnl_usd")), 2),
                "buys": safe_int(day.get("buys")),
                "closes": safe_int(day.get("closes")),
                "wins": safe_int(day.get("wins")),
                "losses": safe_int(day.get("losses")),
                "skips": safe_int(day.get("skips")),
                "buy_volume_usd": round(safe_float(day.get("buy_volume_usd")), 2),
                "payout_usd": round(safe_float(day.get("payout_usd")), 2),
            }
        )
    return series


# ---------------------------------------------------------------------------
# Bot-specific collectors (strictly matching verified VPS schemas)
# ---------------------------------------------------------------------------


def collect_poly_copy(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns (bot_payload, raw_open_positions_for_mtm, unified_events)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tracked_rows = conn.execute(
            "SELECT address, label, is_active, last_processed_ts FROM tracked_wallets ORDER BY label"
        ).fetchall()
        wallet_labels: dict[str, str] = {}
        tracked_meta: dict[str, dict[str, Any]] = {}
        for r in tracked_rows:
            addr_l = str(r["address"]).lower()
            lbl = str(r["label"] or short_addr(addr_l))
            wallet_labels[addr_l] = lbl
            tracked_meta[addr_l] = {
                "address": addr_l,
                "label": lbl,
                "is_active": bool(r["is_active"]),
                "last_processed_ts": safe_int(r["last_processed_ts"]),
            }

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY opened_at DESC, id DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        for r in pos_rows:
            d = dict(r)
            w_addr = str(d.get("source_wallet") or "").lower()
            entry_price = safe_float(d.get("avg_entry_price"))
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "market_label": d.get("market_question", ""),
                "market_question": d.get("market_question", ""),
                "token_id": str(d.get("token_id") or ""),
                "outcome": str(d.get("outcome") or ""),
                "shares": round(shares, 4),
                "entry_vwap": round(entry_price, 4),
                "cost_usd": round(cost, 2),
                "source_wallet": w_addr,
                "source_wallet_label": wallet_labels.get(w_addr, short_addr(w_addr)),
                "status": str(d.get("status") or "OPEN"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(
                    d.get("end_date") or d.get("end_date_iso"),
                    now_utc=now_utc,
                ),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
            else:
                closed_positions.append(item)

        # Compute exact closed-position financials directly from FULL trades_log (no LIMIT cutoff)
        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        # Optional category metadata from poly_copy/config.json
        wallet_categories: dict[str, str] = {}
        cfg_path_raw = str((bot_cfg.get("extra_files") or {}).get("config_path") or "").strip()
        if not cfg_path_raw:
            cand_cfg = Path(db_path).resolve().parent.parent / "config.json"
            if cand_cfg.exists():
                cfg_path_raw = str(cand_cfg)
        if cfg_path_raw and os.path.exists(cfg_path_raw):
            try:
                raw_copy_cfg = json.loads(Path(cfg_path_raw).read_text(encoding="utf-8"))
                for item in raw_copy_cfg.get("tracked_wallets") or []:
                    if isinstance(item, dict) and item.get("address"):
                        wallet_categories[str(item["address"]).strip().lower()] = str(
                            item.get("category") or ""
                        ).strip()
            except Exception:
                pass

        # Compute per-whale position metrics (unique markets, closed markets, closed turnover, exact W/L)
        pos_stats_by_wallet: dict[str, dict[str, Any]] = {}
        for p_item in open_positions:
            wa = str(p_item.get("source_wallet") or "").lower()
            if not wa:
                continue
            ps = pos_stats_by_wallet.setdefault(
                wa,
                {
                    "all_conds": set(),
                    "closed_conds": set(),
                    "closed_positions_count": 0,
                    "closed_turnover_usd": 0.0,
                    "closed_wins": 0,
                    "closed_losses": 0,
                },
            )
            cid = str(p_item.get("condition_id") or "")
            if cid:
                ps["all_conds"].add(cid)

        for p_item in closed_positions:
            wa = str(p_item.get("source_wallet") or "").lower()
            if not wa:
                continue
            ps = pos_stats_by_wallet.setdefault(
                wa,
                {
                    "all_conds": set(),
                    "closed_conds": set(),
                    "closed_positions_count": 0,
                    "closed_turnover_usd": 0.0,
                    "closed_wins": 0,
                    "closed_losses": 0,
                },
            )
            cid = str(p_item.get("condition_id") or "")
            if cid:
                ps["all_conds"].add(cid)
                ps["closed_conds"].add(cid)
            ps["closed_positions_count"] += 1
            ps["closed_turnover_usd"] += safe_float(
                p_item.get("entry_cost_usd"), safe_float(p_item.get("cost_usd"))
            )
            r_pnl_pos = p_item.get("realized_pnl_usd")
            if r_pnl_pos is not None:
                if safe_float(r_pnl_pos) > 0.004:
                    ps["closed_wins"] += 1
                else:
                    ps["closed_losses"] += 1

        # Wallet aggregation
        wallet_rows = conn.execute(
            """
            SELECT LOWER(source_wallet) AS wallet,
                   SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                   SUM(CASE WHEN action = 'SELL' THEN 1 ELSE 0 END) AS sells,
                   SUM(CASE WHEN action = 'RESOLVE' THEN 1 ELSE 0 END) AS resolves,
                   SUM(CASE WHEN action = 'SKIP_SLIPPAGE' THEN 1 ELSE 0 END) AS skip_slippage,
                   SUM(CASE WHEN action = 'SKIP_FILTER' THEN 1 ELSE 0 END) AS skip_filter,
                   SUM(CASE WHEN action = 'SKIP_MARKET_CAP' THEN 1 ELSE 0 END) AS skip_market_cap,
                   SUM(CASE WHEN action = 'SKIP_DEDUP_COOLDOWN' THEN 1 ELSE 0 END) AS skip_dedup_cooldown,
                   SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN action IN ('SELL', 'RESOLVE') AND pnl_usd < 0 THEN 1 ELSE 0 END) AS losses,
                   COALESCE(SUM(CASE WHEN action IN ('SELL', 'RESOLVE') THEN pnl_usd ELSE 0.0 END), 0.0) AS realized_pnl_usd,
                   AVG(CASE WHEN action = 'BUY' THEN slippage_pct END) AS avg_buy_slippage_pct,
                   AVG(CASE WHEN action = 'SKIP_SLIPPAGE' THEN slippage_pct END) AS avg_skip_slippage_pct
              FROM trades_log
             WHERE bot_id = ? AND source_wallet IS NOT NULL AND source_wallet != ''
             GROUP BY LOWER(source_wallet)
            """,
            (bot_id,),
        ).fetchall()

        wallets_by_addr: dict[str, dict[str, Any]] = {}
        for r in wallet_rows:
            addr = str(r["wallet"])
            meta = tracked_meta.get(addr, {})
            ps = pos_stats_by_wallet.get(addr, {})
            lbl = meta.get("label") or short_addr(addr)
            cat = wallet_categories.get(addr) or (lbl.split(" · ", 1)[1].strip() if " · " in lbl else "")
            closed_pos_cnt = int(ps.get("closed_positions_count", 0))
            wins = int(ps["closed_wins"]) if closed_pos_cnt > 0 else safe_int(r["wins"])
            losses = int(ps["closed_losses"]) if closed_pos_cnt > 0 else safe_int(r["losses"])
            closed_turn = round(safe_float(ps.get("closed_turnover_usd", 0.0)), 2)
            uniq_mkts = len(ps.get("all_conds", set()))
            closed_mkts = len(ps.get("closed_conds", set()))
            wallets_by_addr[addr] = {
                "address": addr,
                "label": lbl,
                "category": cat,
                "is_active": meta.get("is_active", False),
                "last_processed_ts": meta.get("last_processed_ts", 0),
                "buys": safe_int(r["buys"]),
                "sells": safe_int(r["sells"]),
                "resolves": safe_int(r["resolves"]),
                "skip_slippage": safe_int(r["skip_slippage"]),
                "skip_filter": safe_int(r["skip_filter"]),
                "skip_market_cap": safe_int(r["skip_market_cap"]),
                "skip_dedup_cooldown": safe_int(r["skip_dedup_cooldown"]),
                "unique_markets": uniq_mkts,
                "closed_markets": closed_mkts,
                "closed_positions_count": closed_pos_cnt,
                "closed_turnover_usd": closed_turn,
                "total_turnover_usd": closed_turn,
                "wins": wins,
                "losses": losses,
                "win_rate_pct": round((wins / (wins + losses) * 100.0), 1) if (wins + losses) > 0 else 0.0,
                "realized_pnl_usd": round(safe_float(r["realized_pnl_usd"]), 2),
                "avg_buy_slippage_pct": round(safe_float(r["avg_buy_slippage_pct"]), 3) if r["avg_buy_slippage_pct"] is not None else None,
                "avg_skip_slippage_pct": round(safe_float(r["avg_skip_slippage_pct"]), 3) if r["avg_skip_slippage_pct"] is not None else None,
                "open_positions_count": 0,
                "open_cost_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
            }

        for addr, meta in tracked_meta.items():
            if addr not in wallets_by_addr:
                lbl = meta["label"]
                cat = wallet_categories.get(addr) or (lbl.split(" · ", 1)[1].strip() if " · " in lbl else "")
                wallets_by_addr[addr] = {
                    "address": addr,
                    "label": lbl,
                    "category": cat,
                    "is_active": meta["is_active"],
                    "last_processed_ts": meta["last_processed_ts"],
                    "buys": 0,
                    "sells": 0,
                    "resolves": 0,
                    "skip_slippage": 0,
                    "skip_filter": 0,
                    "skip_market_cap": 0,
                    "skip_dedup_cooldown": 0,
                    "unique_markets": 0,
                    "closed_markets": 0,
                    "closed_positions_count": 0,
                    "closed_turnover_usd": 0.0,
                    "total_turnover_usd": 0.0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate_pct": 0.0,
                    "realized_pnl_usd": 0.0,
                    "avg_buy_slippage_pct": None,
                    "avg_skip_slippage_pct": None,
                    "open_positions_count": 0,
                    "open_cost_usd": 0.0,
                    "unrealized_pnl_usd": 0.0,
                }

        # Action counts & daily stats
        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(pnl_usd), 0.0) AS pnl, COALESCE(SUM(fee_usd), 0.0) AS fees FROM trades_log WHERE bot_id = ? GROUP BY action",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)
        total_skips = sum(cnt for act, cnt in action_counts.items() if act.startswith("SKIP_"))
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips * 100.0), 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(action_counts.items(), key=lambda x: -x[1])
            if act.startswith("SKIP_")
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=180, log_table="trades_log")
        trades_log: list[dict[str, Any]] = []
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            w_addr = str(d.get("source_wallet") or "").lower()
            w_label = wallet_labels.get(w_addr, short_addr(w_addr)) if w_addr else "-"
            d["source_wallet_label"] = w_label
            trades_log.append(d)
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("market_question") or "-",
                    "subtitle": f"Кит: {w_label} · Исход: {d.get('outcome') or '-'}",
                    "side": d.get("outcome") or "",
                    "price": safe_float(d.get("sim_price"), safe_float(d.get("wallet_price"))),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
    finally:
        conn.close()

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Copy Trading"),
        "module_type": "poly_copy",
        "icon": bot_cfg.get("icon", "users"),
        "accent_color": bot_cfg.get("accent_color", "#38bdf8"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": state.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "wallets": list(wallets_by_addr.values()),
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": trades_log,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_weather(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    extra = bot_cfg.get("extra_files") or {}
    tz_by_icao, tz_by_city = load_station_timezones(
        extra.get("stations_path") or "/root/sim_bots/poly_weather/stations.json"
    )
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        meta_rows = conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)).fetchall()
        bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY target_date ASC, opened_at DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        horizon_counts: dict[str, dict[str, Any]] = {}

        for r in pos_rows:
            d = dict(r)
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            h_days = safe_int(d.get("horizon_days"))
            h_tag = f"+{h_days}d"
            city = str(d.get("city") or "")
            bucket = str(d.get("bucket_label") or "")
            tdate = str(d.get("target_date") or "")
            station_icao = str(d.get("station_icao") or "")
            station_tz = tz_by_icao.get(station_icao.upper()) or tz_by_city.get(city.lower())
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "city": city,
                "station_icao": station_icao,
                "target_date": tdate,
                "horizon_days": h_days,
                "horizon_tag": h_tag,
                "bucket_label": bucket,
                "market_label": f"{city} · {bucket} ({tdate}, {h_tag})",
                "outcome": str(d.get("side") or ""),
                "side": str(d.get("side") or ""),
                "token_id": str(d.get("token_id") or ""),
                "shares": round(shares, 4),
                "entry_vwap": round(entry_vwap, 4),
                "effective_price": round(safe_float(d.get("effective_price")), 4),
                "model_prob": round(safe_float(d.get("model_prob")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "cost_usd": round(cost, 2),
                "status": str(d.get("status") or "OPEN"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_weather_settlement(tdate, station_tz, now_utc=now_utc),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
                hc = horizon_counts.setdefault(h_tag, {"horizon": h_tag, "count": 0, "cost_usd": 0.0})
                hc["count"] += 1
                hc["cost_usd"] = round(hc["cost_usd"] + cost, 2)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(fee_usd), 0.0) AS fees FROM trades_log WHERE bot_id = ? GROUP BY action ORDER BY cnt DESC",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)

        total_skips = sum(cnt for act, cnt in action_counts.items() if act.startswith("SKIP_"))
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips * 100.0), 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(action_counts.items(), key=lambda x: -x[1])
            if act.startswith("SKIP_")
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        # Combine all non-skip trades + recent skips so executed trades are never evicted
        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=180, log_table="trades_log")

        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            h_tag = f"+{safe_int(d.get('horizon_days'))}d"
            edge_pct = safe_float(d.get("net_edge")) * 100.0 if d.get("net_edge") is not None else None
            edge_str = f" · Edge {edge_pct:+.1f}%" if edge_pct is not None else ""
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": f"{d.get('city', '')} · {d.get('bucket_label', '')} ({d.get('target_date', '')}, {h_tag})",
                    "subtitle": f"Сторона: {d.get('side', '')}{edge_str}",
                    "side": d.get("side") or "",
                    "price": d.get("market_vwap"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
    finally:
        conn.close()

    # Read station_bias.json
    extra = bot_cfg.get("extra_files") or {}
    sb_raw = read_json_file(extra.get("station_bias_path"))
    station_bias_payload: dict[str, Any] = {
        "updated_at": None,
        "lookback_days": 0,
        "calibrated_count": 0,
        "total_count": 0,
        "stations": [],
    }
    if isinstance(sb_raw, dict):
        stations_dict = sb_raw.get("stations") or {}
        stations_list: list[dict[str, Any]] = []
        if isinstance(stations_dict, dict):
            for icao, info in stations_dict.items():
                if not isinstance(info, dict):
                    continue
                rmse = safe_float(info.get("rmse"))
                raw_rmse = safe_float(info.get("raw_rmse"))
                stations_list.append(
                    {
                        "icao": str(info.get("icao") or icao),
                        "city": str(info.get("city") or ""),
                        "unit": str(info.get("unit") or "C"),
                        "bias": round(safe_float(info.get("bias")), 3),
                        "rmse": round(rmse, 3),
                        "raw_rmse": round(raw_rmse, 3),
                        "improvement": round(raw_rmse - rmse, 3),
                        "samples": safe_int(info.get("samples")),
                        "calibrated": bool(info.get("calibrated", False)),
                        "source": str(info.get("source") or ""),
                        "updated_at": info.get("updated_at"),
                    }
                )
        stations_list.sort(key=lambda s: (s["city"], s["icao"]))
        station_bias_payload = {
            "updated_at": sb_raw.get("updated_at"),
            "lookback_days": safe_int(sb_raw.get("lookback_days")),
            "calibrated_count": safe_int(sb_raw.get("calibrated_count"), len(stations_list)),
            "total_count": safe_int(sb_raw.get("total_count"), len(stations_list)),
            "stations": stations_list,
        }

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Weather Quant"),
        "module_type": "poly_weather",
        "icon": bot_cfg.get("icon", "cloud-sun"),
        "accent_color": bot_cfg.get("accent_color", "#10b981"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "horizon_summary": sorted(horizon_counts.values(), key=lambda x: x["horizon"]),
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
            "station_bias": station_bias_payload,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_news(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    extra = bot_cfg.get("extra_files") or {}
    news_cfg = read_json_file(extra.get("config_path")) or {}
    vertex_cfg = news_cfg.get("vertex") if isinstance(news_cfg, dict) else {}
    if not isinstance(vertex_cfg, dict):
        vertex_cfg = {}
    daily_limit = safe_int(vertex_cfg.get("max_llm_calls_per_day"), 200)
    stage1_model = str(vertex_cfg.get("stage1_model") or "gemini-3-flash-preview")
    stage2_model = str(vertex_cfg.get("stage2_model") or "gemini-3-flash-preview")

    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY opened_at DESC, id DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        for r in pos_rows:
            d = dict(r)
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "market_label": d.get("question", ""),
                "question": d.get("question", ""),
                "outcome": str(d.get("side") or ""),
                "side": str(d.get("side") or ""),
                "token_id": str(d.get("token_id") or ""),
                "event_type": d.get("event_type", ""),
                "news_title": d.get("news_title", ""),
                "news_url": d.get("news_url", ""),
                "news_source": d.get("news_source", ""),
                "adjusted_prob": round(safe_float(d.get("adjusted_prob")), 4),
                "entry_vwap": round(entry_vwap, 4),
                "effective_price": round(safe_float(d.get("effective_price")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "shares": round(shares, 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 2),
                "status": str(d.get("status") or "OPEN"),
                "exit_price": d.get("exit_price"),
                "pnl_usd": d.get("pnl_usd"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(
                    d.get("end_date") or d.get("end_date_iso"),
                    now_utc=now_utc,
                ),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="signals_log")

        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(fee_usd), 0.0) AS fees FROM signals_log WHERE bot_id = ? GROUP BY action ORDER BY cnt DESC",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)

        tot_row = conn.execute(
            """
            SELECT COUNT(*) AS signals_total,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in_total,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out_total,
                   COALESCE(SUM(est_cost_usd), 0.0) AS cost_total_usd,
                   SUM(CASE WHEN skeptic_note_ru IS NOT NULL AND skeptic_note_ru != '' THEN 1 ELSE 0 END) AS skeptic_checks,
                   MIN(timestamp) AS first_signal_at,
                   MAX(timestamp) AS last_signal_at
              FROM signals_log
             WHERE bot_id = ?
            """,
            (bot_id,),
        ).fetchone()
        tot = dict(tot_row) if tot_row else {}

        articles_total = safe_int(conn.execute("SELECT COUNT(*) FROM seen_articles").fetchone()[0])
        cooldowns_count = safe_int(conn.execute("SELECT COUNT(*) FROM market_cooldowns WHERE bot_id = ?", (bot_id,)).fetchone()[0])

        seen_src_rows = conn.execute(
            "SELECT source, COUNT(*) AS cnt, MAX(seen_at) AS last_seen FROM seen_articles GROUP BY source ORDER BY cnt DESC"
        ).fetchall()
        seen_by_source = {
            str(r["source"]): {"articles_count": safe_int(r["cnt"]), "last_seen": r["last_seen"]}
            for r in seen_src_rows
        }

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="signals_log", include_llm_cost=True)

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM signals_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        sig_rows = conn.execute(
            "SELECT * FROM signals_log WHERE bot_id = ? ORDER BY timestamp DESC, id DESC LIMIT 150",
            (bot_id,),
        ).fetchall()

        signals_log: list[dict[str, Any]] = []
        unified_events: list[dict[str, Any]] = []
        for r in sig_rows:
            d = dict(r)
            d["risk_flags"] = parse_json_list(d.get("risk_flags_json"))
            d["grounding_urls"] = parse_json_list(d.get("grounding_urls_json"))
            d.pop("risk_flags_json", None)
            d.pop("grounding_urls_json", None)
            signals_log.append(d)
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or d.get("news_title") or "-",
                    "subtitle": f"{d.get('news_source') or 'RSS'} · {d.get('news_title') or ''}",
                    "side": d.get("side") or "",
                    "price": d.get("market_vwap"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("summary_ru") or d.get("note") or "",
                    "url": d.get("news_url") or "",
                }
            )
    finally:
        conn.close()

    # Merge configured RSS feeds with live seen_articles stats
    feeds_raw = read_json_file(extra.get("feeds_path"))
    rss_feeds: list[dict[str, Any]] = []
    matched_sources: set[str] = set()
    if isinstance(feeds_raw, list):
        for f in feeds_raw:
            if not isinstance(f, dict):
                continue
            fname = str(f.get("name") or f.get("id") or "")
            stat = seen_by_source.get(fname, {})
            if fname in seen_by_source:
                matched_sources.add(fname)
            rss_feeds.append(
                {
                    "id": str(f.get("id") or fname),
                    "name": fname,
                    "category": str(f.get("category") or "general"),
                    "tier": safe_int(f.get("tier"), 2),
                    "enabled": bool(f.get("enabled", True)),
                    "url": str(f.get("url") or ""),
                    "articles_count": stat.get("articles_count", 0),
                    "last_seen": stat.get("last_seen"),
                }
            )
    for src, stat in seen_by_source.items():
        if src not in matched_sources:
            rss_feeds.append(
                {
                    "id": src.lower().replace(" ", "_"),
                    "name": src,
                    "category": "other",
                    "tier": 2,
                    "enabled": True,
                    "url": "",
                    "articles_count": stat["articles_count"],
                    "last_seen": stat["last_seen"],
                }
            )
    rss_feeds.sort(key=lambda x: (-x["articles_count"], x["tier"], x["name"]))

    llm_calls_today = safe_int(state.get("llm_calls_today"))
    llm_cost_today = round(safe_float(state.get("llm_cost_today_usd")), 5)

    vertex_ai = {
        "stage1_model": stage1_model,
        "stage2_model": stage2_model,
        "daily_limit": daily_limit,
        "today": {
            "day_key": state.get("day_key") or utc_now_iso()[:10],
            "calls": llm_calls_today,
            "quota_pct": round((llm_calls_today / daily_limit * 100.0), 1) if daily_limit > 0 else 0.0,
            "tokens_in": safe_int(state.get("llm_tokens_in_today")),
            "tokens_out": safe_int(state.get("llm_tokens_out_today")),
            "cost_usd": llm_cost_today,
            "articles_scanned": safe_int(state.get("articles_scanned_today")),
        },
        "all_time": {
            "signals_total": safe_int(tot.get("signals_total")),
            "skeptic_checks": safe_int(tot.get("skeptic_checks")),
            "tokens_in": safe_int(tot.get("tokens_in_total")),
            "tokens_out": safe_int(tot.get("tokens_out_total")),
            "cost_usd": round(safe_float(tot.get("cost_total_usd")), 5),
            "articles_seen_total": articles_total,
            "active_cooldowns": cooldowns_count,
            "first_signal_at": tot.get("first_signal_at"),
            "last_signal_at": tot.get("last_signal_at"),
        },
    }

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "News AI Sniper"),
        "module_type": "poly_news",
        "icon": bot_cfg.get("icon", "zap"),
        "accent_color": bot_cfg.get("accent_color", "#a855f7"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "daily_realized_pnl_usd": round(safe_float(state.get("daily_realized_pnl_usd"), 0.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": state.get("day_key"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "vertex_ai": vertex_ai,
            "rss_feeds": rss_feeds,
            "signals_log": signals_log,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_crypto(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_crypto (Deribit IV vs Polymarket paper bot)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    extra = bot_cfg.get("extra_files") or {}
    crypto_cfg = read_json_file(extra.get("config_path")) or {}
    raw_caps = crypto_cfg.get("max_exposure_per_asset_usd") if isinstance(crypto_cfg, dict) else {}
    asset_caps: dict[str, float] = {
        "BTC": safe_float((raw_caps or {}).get("BTC"), 320.0),
        "ETH": safe_float((raw_caps or {}).get("ETH"), 320.0),
        "SOL": safe_float((raw_caps or {}).get("SOL"), 200.0),
    }

    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_rows = conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)).fetchall()
            bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}

        last_scan_summary: dict[str, Any] = {}
        raw_summary_json = bot_meta.get("last_scan_summary_json")
        if raw_summary_json:
            try:
                parsed_sum = json.loads(raw_summary_json)
                if isinstance(parsed_sum, dict):
                    last_scan_summary = parsed_sum
            except Exception:
                pass

        assets_live = last_scan_summary.get("assets") if isinstance(last_scan_summary.get("assets"), dict) else {}

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY end_date ASC, opened_at DESC, id DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        open_by_asset: dict[str, dict[str, Any]] = {}

        for r in pos_rows:
            d = dict(r)
            asset = str(d.get("asset") or "").upper()
            mtype = str(d.get("market_type") or "")
            strike_label = str(d.get("strike_label") or "")
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            spot_entry = safe_float(d.get("spot_at_entry"))
            live_asset = assets_live.get(asset) if isinstance(assets_live, dict) else None
            current_spot = (
                safe_float(live_asset.get("deribit_spot"), spot_entry)
                if isinstance(live_asset, dict)
                else spot_entry
            )
            end_date = str(d.get("end_date") or "")
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "question": d.get("question", ""),
                "asset": asset,
                "market_type": mtype,
                "strike_low": safe_float(d.get("strike_low")),
                "strike_high": safe_float(d.get("strike_high")) if d.get("strike_high") is not None else None,
                "strike_label": strike_label,
                "market_label": f"{asset} · {strike_label}" if (asset and strike_label) else (d.get("question") or ""),
                "end_date": end_date,
                "spot_at_entry": round(spot_entry, 4),
                "current_spot": round(current_spot, 4),
                "forward_at_entry": round(safe_float(d.get("forward_at_entry")), 4),
                "iv_at_entry": round(safe_float(d.get("iv_at_entry")), 4),
                "outcome": str(d.get("side") or ""),
                "side": str(d.get("side") or ""),
                "token_id": str(d.get("token_id") or ""),
                "shares": round(shares, 4),
                "entry_vwap": round(entry_vwap, 4),
                "effective_price": round(safe_float(d.get("effective_price")), 4),
                "model_prob": round(safe_float(d.get("model_prob")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 2),
                "exit_price": d.get("exit_price"),
                "payout_usd": d.get("payout_usd"),
                "pnl_usd": d.get("pnl_usd"),
                "status": str(d.get("status") or "OPEN"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(end_date, now_utc=now_utc),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
                ae = open_by_asset.setdefault(asset, {"count": 0, "cost_usd": 0.0})
                ae["count"] += 1
                ae["cost_usd"] = round(ae["cost_usd"] + cost, 2)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(fee_usd), 0.0) AS fees FROM trades_log WHERE bot_id = ? GROUP BY action ORDER BY cnt DESC",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)

        total_skips = sum(cnt for act, cnt in action_counts.items() if act.startswith("SKIP_"))
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips * 100.0), 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(action_counts.items(), key=lambda x: -x[1])
            if act.startswith("SKIP_")
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=180, log_table="trades_log")

        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            asset = str(d.get("asset") or "")
            s_lbl = str(d.get("strike_label") or "")
            iv_val = d.get("iv_used")
            edge_val = d.get("net_edge")
            sub_parts: list[str] = []
            if asset and s_lbl:
                sub_parts.append(f"{asset} · {s_lbl}")
            elif asset:
                sub_parts.append(asset)
            if iv_val is not None:
                sub_parts.append(f"IV {safe_float(iv_val) * 100.0:.1f}%")
            if edge_val is not None:
                sub_parts.append(f"Edge {safe_float(edge_val) * 100.0:+.1f}%")
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or (f"{asset} · {s_lbl}".strip(" ·") or "-"),
                    "subtitle": " · ".join(sub_parts),
                    "side": d.get("side") or "",
                    "price": d.get("market_vwap"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
    finally:
        conn.close()

    # Build per-asset exposure + live Deribit telemetry cards (BTC / ETH / SOL)
    asset_order = ["BTC", "ETH", "SOL"]
    for a in sorted(set(list(asset_caps.keys()) + list(open_by_asset.keys()))):
        if a and a not in asset_order:
            asset_order.append(a)
    asset_exposure: list[dict[str, Any]] = []
    for sym in asset_order:
        cap = asset_caps.get(sym, 200.0)
        cur = open_by_asset.get(sym, {"count": 0, "cost_usd": 0.0})
        live = assets_live.get(sym) if isinstance(assets_live, dict) else {}
        if not isinstance(live, dict):
            live = {}
        asset_exposure.append(
            {
                "asset": sym,
                "open_count": safe_int(cur.get("count")),
                "cost_usd": round(safe_float(cur.get("cost_usd")), 2),
                "cap_usd": round(cap, 2),
                "utilization_pct": round((safe_float(cur.get("cost_usd")) / cap * 100.0), 1) if cap > 0 else 0.0,
                "deribit_spot": live.get("deribit_spot"),
                "binance_spot": live.get("binance_spot"),
                "divergence_pct": live.get("divergence_pct"),
                "atm_iv_7d": live.get("atm_iv_7d"),
                "options_count": safe_int(live.get("options_count")),
                "feed_ok": live.get("feed_ok"),
            }
        )

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Crypto Options"),
        "module_type": "poly_crypto",
        "icon": bot_cfg.get("icon", "candlestick"),
        "accent_color": bot_cfg.get("accent_color", "#8b5cf6"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "asset_exposure": asset_exposure,
            "last_scan_summary": last_scan_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_sport(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_sport (Sharp Bookmakers vs Polymarket Sports Value)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_rows = conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)).fetchall()
            bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}

        last_scan_summary: dict[str, Any] = {}
        raw_summary_json = bot_meta.get("last_scan_summary_json")
        if raw_summary_json:
            try:
                parsed_sum = json.loads(raw_summary_json)
                if isinstance(parsed_sum, dict):
                    last_scan_summary = parsed_sum
            except Exception:
                pass

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY start_time_utc ASC, opened_at DESC, id DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        open_by_sport: dict[str, dict[str, Any]] = {}

        for r in pos_rows:
            d = dict(r)
            sport = str(d.get("sport") or "").lower()
            league = str(d.get("league") or sport.upper())
            match_title = str(d.get("match_title") or d.get("question") or "")
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            start_time_utc = str(d.get("start_time_utc") or "")
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "question": d.get("question", ""),
                "sport": sport,
                "league": league,
                "match_title": match_title,
                "home_team": str(d.get("home_team") or ""),
                "away_team": str(d.get("away_team") or ""),
                "start_time_utc": start_time_utc,
                "market_label": match_title or str(d.get("question") or ""),
                "outcome": str(d.get("outcome") or ""),
                "side": str(d.get("outcome") or ""),
                "token_id": str(d.get("token_id") or ""),
                "odds_provider": str(d.get("odds_provider") or ""),
                "sharp_book": str(d.get("sharp_book") or ""),
                "sharp_decimal_odds": round(safe_float(d.get("sharp_decimal_odds")), 3),
                "overround": round(safe_float(d.get("overround")), 4),
                "fair_prob": round(safe_float(d.get("fair_prob")), 4),
                "model_prob": round(safe_float(d.get("fair_prob")), 4),
                "entry_vwap": round(entry_vwap, 4),
                "effective_price": round(safe_float(d.get("effective_price")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "shares": round(shares, 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 2),
                "exit_price": d.get("exit_price"),
                "payout_usd": d.get("payout_usd"),
                "pnl_usd": d.get("pnl_usd"),
                "status": str(d.get("status") or "OPEN"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(start_time_utc, now_utc=now_utc),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
                se = open_by_sport.setdefault(sport or "other", {"sport": sport or "other", "count": 0, "cost_usd": 0.0})
                se["count"] += 1
                se["cost_usd"] = round(se["cost_usd"] + cost, 2)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(fee_usd), 0.0) AS fees FROM trades_log WHERE bot_id = ? GROUP BY action ORDER BY cnt DESC",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)

        total_skips = sum(cnt for act, cnt in action_counts.items() if act.startswith("SKIP_"))
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips * 100.0), 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(action_counts.items(), key=lambda x: -x[1])
            if act.startswith("SKIP_")
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=180, log_table="trades_log")
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            sport = str(d.get("sport") or "").upper()
            book = str(d.get("sharp_book") or "")
            edge_val = d.get("net_edge")
            sub_parts: list[str] = []
            if sport:
                sub_parts.append(sport)
            if d.get("outcome"):
                sub_parts.append(str(d["outcome"]))
            if book:
                sub_parts.append(book)
            if edge_val is not None:
                sub_parts.append(f"Edge {safe_float(edge_val) * 100.0:+.1f}%")
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("match_title") or d.get("question") or "-",
                    "subtitle": " · ".join(sub_parts),
                    "side": d.get("outcome") or "",
                    "price": d.get("market_vwap"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
    finally:
        conn.close()

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Sports Value"),
        "module_type": "poly_sport",
        "icon": bot_cfg.get("icon", "trophy"),
        "accent_color": bot_cfg.get("accent_color", "#f59e0b"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "sport_exposure": sorted(open_by_sport.values(), key=lambda x: (-x["cost_usd"], x["sport"])),
            "last_scan_summary": last_scan_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_arb(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_arb (Logical Implication/Mutex Pairs + NegRisk Baskets)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_rows = conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)).fetchall()
            bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}

        last_scan_summary: dict[str, Any] = {}
        raw_summary_json = bot_meta.get("last_scan_summary_json")
        if raw_summary_json:
            try:
                parsed_sum = json.loads(raw_summary_json)
                if isinstance(parsed_sum, dict):
                    last_scan_summary = parsed_sum
            except Exception:
                pass

        pos_rows = conn.execute(
            "SELECT * FROM positions WHERE bot_id = ? ORDER BY end_date ASC, opened_at DESC, id DESC",
            (bot_id,),
        ).fetchall()

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        open_by_strategy: dict[str, dict[str, Any]] = {}

        for r in pos_rows:
            d = dict(r)
            skind = str(d.get("strategy_kind") or "NEGRISK_BASKET")
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            end_date = str(d.get("end_date") or "")
            leg_idx = safe_int(d.get("leg_index"))
            legs_tot = safe_int(d.get("legs_total"), 2)
            question = str(d.get("question") or d.get("event_title") or "")
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "event_title": str(d.get("event_title") or ""),
                "arb_group_id": str(d.get("arb_group_id") or ""),
                "arb_group_key": str(d.get("arb_group_key") or ""),
                "strategy_kind": skind,
                "leg_index": leg_idx,
                "legs_total": legs_tot,
                "question": question,
                "market_label": question,
                "end_date": end_date,
                "outcome": str(d.get("outcome") or d.get("side") or ""),
                "side": str(d.get("side") or d.get("outcome") or ""),
                "token_id": str(d.get("token_id") or ""),
                "shares": round(shares, 4),
                "entry_vwap": round(entry_vwap, 4),
                "effective_price": round(safe_float(d.get("effective_price")), 4),
                "model_prob": round(safe_float(d.get("model_prob")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 2),
                "exit_price": d.get("exit_price"),
                "payout_usd": d.get("payout_usd"),
                "pnl_usd": d.get("pnl_usd"),
                "status": str(d.get("status") or "OPEN"),
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(end_date, now_utc=now_utc),
            }
            if item["status"] == "OPEN":
                open_positions.append(item)
                se = open_by_strategy.setdefault(skind, {"strategy_kind": skind, "count": 0, "cost_usd": 0.0})
                se["count"] += 1
                se["cost_usd"] = round(se["cost_usd"] + cost, 2)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        # Arb groups summary (bundle-level view)
        arb_groups: list[dict[str, Any]] = []
        if "arb_groups" in tbls:
            for gr in conn.execute(
                "SELECT * FROM arb_groups WHERE bot_id = ? ORDER BY CASE WHEN status = 'OPEN' THEN 0 ELSE 1 END, opened_at DESC, id DESC LIMIT 60",
                (bot_id,),
            ).fetchall():
                gd = dict(gr)
                arb_groups.append(
                    {
                        "id": safe_int(gd.get("id")),
                        "arb_group_id": str(gd.get("arb_group_id") or ""),
                        "arb_group_key": str(gd.get("arb_group_key") or ""),
                        "strategy_kind": str(gd.get("strategy_kind") or ""),
                        "title": str(gd.get("title") or ""),
                        "event_slug": str(gd.get("event_slug") or ""),
                        "legs_count": safe_int(gd.get("legs_count")),
                        "shares_per_leg": round(safe_float(gd.get("shares_per_leg")), 4),
                        "cost_per_set": round(safe_float(gd.get("cost_per_set")), 4),
                        "fee_per_set": round(safe_float(gd.get("fee_per_set")), 4),
                        "expected_min_edge": round(safe_float(gd.get("expected_min_edge")), 4),
                        "apy_pct": round(safe_float(gd.get("apy_pct")), 1),
                        "days_to_expiry": round(safe_float(gd.get("days_to_expiry")), 2),
                        "total_cost_usd": round(safe_float(gd.get("total_cost_usd")), 2),
                        "total_fee_usd": round(safe_float(gd.get("total_fee_usd")), 2),
                        "total_payout_usd": round(safe_float(gd.get("total_payout_usd")), 2) if gd.get("total_payout_usd") is not None else None,
                        "total_pnl_usd": round(safe_float(gd.get("total_pnl_usd")), 2) if gd.get("total_pnl_usd") is not None else None,
                        "status": str(gd.get("status") or "OPEN"),
                        "opened_at": gd.get("opened_at"),
                        "closed_at": gd.get("closed_at"),
                        "note": str(gd.get("note") or ""),
                    }
                )

        # Verified logical pairs summary (`arb_pairs`)
        arb_pairs_stats = {"total": 0, "confirmed_active": 0, "confirmed_total": 0, "rejected_total": 0}
        arb_pairs_items: list[dict[str, Any]] = []
        if "arb_pairs" in tbls:
            st_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN strict_entailment = 1 AND same_oracle = 1 AND confidence >= 0.95 AND active = 1 THEN 1 ELSE 0 END) AS confirmed_active,
                    SUM(CASE WHEN strict_entailment = 1 AND same_oracle = 1 AND confidence >= 0.95 THEN 1 ELSE 0 END) AS confirmed_total,
                    SUM(CASE WHEN strict_entailment = 0 OR same_oracle = 0 OR confidence < 0.95 THEN 1 ELSE 0 END) AS rejected_total
                  FROM arb_pairs
                """
            ).fetchone()
            if st_row:
                arb_pairs_stats = {
                    "total": safe_int(st_row["total"]),
                    "confirmed_active": safe_int(st_row["confirmed_active"]),
                    "confirmed_total": safe_int(st_row["confirmed_total"]),
                    "rejected_total": safe_int(st_row["rejected_total"]),
                }
            for pr in conn.execute(
                """
                SELECT id, pair_key, question_a, question_b, relation_type, strict_entailment,
                       same_oracle, confidence, reason, model_name, verified_at, active, end_date_a, end_date_b
                  FROM arb_pairs
                 ORDER BY strict_entailment DESC, active DESC, confidence DESC, id DESC
                 LIMIT 40
                """
            ).fetchall():
                pd = dict(pr)
                arb_pairs_items.append(
                    {
                        "id": safe_int(pd.get("id")),
                        "pair_key": str(pd.get("pair_key") or ""),
                        "question_a": str(pd.get("question_a") or ""),
                        "question_b": str(pd.get("question_b") or ""),
                        "relation_type": str(pd.get("relation_type") or "NONE"),
                        "strict_entailment": bool(pd.get("strict_entailment")),
                        "same_oracle": bool(pd.get("same_oracle")),
                        "confidence": round(safe_float(pd.get("confidence")), 4),
                        "reason": str(pd.get("reason") or ""),
                        "model_name": str(pd.get("model_name") or ""),
                        "verified_at": pd.get("verified_at"),
                        "active": bool(pd.get("active")),
                        "end_date_a": pd.get("end_date_a"),
                        "end_date_b": pd.get("end_date_b"),
                    }
                )

        # Action counts & fees from trades_log
        action_rows = conn.execute(
            "SELECT action, COUNT(*) AS cnt, COALESCE(SUM(fee_usd), 0.0) AS fees FROM trades_log WHERE bot_id = ? GROUP BY action ORDER BY cnt DESC",
            (bot_id,),
        ).fetchall()
        action_counts = {str(r["action"]): safe_int(r["cnt"]) for r in action_rows}
        total_fees = sum(safe_float(r["fees"]) for r in action_rows)

        # Skip funnel from dedicated `skipped_signals` table (plus any SKIP_* in trades_log if present)
        skip_counts_map: dict[str, int] = {
            act: cnt for act, cnt in action_counts.items() if act.startswith("SKIP_")
        }
        recent_skips: list[dict[str, Any]] = []
        daily_skips_by_day: dict[str, int] = {}
        if "skipped_signals" in tbls:
            for sr in conn.execute(
                "SELECT reason, COUNT(*) AS cnt FROM skipped_signals WHERE bot_id = ? GROUP BY reason ORDER BY cnt DESC",
                (bot_id,),
            ).fetchall():
                rsn = str(sr["reason"] or "SKIP_OTHER").upper()
                cnt = safe_int(sr["cnt"])
                skip_counts_map[rsn] = skip_counts_map.get(rsn, 0) + cnt
                action_counts[rsn] = action_counts.get(rsn, 0) + cnt
            for ds in conn.execute(
                "SELECT SUBSTR(timestamp, 1, 10) AS day, COUNT(*) AS cnt FROM skipped_signals WHERE bot_id = ? GROUP BY SUBSTR(timestamp, 1, 10)",
                (bot_id,),
            ).fetchall():
                daily_skips_by_day[str(ds["day"])] = safe_int(ds["cnt"])
            recent_skips = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM skipped_signals WHERE bot_id = ? ORDER BY timestamp DESC, id DESC LIMIT 120",
                    (bot_id,),
                ).fetchall()
            ]

        total_skips = sum(skip_counts_map.values())
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips * 100.0), 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(skip_counts_map.items(), key=lambda x: -x[1])
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")
        if daily_skips_by_day:
            by_day = {d["date"]: d for d in daily_stats}
            for day_key, scnt in daily_skips_by_day.items():
                if day_key in by_day:
                    by_day[day_key]["skips"] = safe_int(by_day[day_key].get("skips")) + scnt
                else:
                    by_day[day_key] = {
                        "date": day_key,
                        "buys": 0,
                        "closes": 0,
                        "wins": 0,
                        "losses": 0,
                        "skips": scnt,
                        "realized_pnl_usd": 0.0,
                        "buy_volume_usd": 0.0,
                        "payout_usd": 0.0,
                    }
            daily_stats = sorted(by_day.values(), key=lambda x: x["date"])

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ? AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'ARB_EARLY_EXIT') AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=100, log_table="trades_log")
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            skind = str(d.get("strategy_kind") or "")
            edge_val = d.get("net_edge")
            sub_parts: list[str] = []
            if skind:
                sub_parts.append(skind)
            if d.get("side"):
                sub_parts.append(str(d["side"]))
            if edge_val is not None:
                sub_parts.append(f"Edge {safe_float(edge_val) * 100.0:+.2f}%")
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or "-",
                    "subtitle": " · ".join(sub_parts),
                    "side": d.get("side") or "",
                    "price": d.get("market_vwap"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
        for sk in recent_skips[:80]:
            skind = str(sk.get("strategy_kind") or "")
            sub_parts = [p for p in (skind, f"set {safe_float(sk['cost_per_set']):.4f}" if sk.get("cost_per_set") is not None else "") if p]
            unified_events.append(
                {
                    "id": f"{bot_id}:skip:{sk['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": sk.get("timestamp", ""),
                    "action": str(sk.get("reason") or "SKIP_OTHER"),
                    "title": str(sk.get("title") or "-"),
                    "subtitle": " · ".join(sub_parts),
                    "side": "",
                    "price": sk.get("cost_per_set"),
                    "size_usd": None,
                    "pnl_usd": None,
                    "note": str(sk.get("note") or ""),
                }
            )
        unified_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    finally:
        conn.close()

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Cross-Market Arb"),
        "module_type": "poly_arb",
        "icon": bot_cfg.get("icon", "scale"),
        "accent_color": bot_cfg.get("accent_color", "#14b8a6"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "strategy_exposure": sorted(open_by_strategy.values(), key=lambda x: (-x["cost_usd"], x["strategy_kind"])),
            "arb_groups": arb_groups,
            "arb_pairs_stats": arb_pairs_stats,
            "arb_pairs": arb_pairs_items,
            "last_scan_summary": last_scan_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_bonds(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_bonds (Settlement Bonds $0.94-$0.992 + Vertex AI Grounding)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_cols = get_table_columns(conn, "bot_meta")
            if "meta_key" in meta_cols:
                meta_rows = conn.execute(
                    "SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)
                ).fetchall()
                bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}
            elif "key" in meta_cols:
                meta_rows = conn.execute("SELECT key, value FROM bot_meta").fetchall()
                bot_meta = {str(r["key"]): str(r["value"]) for r in meta_rows}

        last_scan_summary: dict[str, Any] = {}
        raw_summary_json = bot_meta.get("last_scan_summary_json")
        if raw_summary_json:
            try:
                parsed_sum = json.loads(raw_summary_json)
                if isinstance(parsed_sum, dict):
                    last_scan_summary = parsed_sum
            except Exception:
                pass

        pos_cols = get_table_columns(conn, "positions") if "positions" in tbls else set()
        if "bot_id" in pos_cols:
            pos_rows = conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? ORDER BY end_date ASC, opened_at DESC, id DESC",
                (bot_id,),
            ).fetchall()
        elif "positions" in tbls:
            pos_rows = conn.execute(
                "SELECT * FROM positions ORDER BY end_date ASC, opened_at DESC, id DESC"
            ).fetchall()
        else:
            pos_rows = []

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        for r in pos_rows:
            d = dict(r)
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            end_date = str(d.get("end_date") or "")
            question = str(d.get("question") or "")
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "market_slug": d.get("market_slug", ""),
                "question": question,
                "market_label": question,
                "outcome": str(d.get("outcome") or d.get("side") or "YES"),
                "side": str(d.get("side") or d.get("outcome") or "YES"),
                "token_id": d.get("token_id", ""),
                "entry_vwap": round(entry_vwap, 4),
                "shares": round(shares, 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 4),
                "expected_net_roi": round(safe_float(d.get("expected_net_roi")), 6),
                "confidence": round(safe_float(d.get("confidence")), 4),
                "dispute_risk": str(d.get("dispute_risk") or "LOW"),
                "source_url": str(d.get("source_url") or ""),
                "end_date": end_date,
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "status": d.get("status", "OPEN"),
                "close_reason": d.get("close_reason"),
                "settlement_price": d.get("settlement_price"),
                "payout_usd": round(safe_float(d.get("payout_usd")), 2) if d.get("payout_usd") is not None else None,
                "realized_pnl_usd": round(safe_float(d.get("realized_pnl_usd")), 2)
                if d.get("realized_pnl_usd") is not None
                else None,
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(end_date, now_utc=now_utc),
            }
            if str(d.get("status") or "").upper() == "OPEN":
                open_positions.append(item)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(
            conn, bot_id, closed_positions, log_table="trades_log"
        )

        # Read `bond_verifications` cache table (Vertex AI + Grounding verdicts)
        bond_verif_stats = {"total": 0, "approved": 0, "high_risk": 0, "not_confirmed": 0}
        bond_verifications: list[dict[str, Any]] = []
        if "bond_verifications" in tbls:
            vs_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN fact_confirmed = 1 AND UPPER(dispute_risk) = 'LOW' AND confidence >= 0.98 THEN 1 ELSE 0 END) AS approved,
                    SUM(CASE WHEN UPPER(dispute_risk) = 'HIGH' THEN 1 ELSE 0 END) AS high_risk,
                    SUM(CASE WHEN fact_confirmed = 0 THEN 1 ELSE 0 END) AS not_confirmed
                  FROM bond_verifications
                """
            ).fetchone()
            if vs_row:
                bond_verif_stats = {
                    "total": safe_int(vs_row["total"]),
                    "approved": safe_int(vs_row["approved"]),
                    "high_risk": safe_int(vs_row["high_risk"]),
                    "not_confirmed": safe_int(vs_row["not_confirmed"]),
                }
            for vr in conn.execute(
                """
                SELECT id, condition_id, outcome, question, event_slug, end_date, uma_status,
                       target_price, fact_confirmed, confirmed_outcome, dispute_risk,
                       confidence, source_url, expected_settlement_hours, reason,
                       model_name, used_grounding, checked_at, ttl_until
                  FROM bond_verifications
                 ORDER BY checked_at DESC, id DESC
                 LIMIT 80
                """
            ).fetchall():
                d = dict(vr)
                bond_verifications.append(
                    {
                        "id": d["id"],
                        "condition_id": str(d.get("condition_id") or ""),
                        "outcome": str(d.get("outcome") or ""),
                        "question": str(d.get("question") or ""),
                        "event_slug": str(d.get("event_slug") or ""),
                        "end_date": str(d.get("end_date") or ""),
                        "uma_status": str(d.get("uma_status") or ""),
                        "target_price": round(safe_float(d.get("target_price")), 4),
                        "fact_confirmed": bool(d.get("fact_confirmed")),
                        "confirmed_outcome": str(d.get("confirmed_outcome") or "NONE"),
                        "dispute_risk": str(d.get("dispute_risk") or "HIGH"),
                        "confidence": round(safe_float(d.get("confidence")), 4),
                        "source_url": str(d.get("source_url") or ""),
                        "expected_settlement_hours": d.get("expected_settlement_hours"),
                        "reason": str(d.get("reason") or ""),
                        "model_name": str(d.get("model_name") or ""),
                        "used_grounding": bool(d.get("used_grounding")),
                        "checked_at": str(d.get("checked_at") or ""),
                        "ttl_until": d.get("ttl_until"),
                    }
                )

        # Action counts & fees from trades_log
        action_counts: dict[str, int] = {}
        total_fees = 0.0
        if "trades_log" in tbls:
            for r in conn.execute(
                "SELECT action, COUNT(*) AS cnt FROM trades_log WHERE bot_id = ? GROUP BY action",
                (bot_id,),
            ).fetchall():
                action_counts[str(r["action"])] = safe_int(r["cnt"])
            fee_row = conn.execute(
                "SELECT COALESCE(SUM(fee_usd), 0.0) AS f FROM trades_log WHERE bot_id = ?",
                (bot_id,),
            ).fetchone()
            total_fees = safe_float(fee_row["f"]) if fee_row else 0.0

        # Skip funnel from skipped_signals
        skip_counts: dict[str, int] = {}
        recent_skips: list[dict[str, Any]] = []
        daily_skips_by_day: dict[str, int] = {}
        if "skipped_signals" in tbls:
            sk_cols = get_table_columns(conn, "skipped_signals")
            ts_col = "timestamp" if "timestamp" in sk_cols else "ts"
            for r in conn.execute(
                "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC"
            ).fetchall():
                rc = str(r["reason"] or "SKIP_OTHER")
                cnt = safe_int(r["cnt"])
                skip_counts[rc] = cnt
                action_counts[rc] = action_counts.get(rc, 0) + cnt
            for r in conn.execute(
                f"SELECT SUBSTR({ts_col}, 1, 10) AS day, COUNT(*) AS cnt FROM skipped_signals GROUP BY day"
            ).fetchall():
                daily_skips_by_day[str(r["day"])] = safe_int(r["cnt"])
            for r in conn.execute(
                f"SELECT * FROM skipped_signals ORDER BY {ts_col} DESC, id DESC LIMIT 120"
            ).fetchall():
                d = dict(r)
                d["timestamp"] = d.get("timestamp") or d.get("ts") or ""
                recent_skips.append(d)

        total_skips = sum(skip_counts.values())
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips) * 100.0, 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(skip_counts.items(), key=lambda kv: kv[1], reverse=True)
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")
        if daily_skips_by_day:
            by_day = {d["date"]: d for d in daily_stats}
            for day_key, scnt in daily_skips_by_day.items():
                if day_key in by_day:
                    by_day[day_key]["skips"] = safe_int(by_day[day_key].get("skips")) + scnt
                else:
                    by_day[day_key] = {
                        "date": day_key,
                        "buys": 0,
                        "closes": 0,
                        "wins": 0,
                        "losses": 0,
                        "skips": scnt,
                        "realized_pnl_usd": 0.0,
                        "buy_volume_usd": 0.0,
                        "payout_usd": 0.0,
                    }
            daily_stats = sorted(by_day.values(), key=lambda x: x["date"])

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ?
               AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'BOND_EARLY_EXIT', 'BOND_DISPUTE_STOP')
               AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=100, log_table="trades_log")
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            sub_parts = [p for p in (str(d.get("outcome") or d.get("side") or ""),) if p]
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or "-",
                    "subtitle": " · ".join(sub_parts),
                    "side": d.get("side") or d.get("outcome") or "",
                    "price": d.get("price"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
        for sk in recent_skips[:80]:
            sub_parts = [
                p
                for p in (
                    str(sk.get("outcome") or ""),
                    f"ROI {safe_float(sk['net_roi']) * 100.0:+.2f}%" if sk.get("net_roi") is not None else "",
                )
                if p
            ]
            unified_events.append(
                {
                    "id": f"{bot_id}:skip:{sk['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": sk.get("timestamp", ""),
                    "action": str(sk.get("reason") or "SKIP_OTHER"),
                    "title": str(sk.get("question") or "-"),
                    "subtitle": " · ".join(sub_parts),
                    "side": str(sk.get("outcome") or ""),
                    "price": sk.get("price"),
                    "size_usd": None,
                    "pnl_usd": None,
                    "note": str(sk.get("details") or ""),
                }
            )
        unified_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    finally:
        conn.close()

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Settlement Bonds"),
        "module_type": "poly_bonds",
        "icon": bot_cfg.get("icon", "shield-check"),
        "accent_color": bot_cfg.get("accent_color", "#84cc16"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": state.get("daily_reset_date") or bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "bond_verifications_stats": bond_verif_stats,
            "bond_verifications": bond_verifications,
            "last_scan_summary": last_scan_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_trackers(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_trackers (XTracker + Negative Binomial count markets)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_cols = get_table_columns(conn, "bot_meta")
            if "meta_key" in meta_cols:
                meta_rows = conn.execute(
                    "SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)
                ).fetchall()
                bot_meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}
            elif "key" in meta_cols:
                meta_rows = conn.execute("SELECT key, value FROM bot_meta").fetchall()
                bot_meta = {str(r["key"]): str(r["value"]) for r in meta_rows}

        last_scan_summary: dict[str, Any] = {}
        raw_summary_json = bot_meta.get("last_scan_summary_json")
        if raw_summary_json:
            try:
                parsed_sum = json.loads(raw_summary_json)
                if isinstance(parsed_sum, dict):
                    last_scan_summary = parsed_sum
            except Exception:
                pass

        pos_cols = get_table_columns(conn, "positions") if "positions" in tbls else set()
        if "bot_id" in pos_cols:
            pos_rows = conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? ORDER BY end_date ASC, opened_at DESC, id DESC",
                (bot_id,),
            ).fetchall()
        elif "positions" in tbls:
            pos_rows = conn.execute(
                "SELECT * FROM positions ORDER BY end_date ASC, opened_at DESC, id DESC"
            ).fetchall()
        else:
            pos_rows = []

        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        for r in pos_rows:
            d = dict(r)
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            end_date = str(d.get("end_date") or "")
            question = str(d.get("question") or "")
            bucket_label = str(d.get("bucket_label") or "")
            tracker_key = str(d.get("tracker_key") or "")
            label_full = question or f"@{tracker_key} · {bucket_label}"
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "event_title": str(d.get("event_title") or ""),
                "tracker_key": tracker_key,
                "bucket_label": bucket_label,
                "entry_kind": str(d.get("entry_kind") or "PROB"),
                "question": question,
                "market_label": label_full,
                "outcome": str(d.get("outcome") or d.get("side") or "YES"),
                "side": str(d.get("side") or d.get("outcome") or "YES"),
                "token_id": d.get("token_id", ""),
                "entry_vwap": round(entry_vwap, 4),
                "shares": round(shares, 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 4),
                "model_prob_at_entry": round(safe_float(d.get("model_prob_at_entry")), 4),
                "edge_at_entry": round(safe_float(d.get("edge_at_entry")), 4),
                "count_at_entry": safe_int(d.get("count_at_entry")),
                "end_date": end_date,
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "status": d.get("status", "OPEN"),
                "close_reason": d.get("close_reason"),
                "settlement_price": d.get("settlement_price"),
                "payout_usd": round(safe_float(d.get("payout_usd")), 2) if d.get("payout_usd") is not None else None,
                "realized_pnl_usd": round(safe_float(d.get("realized_pnl_usd")), 2)
                if d.get("realized_pnl_usd") is not None
                else None,
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(end_date, now_utc=now_utc),
            }
            if str(d.get("status") or "").upper() == "OPEN":
                open_positions.append(item)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(
            conn, bot_id, closed_positions, log_table="trades_log"
        )

        # Latest tracker_snapshots per active event_slug (for live tracker board)
        tracker_snapshots: list[dict[str, Any]] = []
        if "tracker_snapshots" in tbls:
            snap_rows = conn.execute(
                """
                SELECT ts.*
                  FROM tracker_snapshots ts
                  INNER JOIN (
                      SELECT event_slug, MAX(id) AS max_id
                        FROM tracker_snapshots
                       GROUP BY event_slug
                  ) latest ON ts.id = latest.max_id
                 ORDER BY ts.hours_remaining ASC, ts.synced_at DESC
                 LIMIT 24
                """
            ).fetchall()
            for sr in snap_rows:
                d = dict(sr)
                evals: list[dict[str, Any]] = []
                raw_ev = d.get("bucket_evals_json")
                if isinstance(raw_ev, str) and raw_ev.strip():
                    try:
                        parsed_ev = json.loads(raw_ev)
                        if isinstance(parsed_ev, list):
                            evals = parsed_ev[:8]
                    except Exception:
                        pass
                tracker_snapshots.append(
                    {
                        "id": d["id"],
                        "event_slug": str(d.get("event_slug") or ""),
                        "event_title": str(d.get("event_title") or d.get("event_slug") or ""),
                        "tracker_key": str(d.get("tracker_key") or ""),
                        "platform": str(d.get("platform") or "X"),
                        "window_start": str(d.get("window_start") or ""),
                        "window_end": str(d.get("window_end") or ""),
                        "current_count": safe_int(d.get("current_count")),
                        "hours_elapsed": round(safe_float(d.get("hours_elapsed")), 1),
                        "hours_remaining": round(safe_float(d.get("hours_remaining")), 1),
                        "proj_mean": round(safe_float(d.get("proj_mean")), 1),
                        "proj_std": round(safe_float(d.get("proj_std")), 1),
                        "dispersion_k": round(safe_float(d.get("dispersion_k")), 2),
                        "pace_multiplier": round(safe_float(d.get("pace_multiplier"), 1.0), 3),
                        "best_edge": round(safe_float(d.get("best_edge")), 4) if d.get("best_edge") is not None else None,
                        "best_bucket_label": d.get("best_bucket_label"),
                        "best_side": d.get("best_side"),
                        "last_synced_at": d.get("last_synced_at"),
                        "synced_at": str(d.get("synced_at") or ""),
                        "bucket_evals": evals,
                    }
                )

        # Action counts & fees from trades_log
        action_counts: dict[str, int] = {}
        total_fees = 0.0
        if "trades_log" in tbls:
            for r in conn.execute(
                "SELECT action, COUNT(*) AS cnt FROM trades_log WHERE bot_id = ? GROUP BY action",
                (bot_id,),
            ).fetchall():
                action_counts[str(r["action"])] = safe_int(r["cnt"])
            fee_row = conn.execute(
                "SELECT COALESCE(SUM(fee_usd), 0.0) AS f FROM trades_log WHERE bot_id = ?",
                (bot_id,),
            ).fetchone()
            total_fees = safe_float(fee_row["f"]) if fee_row else 0.0

        # Skip funnel from skipped_signals
        skip_counts: dict[str, int] = {}
        recent_skips: list[dict[str, Any]] = []
        daily_skips_by_day: dict[str, int] = {}
        if "skipped_signals" in tbls:
            sk_cols = get_table_columns(conn, "skipped_signals")
            ts_col = "timestamp" if "timestamp" in sk_cols else "ts"
            for r in conn.execute(
                "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC"
            ).fetchall():
                rc = str(r["reason"] or "SKIP_OTHER")
                cnt = safe_int(r["cnt"])
                skip_counts[rc] = cnt
                action_counts[rc] = action_counts.get(rc, 0) + cnt
            for r in conn.execute(
                f"SELECT SUBSTR({ts_col}, 1, 10) AS day, COUNT(*) AS cnt FROM skipped_signals GROUP BY day"
            ).fetchall():
                daily_skips_by_day[str(r["day"])] = safe_int(r["cnt"])
            for r in conn.execute(
                f"SELECT * FROM skipped_signals ORDER BY {ts_col} DESC, id DESC LIMIT 120"
            ).fetchall():
                d = dict(r)
                d["timestamp"] = d.get("timestamp") or d.get("ts") or ""
                recent_skips.append(d)

        total_skips = sum(skip_counts.values())
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips) * 100.0, 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(skip_counts.items(), key=lambda kv: kv[1], reverse=True)
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")
        if daily_skips_by_day:
            by_day = {d["date"]: d for d in daily_stats}
            for day_key, scnt in daily_skips_by_day.items():
                if day_key in by_day:
                    by_day[day_key]["skips"] = safe_int(by_day[day_key].get("skips")) + scnt
                else:
                    by_day[day_key] = {
                        "date": day_key,
                        "buys": 0,
                        "closes": 0,
                        "wins": 0,
                        "losses": 0,
                        "skips": scnt,
                        "realized_pnl_usd": 0.0,
                        "buy_volume_usd": 0.0,
                        "payout_usd": 0.0,
                    }
            daily_stats = sorted(by_day.values(), key=lambda x: x["date"])

        realized_ev_rows = conn.execute(
            """
            SELECT timestamp, pnl_usd FROM trades_log
             WHERE bot_id = ?
               AND action IN ('SELL', 'RESOLVE', 'TAKE_PROFIT', 'TRACKER_TP')
               AND pnl_usd IS NOT NULL
             ORDER BY timestamp ASC, id ASC
            """,
            (bot_id,),
        ).fetchall()
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=100, log_table="trades_log")
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            sub_parts = [
                p
                for p in (
                    str(d.get("bucket_label") or ""),
                    str(d.get("side") or d.get("outcome") or ""),
                )
                if p
            ]
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or d.get("event_slug") or "-",
                    "subtitle": " · ".join(sub_parts),
                    "side": d.get("side") or d.get("outcome") or "",
                    "price": d.get("price"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
        for sk in recent_skips[:80]:
            sub_parts = [
                p
                for p in (
                    f"@{sk['tracker_key']}" if sk.get("tracker_key") else "",
                    str(sk.get("bucket_label") or ""),
                    f"edge {safe_float(sk['net_edge']) * 100.0:+.1f}%" if sk.get("net_edge") is not None else "",
                )
                if p
            ]
            unified_events.append(
                {
                    "id": f"{bot_id}:skip:{sk['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": sk.get("timestamp", ""),
                    "action": str(sk.get("reason") or "SKIP_OTHER"),
                    "title": str(sk.get("question") or sk.get("event_slug") or "-"),
                    "subtitle": " · ".join(sub_parts),
                    "side": str(sk.get("side") or ""),
                    "price": sk.get("price"),
                    "size_usd": None,
                    "pnl_usd": None,
                    "note": str(sk.get("details") or ""),
                }
            )
        unified_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    finally:
        conn.close()

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Count Trackers"),
        "module_type": "poly_trackers",
        "icon": bot_cfg.get("icon", "activity"),
        "accent_color": bot_cfg.get("accent_color", "#ec4899"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 2000.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 2000.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 2000.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": state.get("daily_reset_date") or bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "tracker_snapshots": tracker_snapshots,
            "last_scan_summary": last_scan_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_poly_maker(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only collector for sim_poly_maker (Polymarket Liquidity Rewards Shadow/Paper simulator)."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    now_ref = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today_utc = now_ref.strftime("%Y-%m-%d")

    conn = open_sqlite_ro(db_path)
    try:
        state_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
        if state_row is None:
            state_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        state = dict(state_row) if state_row else {}

        tbls = get_table_names(conn)
        bot_meta: dict[str, str] = {}
        if "bot_meta" in tbls:
            meta_cols = get_table_columns(conn, "bot_meta")
            if "meta_key" in meta_cols:
                for r in conn.execute("SELECT meta_key, meta_value FROM bot_meta WHERE bot_id = ?", (bot_id,)).fetchall():
                    bot_meta[str(r["meta_key"])] = str(r["meta_value"])
            elif "key" in meta_cols:
                for r in conn.execute("SELECT key, value FROM bot_meta").fetchall():
                    bot_meta[str(r["key"])] = str(r["value"])

        last_scan_summary: dict[str, Any] = {}
        if bot_meta.get("last_scan_summary_json"):
            try:
                parsed = json.loads(bot_meta["last_scan_summary_json"])
                if isinstance(parsed, dict):
                    last_scan_summary = parsed
            except Exception:
                pass

        last_tick_summary: dict[str, Any] = {}
        if bot_meta.get("last_tick_summary_json"):
            try:
                parsed = json.loads(bot_meta["last_tick_summary_json"])
                if isinstance(parsed, dict):
                    last_tick_summary = parsed
            except Exception:
                pass

        # Active 5 maker market slots
        maker_markets: list[dict[str, Any]] = []
        if "maker_markets" in tbls:
            for r in conn.execute("SELECT * FROM maker_markets ORDER BY slot_index ASC").fetchall():
                d = dict(r)
                maker_markets.append(
                    {
                        "slot_index": safe_int(d.get("slot_index")),
                        "condition_id": str(d.get("condition_id") or ""),
                        "event_slug": str(d.get("event_slug") or ""),
                        "event_title": str(d.get("event_title") or ""),
                        "question": str(d.get("question") or ""),
                        "tier": str(d.get("tier") or "TIER_A"),
                        "yes_token_id": str(d.get("yes_token_id") or ""),
                        "no_token_id": str(d.get("no_token_id") or ""),
                        "end_date": str(d.get("end_date") or ""),
                        "tick_size": safe_float(d.get("tick_size"), 0.01),
                        "rewards_min_size": safe_float(d.get("rewards_min_size"), 100.0),
                        "rewards_max_spread": round(safe_float(d.get("rewards_max_spread"), 0.045), 4),
                        "daily_pool_usd": round(safe_float(d.get("daily_pool_usd")), 2),
                        "slot_capital_usd": round(safe_float(d.get("slot_capital_usd"), 1000.0), 2),
                        "midpoint": round(safe_float(d.get("midpoint")), 4),
                        "best_bid": round(safe_float(d.get("best_bid")), 4),
                        "best_ask": round(safe_float(d.get("best_ask")), 4),
                        "spread_usd": round(safe_float(d.get("spread_usd")), 4),
                        "our_yes_bid": round(safe_float(d.get("our_yes_bid")), 4),
                        "our_no_bid": round(safe_float(d.get("our_no_bid")), 4),
                        "our_yes_shares": safe_int(d.get("our_yes_shares")),
                        "our_no_shares": safe_int(d.get("our_no_shares")),
                        "inv_yes_shares": round(safe_float(d.get("inv_yes_shares")), 2),
                        "inv_yes_cost_usd": round(safe_float(d.get("inv_yes_cost_usd")), 2),
                        "inv_no_shares": round(safe_float(d.get("inv_no_shares")), 2),
                        "inv_no_cost_usd": round(safe_float(d.get("inv_no_cost_usd")), 2),
                        "comp_usd_in_zone": round(safe_float(d.get("comp_usd_in_zone")), 2),
                        "q_our": round(safe_float(d.get("q_our")), 2),
                        "q_comp": round(safe_float(d.get("q_comp")), 2),
                        "est_daily_reward_usd": round(safe_float(d.get("est_daily_reward_usd")), 2),
                        "max_1h_jump_72h": round(safe_float(d.get("max_1h_jump_72h")), 4),
                        "jumps_ge_2c_72h": safe_int(d.get("jumps_ge_2c_72h")),
                        "status": str(d.get("status") or "QUOTING"),
                        "status_reason": str(d.get("status_reason") or ""),
                        "cooldown_until": d.get("cooldown_until"),
                        "updated_at": str(d.get("updated_at") or ""),
                    }
                )

        # Daily rewards journal
        daily_rewards: list[dict[str, Any]] = []
        accrued_today_usd = 0.0
        total_paid_rewards_usd = 0.0
        total_burned_rewards_usd = 0.0
        total_adverse_pnl_usd = 0.0
        total_merge_pnl_usd = 0.0
        total_cb_hits = 0
        if "maker_daily_rewards" in tbls:
            for r in conn.execute("SELECT * FROM maker_daily_rewards ORDER BY utc_date DESC LIMIT 60").fetchall():
                d = dict(r)
                dt_key = str(d.get("utc_date") or "")
                accr = round(safe_float(d.get("accrued_usd")), 4)
                paid = round(safe_float(d.get("paid_usd")), 4)
                burn = round(safe_float(d.get("burned_usd")), 4)
                adv = round(safe_float(d.get("adverse_pnl_usd")), 4)
                mrg = round(safe_float(d.get("merge_pnl_usd")), 4)
                cbh = safe_int(d.get("circuit_breaker_hits"))
                if dt_key == today_utc:
                    accrued_today_usd = accr
                total_paid_rewards_usd += paid
                total_burned_rewards_usd += burn
                total_adverse_pnl_usd += adv
                total_merge_pnl_usd += mrg
                total_cb_hits += cbh
                daily_rewards.append(
                    {
                        "utc_date": dt_key,
                        "accrued_usd": round(accr, 4),
                        "paid_usd": round(paid, 2),
                        "burned_usd": round(burn, 4),
                        "adverse_pnl_usd": round(adv, 2),
                        "merge_pnl_usd": round(mrg, 2),
                        "ticks_total": safe_int(d.get("ticks_total")),
                        "ticks_quoting": safe_int(d.get("ticks_quoting")),
                        "ticks_zero": safe_int(d.get("ticks_zero")),
                        "circuit_breaker_hits": cbh,
                        "status": str(d.get("status") or "ACCRUING"),
                        "settled_at": d.get("settled_at"),
                    }
                )

        # Open & closed inventory positions
        pos_rows = (
            conn.execute(
                "SELECT * FROM positions WHERE bot_id = ? ORDER BY opened_at DESC, id DESC", (bot_id,)
            ).fetchall()
            if "positions" in tbls
            else []
        )
        open_positions: list[dict[str, Any]] = []
        closed_positions: list[dict[str, Any]] = []
        for r in pos_rows:
            d = dict(r)
            shares = safe_float(d.get("shares"))
            cost = safe_float(d.get("cost_usd"))
            entry_vwap = safe_float(d.get("entry_vwap"))
            end_date = str(d.get("end_date") or "")
            question = str(d.get("question") or "")
            item = {
                "id": d["id"],
                "bot_id": bot_id,
                "bot_name": bot_cfg["name"],
                "bot_color": bot_cfg["accent_color"],
                "condition_id": d.get("condition_id", ""),
                "event_slug": d.get("event_slug", ""),
                "event_title": str(d.get("event_title") or ""),
                "tier": str(d.get("tier") or "TIER_A"),
                "question": question,
                "market_label": question or str(d.get("event_slug") or "-"),
                "outcome": str(d.get("outcome") or d.get("side") or "YES"),
                "side": str(d.get("side") or d.get("outcome") or "YES"),
                "token_id": d.get("token_id", ""),
                "entry_vwap": round(entry_vwap, 4),
                "shares": round(shares, 4),
                "cost_usd": round(cost, 2),
                "fee_usd": round(safe_float(d.get("fee_usd")), 4),
                "end_date": end_date,
                "opened_at": d.get("opened_at"),
                "closed_at": d.get("closed_at"),
                "status": d.get("status", "OPEN"),
                "close_reason": d.get("close_reason"),
                "settlement_price": d.get("settlement_price"),
                "payout_usd": round(safe_float(d.get("payout_usd")), 2) if d.get("payout_usd") is not None else None,
                "realized_pnl_usd": round(safe_float(d.get("realized_pnl_usd")), 2)
                if d.get("realized_pnl_usd") is not None
                else None,
                "win_potential": calc_win_potential(shares, cost),
                "settlement": calc_db_end_date_settlement(end_date, now_utc=now_utc),
            }
            if str(d.get("status") or "").upper() == "OPEN":
                open_positions.append(item)
            else:
                closed_positions.append(item)

        enrich_closed_positions_from_trades_log(conn, bot_id, closed_positions, log_table="trades_log")

        # Action counts & fees
        action_counts: dict[str, int] = {}
        total_fees = 0.0
        if "trades_log" in tbls:
            for r in conn.execute(
                "SELECT action, COUNT(*) AS cnt FROM trades_log WHERE bot_id = ? GROUP BY action", (bot_id,)
            ).fetchall():
                action_counts[str(r["action"])] = safe_int(r["cnt"])
            fee_row = conn.execute(
                "SELECT COALESCE(SUM(fee_usd), 0.0) AS f FROM trades_log WHERE bot_id = ?", (bot_id,)
            ).fetchone()
            total_fees = safe_float(fee_row["f"]) if fee_row else 0.0

        # Skip funnel
        skip_counts: dict[str, int] = {}
        recent_skips: list[dict[str, Any]] = []
        if "skipped_signals" in tbls:
            for r in conn.execute(
                "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC"
            ).fetchall():
                rc = str(r["reason"] or "SKIP_OTHER")
                cnt = safe_int(r["cnt"])
                skip_counts[rc] = cnt
                action_counts[rc] = action_counts.get(rc, 0) + cnt
            for r in conn.execute("SELECT * FROM skipped_signals ORDER BY timestamp DESC, id DESC LIMIT 80").fetchall():
                recent_skips.append(dict(r))

        total_skips = sum(skip_counts.values())
        skip_summary = [
            {
                "action": act,
                "count": cnt,
                "pct": round((cnt / total_skips) * 100.0, 1) if total_skips > 0 else 0.0,
            }
            for act, cnt in sorted(skip_counts.items(), key=lambda kv: kv[1], reverse=True)
        ]

        daily_stats = fetch_bot_daily_stats(conn, bot_id, log_table="trades_log")
        realized_ev_rows = (
            conn.execute(
                """
                SELECT timestamp, pnl_usd FROM trades_log
                 WHERE bot_id = ?
                   AND action IN ('REWARD_PAYOUT', 'MERGE', 'ADVERSE_UNLOAD', 'RESOLVE', 'SELL')
                   AND pnl_usd IS NOT NULL
                 ORDER BY timestamp ASC, id ASC
                """,
                (bot_id,),
            ).fetchall()
            if "trades_log" in tbls
            else []
        )
        realized_events = [(str(r["timestamp"]), safe_float(r["pnl_usd"])) for r in realized_ev_rows]

        merged_logs = fetch_split_trades_log(conn, bot_id, exec_limit=500, skip_limit=100, log_table="trades_log")
        unified_events: list[dict[str, Any]] = []
        for d in merged_logs:
            unified_events.append(
                {
                    "id": f"{bot_id}:{d['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": d.get("timestamp", ""),
                    "action": d.get("action", ""),
                    "title": d.get("question") or d.get("event_slug") or "-",
                    "subtitle": " · ".join(p for p in (str(d.get("tier") or ""), str(d.get("side") or "")) if p),
                    "side": d.get("side") or "",
                    "price": d.get("price"),
                    "size_usd": d.get("size_usd"),
                    "pnl_usd": d.get("pnl_usd"),
                    "note": d.get("note") or "",
                }
            )
        for sk in recent_skips[:60]:
            unified_events.append(
                {
                    "id": f"{bot_id}:skip:{sk['id']}",
                    "bot_id": bot_id,
                    "bot_name": bot_cfg["name"],
                    "bot_color": bot_cfg["accent_color"],
                    "timestamp": sk.get("timestamp", ""),
                    "action": str(sk.get("reason") or "SKIP_OTHER"),
                    "title": str(sk.get("question") or sk.get("event_slug") or "-"),
                    "subtitle": str(sk.get("tier") or ""),
                    "side": "",
                    "price": sk.get("midpoint"),
                    "size_usd": None,
                    "pnl_usd": None,
                    "note": str(sk.get("details") or ""),
                }
            )
        unified_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    finally:
        conn.close()

    init_bal = round(safe_float(state.get("initial_balance_usd"), 5000.0), 2)
    est_daily_total = round(
        sum(safe_float(m.get("est_daily_reward_usd")) for m in maker_markets if m.get("status") in ("QUOTING", "UNLOADING")),
        2,
    )
    est_monthly_pct = round((est_daily_total * 30.0 / max(1.0, init_bal)) * 100.0, 2)

    maker_summary = {
        "accrued_today_usd": round(accrued_today_usd, 4),
        "daily_min_payout_usd": 1.00,
        "total_paid_rewards_usd": round(total_paid_rewards_usd, 2),
        "total_burned_rewards_usd": round(total_burned_rewards_usd, 4),
        "total_adverse_pnl_usd": round(total_adverse_pnl_usd, 2),
        "total_merge_pnl_usd": round(total_merge_pnl_usd, 2),
        "circuit_breaker_hits": total_cb_hits,
        "est_daily_usd": est_daily_total,
        "est_monthly_pct": est_monthly_pct,
        "active_slots": len(maker_markets),
        "quoting_slots": sum(1 for m in maker_markets if m.get("status") == "QUOTING"),
        "ws_connected": bot_meta.get("ws_connected") == "1",
        "ws_messages_total": safe_int(bot_meta.get("ws_messages_total")),
        "last_tick_at": bot_meta.get("last_tick_at") or last_tick_summary.get("ts"),
    }

    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Maker Rewards"),
        "module_type": "poly_maker",
        "icon": bot_cfg.get("icon", "layers"),
        "accent_color": bot_cfg.get("accent_color", "#06b6d4"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": init_bal,
            "cash_usd": round(safe_float(state.get("cash_usd"), init_bal), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), init_bal), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), init_bal), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
            "daily_reset_date": state.get("daily_reset_date") or bot_meta.get("daily_reset_date"),
        },
        "total_fees_usd": round(total_fees, 2),
        "action_counts": action_counts,
        "daily_stats": daily_stats,
        "_realized_events": realized_events,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {
            "meta": bot_meta,
            "accounting_ok": bot_meta.get("accounting_ok") != "0",
            "maker_summary": maker_summary,
            "maker_markets": maker_markets,
            "maker_daily_rewards": daily_rewards,
            "last_scan_summary": last_scan_summary,
            "last_tick_summary": last_tick_summary,
            "skip_summary": skip_summary,
            "total_skips": total_skips,
            "trades_log": merged_logs,
        },
    }
    return payload, open_positions, unified_events


def collect_archived_bot_summary(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Build lightweight metadata entry for an archived bot without adding it to active KPIs or feeds."""
    bot_id = str(bot_cfg.get("id") or "unknown")
    db_path = str(bot_cfg.get("db_path") or "")
    is_active = False
    pause_reason: str | None = "archived"
    if db_path and os.path.exists(os.path.expanduser(db_path)):
        try:
            conn = open_sqlite_ro(db_path)
            try:
                row = conn.execute("SELECT is_active, pause_reason FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
                if row is None:
                    row = conn.execute("SELECT is_active, pause_reason FROM bots_state LIMIT 1").fetchone()
                if row is not None:
                    is_active = bool(row["is_active"])
                    pause_reason = row["pause_reason"]
            finally:
                conn.close()
        except Exception:
            pass

    return {
        "id": bot_id,
        "name": bot_cfg.get("name", bot_id),
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", ""),
        "module_type": bot_cfg.get("module_type", "generic"),
        "icon": bot_cfg.get("icon", "zap"),
        "accent_color": bot_cfg.get("accent_color", "#a855f7"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": containers_by_name.get(bot_cfg.get("container_name", ""), {}),
        "archived": True,
        "is_active": is_active,
        "pause_reason": pause_reason,
    }


def collect_generic_bot(
    bot_cfg: dict[str, Any],
    containers_by_name: dict[str, dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Generic SQLite collector for future bots added declaratively in bots_registry.json."""
    bot_id = bot_cfg["id"]
    db_path = bot_cfg["db_path"]
    container = containers_by_name.get(bot_cfg.get("container_name", ""), {})
    state: dict[str, Any] = {}
    open_positions: list[dict[str, Any]] = []
    closed_positions: list[dict[str, Any]] = []
    unified_events: list[dict[str, Any]] = []
    action_counts: dict[str, int] = {}
    tables: list[str] = []

    if os.path.exists(os.path.expanduser(db_path)):
        conn = open_sqlite_ro(db_path)
        try:
            tbls = get_table_names(conn)
            tables = sorted(tbls)
            if "bots_state" in tbls:
                row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (bot_id,)).fetchone()
                if row is None:
                    row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
                if row:
                    state = dict(row)
            if "positions" in tbls:
                for r in conn.execute("SELECT * FROM positions ORDER BY rowid DESC LIMIT 200").fetchall():
                    d = dict(r)
                    shares = safe_float(d.get("shares"))
                    cost = safe_float(d.get("cost_usd"))
                    entry_vwap = safe_float(d.get("entry_vwap"), safe_float(d.get("avg_entry_price")))
                    item = {
                        "id": d.get("id"),
                        "bot_id": bot_id,
                        "bot_name": bot_cfg["name"],
                        "bot_color": bot_cfg.get("accent_color", "#6366f1"),
                        "market_label": d.get("market_question") or d.get("question") or d.get("city") or str(d.get("id")),
                        "outcome": str(d.get("outcome") or d.get("side") or "-"),
                        "token_id": str(d.get("token_id") or ""),
                        "shares": round(shares, 4),
                        "entry_vwap": round(entry_vwap, 4),
                        "cost_usd": round(cost, 2),
                        "status": str(d.get("status") or "OPEN"),
                        "opened_at": d.get("opened_at"),
                        "closed_at": d.get("closed_at"),
                        "win_potential": calc_win_potential(shares, cost),
                        "settlement": calc_db_end_date_settlement(
                            d.get("end_date") or d.get("end_date_iso"),
                            now_utc=now_utc,
                        ),
                    }
                    if item["status"] == "OPEN":
                        open_positions.append(item)
                    else:
                        closed_positions.append(item)
            log_table = "trades_log" if "trades_log" in tbls else ("signals_log" if "signals_log" in tbls else None)
            if log_table:
                for r in conn.execute(f'SELECT * FROM "{log_table}" ORDER BY rowid DESC LIMIT 100').fetchall():
                    d = dict(r)
                    act = str(d.get("action") or "EVENT")
                    action_counts[act] = action_counts.get(act, 0) + 1
                    unified_events.append(
                        {
                            "id": f"{bot_id}:{d.get('id', len(unified_events))}",
                            "bot_id": bot_id,
                            "bot_name": bot_cfg["name"],
                            "bot_color": bot_cfg.get("accent_color", "#6366f1"),
                            "timestamp": str(d.get("timestamp") or ""),
                            "action": act,
                            "title": str(d.get("market_question") or d.get("question") or d.get("title") or "-"),
                            "subtitle": str(d.get("note") or ""),
                            "side": str(d.get("outcome") or d.get("side") or ""),
                            "price": d.get("market_vwap") or d.get("sim_price"),
                            "size_usd": d.get("size_usd"),
                            "pnl_usd": d.get("pnl_usd"),
                            "note": str(d.get("note") or ""),
                        }
                    )
        finally:
            conn.close()

    payload = {
        "id": bot_id,
        "name": bot_cfg["name"],
        "subtitle": bot_cfg.get("subtitle", ""),
        "strategy_type": bot_cfg.get("strategy_type", "Custom Bot"),
        "module_type": bot_cfg.get("module_type", "generic"),
        "icon": bot_cfg.get("icon", "cpu"),
        "accent_color": bot_cfg.get("accent_color", "#6366f1"),
        "db_path": db_path,
        "db_size_bytes": file_size_bytes(db_path),
        "container_name": bot_cfg.get("container_name", ""),
        "container": container,
        "state": {
            "initial_balance_usd": round(safe_float(state.get("initial_balance_usd"), 0.0), 2),
            "cash_usd": round(safe_float(state.get("cash_usd"), 0.0), 2),
            "peak_equity_usd": round(safe_float(state.get("peak_equity_usd"), 0.0), 2),
            "daily_start_equity_usd": round(safe_float(state.get("daily_start_equity_usd"), 0.0), 2),
            "is_active": bool(state.get("is_active", 0)),
            "pause_reason": state.get("pause_reason"),
            "updated_at": state.get("updated_at"),
        },
        "total_fees_usd": 0.0,
        "action_counts": action_counts,
        "daily_stats": [],
        "_realized_events": [],
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "details": {"tables": tables},
    }
    return payload, open_positions, unified_events


# ---------------------------------------------------------------------------
# Snapshot assembly & MTM enrichment
# ---------------------------------------------------------------------------


def collect_snapshot(
    bots_cfg: list[dict[str, Any]],
    no_network: bool = False,
    now_utc: datetime | None = None,
    hidden_bots: frozenset[str] | Iterable[str] | str | None = None,
) -> dict[str, Any]:
    t0 = time.time()
    now = now_utc or datetime.now(timezone.utc)
    hidden_set = (
        hidden_bots
        if isinstance(hidden_bots, frozenset)
        else parse_hidden_bots(hidden_bots)
    )
    system = collect_system_metrics(no_network=no_network)
    containers_by_name = {c["name"]: c for c in system.get("containers", [])}

    bots_output: list[dict[str, Any]] = []
    archived_bots_output: list[dict[str, Any]] = []
    all_open_positions: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []
    bot_errors: list[dict[str, str]] = []

    for bcfg in bots_cfg:
        if not bcfg.get("enabled", True):
            continue
        if is_bot_hidden(bcfg, hidden_set):
            continue
        if bcfg.get("archived", False):
            archived_bots_output.append(collect_archived_bot_summary(bcfg, containers_by_name))
            continue
        mtype = bcfg.get("module_type", "generic")
        try:
            if mtype == "poly_copy":
                b_payload, b_open, b_events = collect_poly_copy(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_weather":
                b_payload, b_open, b_events = collect_poly_weather(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_crypto":
                b_payload, b_open, b_events = collect_poly_crypto(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_sport":
                b_payload, b_open, b_events = collect_poly_sport(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_arb":
                b_payload, b_open, b_events = collect_poly_arb(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_bonds":
                b_payload, b_open, b_events = collect_poly_bonds(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_trackers":
                b_payload, b_open, b_events = collect_poly_trackers(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_maker":
                b_payload, b_open, b_events = collect_poly_maker(bcfg, containers_by_name, now_utc=now)
            elif mtype == "poly_news":
                b_payload, b_open, b_events = collect_poly_news(bcfg, containers_by_name, now_utc=now)
            else:
                b_payload, b_open, b_events = collect_generic_bot(bcfg, containers_by_name, now_utc=now)
            b_env = str(bcfg.get("env") or "paper").strip().lower()
            cfg_p = (bcfg.get("extra_files") or {}).get("config_path")
            raw_bcfg = read_json_file(cfg_p) if cfg_p else None
            exec_mode = str(
                (raw_bcfg.get("execution_mode") if isinstance(raw_bcfg, dict) else None)
                or ("LIVE_DRY_RUN" if b_env == "live" else "PAPER")
            ).strip().upper()
            b_payload["env"] = b_env
            b_payload["execution_mode"] = exec_mode
            bots_output.append(b_payload)
            all_open_positions.extend(b_open)
            all_events.extend(b_events)
        except Exception as exc:
            bot_errors.append({"bot_id": bcfg.get("id", "?"), "error": str(exc)})
            bots_output.append(
                {
                    "id": bcfg.get("id", "unknown"),
                    "name": bcfg.get("name", bcfg.get("id", "unknown")),
                    "subtitle": bcfg.get("subtitle", ""),
                    "strategy_type": bcfg.get("strategy_type", ""),
                    "module_type": mtype,
                    "icon": bcfg.get("icon", "cpu"),
                    "accent_color": bcfg.get("accent_color", "#6366f1"),
                    "db_path": bcfg.get("db_path", ""),
                    "db_size_bytes": 0,
                    "container_name": bcfg.get("container_name", ""),
                    "container": containers_by_name.get(bcfg.get("container_name", ""), {}),
                    "error": str(exc),
                    "state": {
                        "initial_balance_usd": 0.0,
                        "cash_usd": 0.0,
                        "peak_equity_usd": 0.0,
                        "daily_start_equity_usd": 0.0,
                        "is_active": False,
                        "pause_reason": f"collector_error: {exc}",
                        "updated_at": None,
                    },
                    "metrics": {
                        "initial_balance_usd": 0.0,
                        "cash_usd": 0.0,
                        "open_positions_count": 0,
                        "open_cost_usd": 0.0,
                        "open_mtm_value_usd": 0.0,
                        "realized_equity_usd": 0.0,
                        "mtm_equity_usd": 0.0,
                        "realized_pnl_usd": 0.0,
                        "realized_pnl_pct": 0.0,
                        "unrealized_pnl_usd": 0.0,
                        "unrealized_pnl_pct": 0.0,
                        "win_potential": calc_win_potential(0.0, 0.0),
                    },
                    "sparkline": [],
                    "action_counts": {},
                    "daily_stats": [],
                    "analytics": {"pnl_series": [], "daily_activity": []},
                    "open_positions": [],
                    "closed_positions": [],
                    "details": {},
                }
            )

    # Fetch live CLOB orderbooks (preferred: honest bid-MTM + empty_bids_zero) and fallback midpoints
    token_ids = [p.get("token_id", "") for p in all_open_positions if p.get("token_id")]
    orderbooks = fetch_clob_orderbooks(token_ids, no_network=no_network)
    live_mtm_prices: dict[str, tuple[float, str]] = {}
    for tid, book in orderbooks.items():
        px, src = price_from_orderbook(book)
        if px is not None and src in ("clob_mid", "empty_bids_zero"):
            live_mtm_prices[tid] = (px, src)

    remaining_token_ids = [tid for tid in token_ids if tid not in live_mtm_prices]
    midpoints = fetch_clob_midpoints(remaining_token_ids, no_network=no_network) if remaining_token_ids else {}
    for tid, mid_val in midpoints.items():
        if tid not in live_mtm_prices:
            live_mtm_prices[tid] = (mid_val, "clob_mid")

    # Enrich each bot's open positions, wallet unrealized PnL, and summary metrics
    total_initial = 0.0
    total_cash = 0.0
    total_open_cost = 0.0
    total_open_mtm = 0.0
    total_open_shares = 0.0
    total_open_count = 0
    total_realized_pnl = 0.0
    total_unrealized_pnl = 0.0
    daily_agg: dict[str, dict[str, Any]] = {}
    vertex_summary: dict[str, Any] | None = None

    for bot in bots_output:
        if bot.get("error"):
            continue
        open_pos = bot.get("open_positions", [])
        bot_open_cost = 0.0
        bot_open_mtm = 0.0
        bot_open_shares = 0.0
        wallet_unreal: dict[str, float] = {}
        wallet_open_cnt: dict[str, int] = {}
        wallet_open_cost: dict[str, float] = {}

        for p in open_pos:
            tid = p.get("token_id", "")
            entry_p = safe_float(p.get("entry_vwap"))
            shares = safe_float(p.get("shares"))
            cost = safe_float(p.get("cost_usd"))
            if tid in live_mtm_prices:
                mtm_p, mtm_src = live_mtm_prices[tid]
            else:
                mtm_p = entry_p
                mtm_src = "entry_fallback"
            is_live_mtm = mtm_src in ("clob_mid", "empty_bids_zero")
            mtm_val = shares * mtm_p
            unreal = mtm_val - cost
            unreal_pct = (unreal / cost * 100.0) if cost > 0 else 0.0
            win_pot = p.get("win_potential") or calc_win_potential(shares, cost)
            p["win_potential"] = win_pot
            p["mtm_price"] = round(mtm_p, 4)
            p["current_price"] = round(mtm_p, 4) if is_live_mtm else None
            p["entry_price"] = round(entry_p, 4) if entry_p > 0.0 else None
            p["cost_usd"] = round(cost, 2)
            p["shares"] = round(shares, 4)
            p["potential_payout_usd"] = round(max(0.0, safe_float(win_pot.get("payout_usd"))), 2)
            p["mtm_source"] = mtm_src
            p["mtm_value_usd"] = round(mtm_val, 2)
            p["unrealized_pnl_usd"] = round(unreal, 2)
            p["unrealized_pnl_pct"] = round(unreal_pct, 2)
            hint_info = calc_outcome_hint(
                mtm_price=mtm_p if is_live_mtm else None,
                mtm_source=mtm_src,
                cost_usd=cost,
                win_potential=win_pot,
                unrealized_pnl_usd=unreal,
                mtm_value_usd=mtm_val,
            )
            p["outcome_hint"] = hint_info["outcome_hint"]
            p["expected_pnl_usd"] = hint_info["expected_pnl_usd"]
            p["expected_payout_usd"] = hint_info["expected_payout_usd"]

            bot_open_cost += cost
            bot_open_mtm += mtm_val
            bot_open_shares += shares

            if bot["module_type"] == "poly_copy" and p.get("source_wallet"):
                wa = p["source_wallet"]
                wallet_unreal[wa] = wallet_unreal.get(wa, 0.0) + unreal
                wallet_open_cnt[wa] = wallet_open_cnt.get(wa, 0) + 1
                wallet_open_cost[wa] = wallet_open_cost.get(wa, 0.0) + cost

        if bot["module_type"] == "poly_copy":
            wallets = bot.get("details", {}).get("wallets", [])
            for w in wallets:
                wa = w["address"]
                w["open_positions_count"] = wallet_open_cnt.get(wa, 0)
                w["open_cost_usd"] = round(wallet_open_cost.get(wa, 0.0), 2)
                w["unrealized_pnl_usd"] = round(wallet_unreal.get(wa, 0.0), 2)
                w["total_pnl_usd"] = round(w["realized_pnl_usd"] + w["unrealized_pnl_usd"], 2)
                w["total_turnover_usd"] = round(
                    safe_float(w.get("closed_turnover_usd")) + w["open_cost_usd"], 2
                )
            enrich_and_rank_whales(wallets)

        if bot["module_type"] == "poly_news":
            vertex_summary = bot.get("details", {}).get("vertex_ai")

        st = bot["state"]
        init_bal = safe_float(st.get("initial_balance_usd"))
        cash = safe_float(st.get("cash_usd"))
        realized_eq = cash + bot_open_cost
        mtm_eq = cash + bot_open_mtm
        realized_pnl = realized_eq - init_bal
        realized_pnl_pct = (realized_pnl / init_bal * 100.0) if init_bal > 0 else 0.0
        unrealized_pnl = bot_open_mtm - bot_open_cost
        unrealized_pnl_pct = (unrealized_pnl / bot_open_cost * 100.0) if bot_open_cost > 0 else 0.0

        bot["metrics"] = {
            "initial_balance_usd": round(init_bal, 2),
            "cash_usd": round(cash, 2),
            "open_positions_count": len(open_pos),
            "open_cost_usd": round(bot_open_cost, 2),
            "open_mtm_value_usd": round(bot_open_mtm, 2),
            "realized_equity_usd": round(realized_eq, 2),
            "mtm_equity_usd": round(mtm_eq, 2),
            "realized_pnl_usd": round(realized_pnl, 2),
            "realized_pnl_pct": round(realized_pnl_pct, 2),
            "unrealized_pnl_usd": round(unrealized_pnl, 2),
            "unrealized_pnl_pct": round(unrealized_pnl_pct, 2),
            "win_potential": calc_win_potential(bot_open_shares, bot_open_cost),
        }

        realized_events = bot.pop("_realized_events", [])
        bot["sparkline"] = build_sparkline(
            initial_balance=init_bal,
            realized_events=realized_events,
            current_realized_equity=realized_eq,
            current_mtm_equity=mtm_eq,
            open_positions_count=len(open_pos),
        )
        bot["analytics"] = {
            "pnl_series": build_bot_pnl_series(
                daily_stats=bot.get("daily_stats", []),
                initial_balance=init_bal,
                current_unrealized_pnl=unrealized_pnl,
            ),
            "daily_activity": list(bot.get("daily_stats", [])),
        }
        bot["next_settlement"] = pick_next_settlement(open_pos)

        total_initial += init_bal
        total_cash += cash
        total_open_cost += bot_open_cost
        total_open_mtm += bot_open_mtm
        total_open_shares += bot_open_shares
        total_open_count += len(open_pos)
        total_realized_pnl += realized_pnl
        total_unrealized_pnl += unrealized_pnl

        for ds in bot.get("daily_stats", []):
            dkey = ds["date"]
            bucket = daily_agg.setdefault(
                dkey,
                {
                    "date": dkey,
                    "buys": 0,
                    "closes": 0,
                    "wins": 0,
                    "losses": 0,
                    "skips": 0,
                    "realized_pnl_usd": 0.0,
                    "buy_volume_usd": 0.0,
                    "payout_usd": 0.0,
                    "by_bot_buys": {},
                },
            )
            bucket["buys"] += safe_int(ds.get("buys"))
            bucket["closes"] += safe_int(ds.get("closes"))
            bucket["wins"] += safe_int(ds.get("wins"))
            bucket["losses"] += safe_int(ds.get("losses"))
            bucket["skips"] += safe_int(ds.get("skips"))
            bucket["realized_pnl_usd"] = round(bucket["realized_pnl_usd"] + safe_float(ds.get("realized_pnl_usd")), 2)
            bucket["buy_volume_usd"] = round(bucket["buy_volume_usd"] + safe_float(ds.get("buy_volume_usd")), 2)
            bucket["payout_usd"] = round(bucket["payout_usd"] + safe_float(ds.get("payout_usd")), 2)
            bucket["by_bot_buys"][bot["id"]] = safe_int(ds.get("buys"))

    total_realized_equity = total_cash + total_open_cost
    total_mtm_equity = total_cash + total_open_mtm
    total_realized_pnl_pct = (total_realized_pnl / total_initial * 100.0) if total_initial > 0 else 0.0
    total_unrealized_pnl_pct = (total_unrealized_pnl / total_open_cost * 100.0) if total_open_cost > 0 else 0.0
    utilization_pct = (total_open_cost / total_realized_equity * 100.0) if total_realized_equity > 0 else 0.0

    # Capital allocation segments (deployed per bot + free cash)
    allocation_segments: list[dict[str, Any]] = []
    for bot in bots_output:
        m = bot.get("metrics", {})
        deployed = safe_float(m.get("open_cost_usd"))
        allocation_segments.append(
            {
                "id": bot["id"],
                "label": bot["name"],
                "color": bot.get("accent_color", "#6366f1"),
                "amount_usd": round(deployed, 2),
                "cash_usd": round(safe_float(m.get("cash_usd")), 2),
                "equity_usd": round(safe_float(m.get("realized_equity_usd")), 2),
                "pct_of_portfolio": round((deployed / total_realized_equity * 100.0), 1) if total_realized_equity > 0 else 0.0,
            }
        )

    # Build global PnL & daily activity chart series
    sorted_days = sorted(daily_agg.values(), key=lambda x: x["date"])
    if not sorted_days:
        today = utc_now_iso()[:10]
        sorted_days = [
            {
                "date": today,
                "buys": 0,
                "closes": 0,
                "wins": 0,
                "losses": 0,
                "skips": 0,
                "realized_pnl_usd": 0.0,
                "buy_volume_usd": 0.0,
                "payout_usd": 0.0,
                "by_bot_buys": {},
            }
        ]

    pnl_series: list[dict[str, Any]] = []
    cum_realized = 0.0
    for idx, day in enumerate(sorted_days):
        cum_realized = round(cum_realized + day["realized_pnl_usd"], 2)
        is_last = idx == len(sorted_days) - 1
        mtm_delta = round(total_unrealized_pnl, 2) if is_last else 0.0
        pnl_series.append(
            {
                "date": day["date"],
                "realized_pnl_usd": cum_realized,
                "mtm_pnl_usd": round(cum_realized + mtm_delta, 2),
                "portfolio_mtm_usd": round(total_initial + cum_realized + mtm_delta, 2),
                "daily_realized_pnl_usd": day["realized_pnl_usd"],
                "buys": day["buys"],
                "closes": day["closes"],
                "wins": day.get("wins", 0),
                "losses": day.get("losses", 0),
                "skips": day["skips"],
                "buy_volume_usd": day["buy_volume_usd"],
                "payout_usd": day.get("payout_usd", 0.0),
            }
        )

    exec_events = [e for e in all_events if not str(e.get("action") or "").upper().startswith("SKIP_")]
    skip_events = [e for e in all_events if str(e.get("action") or "").upper().startswith("SKIP_")]
    exec_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    skip_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    combined_events = exec_events[:600] + skip_events[:150]
    combined_events.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    all_open_positions.sort(key=lambda p: str(p.get("opened_at") or ""), reverse=True)
    recent_closed, total_closed_count = build_recent_closed(bots_output, limit=RECENT_CLOSED_LIMIT)

    duration_ms = int((time.time() - t0) * 1000)
    bot_envs = {str(b.get("env") or "paper").lower() for b in bots_output}
    snap_env = "live" if (bot_envs == {"live"}) else "paper"
    exec_modes = [str(b.get("execution_mode") or "").upper() for b in bots_output]
    if snap_env == "live":
        if any(m in ("MICRO_LIVE", "LIVE") for m in exec_modes):
            live_exec_mode = "MICRO_LIVE"
        else:
            live_exec_mode = "LIVE_DRY_RUN"
    else:
        live_exec_mode = "PAPER"

    return {
        "schema_version": "1.0",
        "env": snap_env,
        "live_execution_mode": live_exec_mode,
        "collected_at": utc_now_iso(),
        "collect_duration_ms": duration_ms,
        "clob_midpoints_fetched": len(live_mtm_prices),
        "clob_tokens_total": len(set(token_ids)),
        "errors": bot_errors,
        "summary": {
            "initial_balance_usd": round(total_initial, 2),
            "realized_equity_usd": round(total_realized_equity, 2),
            "mtm_equity_usd": round(total_mtm_equity, 2),
            "cash_usd": round(total_cash, 2),
            "open_cost_usd": round(total_open_cost, 2),
            "open_mtm_value_usd": round(total_open_mtm, 2),
            "utilization_pct": round(utilization_pct, 1),
            "open_positions_count": total_open_count,
            "closed_positions_count": total_closed_count,
            "realized_pnl_usd": round(total_realized_pnl, 2),
            "realized_pnl_pct": round(total_realized_pnl_pct, 2),
            "unrealized_pnl_usd": round(total_unrealized_pnl, 2),
            "unrealized_pnl_pct": round(total_unrealized_pnl_pct, 2),
            "win_potential": calc_win_potential(total_open_shares, total_open_cost),
            "active_bots": sum(1 for b in bots_output if b.get("state", {}).get("is_active")),
            "total_bots": len(bots_output),
            "allocation": allocation_segments,
            "vertex_ai": vertex_summary,
        },
        "analytics": {
            "pnl_series": pnl_series,
            "daily_activity": sorted_days,
        },
        "bots": bots_output,
        "archived_bots": archived_bots_output,
        "open_positions": all_open_positions,
        "recent_closed": recent_closed,
        "events": combined_events,
        "system": system,
    }


# ---------------------------------------------------------------------------
# Safe pause / resume action
# ---------------------------------------------------------------------------


def execute_bot_toggle(
    bots_cfg: list[dict[str, Any]],
    bot_id: str,
    action: str,
) -> dict[str, Any]:
    target = next((b for b in bots_cfg if b.get("id") == bot_id), None)
    if target is None:
        raise ValueError(f"Unknown bot_id: {bot_id}")
    db_path = os.path.expanduser(str(target["db_path"]))
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Database not found: {db_path}")

    is_active = 1 if action == "resume" else 0
    pause_reason = None if action == "resume" else "manual_dashboard"
    now_iso = utc_now_iso()

    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        cur = conn.execute(
            "UPDATE bots_state SET is_active = ?, pause_reason = ?, updated_at = ? WHERE bot_id = ?",
            (is_active, pause_reason, now_iso, bot_id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            raise LookupError(f"bot_state_not_found:{bot_id}")
        conn.commit()
        row = conn.execute(
            "SELECT bot_id, is_active, pause_reason, updated_at FROM bots_state WHERE bot_id = ? LIMIT 1",
            (bot_id,),
        ).fetchone()
        state = dict(row) if row else {}
    finally:
        conn.close()

    return {
        "ok": True,
        "bot_id": bot_id,
        "action": action,
        "is_active": bool(state.get("is_active", is_active)),
        "pause_reason": state.get("pause_reason"),
        "updated_at": state.get("updated_at", now_iso),
    }


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def load_registry_from_args(args: argparse.Namespace) -> tuple[list[dict[str, Any]], frozenset[str]]:
    hidden_tokens: set[str] = set(parse_hidden_bots())
    if getattr(args, "hidden_bots", None):
        hidden_tokens.update(parse_hidden_bots(args.hidden_bots))
    if args.registry_stdin:
        raw = sys.stdin.read().strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("hidden_bots"), (list, str)):
                    hidden_tokens.update(parse_hidden_bots(parsed["hidden_bots"]))
                if isinstance(parsed.get("bots"), list):
                    return parsed["bots"], frozenset(hidden_tokens)
            if isinstance(parsed, list):
                return parsed, frozenset(hidden_tokens)
    if args.registry_file:
        data = read_json_file(args.registry_file)
        if isinstance(data, dict):
            if isinstance(data.get("hidden_bots"), (list, str)):
                hidden_tokens.update(parse_hidden_bots(data["hidden_bots"]))
            if isinstance(data.get("bots"), list):
                return data["bots"], frozenset(hidden_tokens)
        if isinstance(data, list):
            return data, frozenset(hidden_tokens)
    return DEFAULT_BOTS, frozenset(hidden_tokens)


def load_bots_from_args(args: argparse.Namespace) -> list[dict[str, Any]]:
    bots, _hidden = load_registry_from_args(args)
    return bots


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PolyHub VPS telemetry collector")
    parser.add_argument(
        "--action",
        choices=("collect", "pause", "resume", "geoblock"),
        default="collect",
        help="Operation mode (default: collect, strictly read-only)",
    )
    parser.add_argument("--bot", dest="bot_id", default=None, help="Target bot_id for pause/resume")
    parser.add_argument("--registry-stdin", action="store_true", help="Read bots registry JSON from stdin")
    parser.add_argument("--registry-file", default=None, help="Path to bots registry JSON file")
    parser.add_argument("--proxy-stdin", action="store_true", help="Read optional proxy_url JSON from stdin for --action geoblock")
    parser.add_argument("--env", choices=("paper", "live"), default=None, help="Optional env filter (paper|live)")
    parser.add_argument("--hidden-bots", default=None, help="Optional comma-separated hidden bot ids or module_types")
    parser.add_argument("--no-network", action="store_true", help="Skip outbound CLOB/geoblock HTTP requests")
    args = parser.parse_args(argv)

    try:
        if args.action == "geoblock":
            custom_proxy: str | None = None
            if args.proxy_stdin:
                raw_in = sys.stdin.read().strip()
                if raw_in:
                    parsed_in = json.loads(raw_in)
                    if isinstance(parsed_in, dict):
                        val = str(parsed_in.get("proxy_url") or "").strip()
                        if val:
                            custom_proxy = val
            result = fetch_geoblock(no_network=args.no_network, proxy_url=custom_proxy, force=True)
        elif args.action in ("pause", "resume"):
            bots_cfg, _hidden = load_registry_from_args(args)
            if not args.bot_id:
                raise ValueError("--bot <bot_id> is required for pause/resume")
            result = execute_bot_toggle(bots_cfg, args.bot_id, args.action)
        else:
            bots_cfg, hidden_set = load_registry_from_args(args)
            if args.env:
                bots_cfg = [
                    b for b in bots_cfg if str(b.get("env") or "paper").strip().lower() == args.env
                ]
            result = collect_snapshot(bots_cfg, no_network=args.no_network, hidden_bots=hidden_set)
            if args.env:
                result["env"] = args.env
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        sys.stdout.write("\n")
        return 0
    except Exception as exc:
        err = {"ok": False, "error": str(exc), "collected_at": utc_now_iso()}
        sys.stdout.write(json.dumps(err, ensure_ascii=False))
        sys.stdout.write("\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
