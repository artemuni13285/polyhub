from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .control_bridge_client import DashboardControlBridgeClient
from .mtm_history import MtmHistoryStore, parse_utc_iso
from .registry import BOT_ID_RE, BotRegistry, is_bot_hidden, normalize_env
from .settlement import GammaSettlementCache
from .wallet import DEFAULT_LIVE_ENV_PATH, read_live_bot_modes

logger = logging.getLogger("poly_dashboard.ssh")
RECENT_CLOSED_LIMIT = 30


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_ssh_sync(
    ssh_host: str,
    remote_cmd: str,
    stdin_payload: str | None = None,
    timeout_sec: float = 25.0,
) -> tuple[int, str, str, int]:
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=10",
        ssh_host,
        remote_cmd,
    ]
    creationflags = 0
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        creationflags=creationflags,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def _run_local_sync(
    _ssh_host: str,
    remote_cmd: str,
    stdin_payload: str | None = None,
    timeout_sec: float = 25.0,
) -> tuple[int, str, str, int]:
    """Execute collector / config command locally on equicore-server (no SSH hop)."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["/bin/sh", "-c", remote_cmd],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def get_default_command_runner() -> Callable[..., tuple[int, str, str, int]]:
    mode = os.getenv("POLYHUB_EXEC_MODE", "ssh").strip().lower()
    if mode == "local":
        return _run_local_sync
    return _run_ssh_sync


class TelemetryManager:
    """Manages SSH or local telemetry collection, in-memory cache, periodic background refresh, and safe pause/resume."""

    def __init__(
        self,
        registry: BotRegistry,
        ssh_runner: Callable[..., tuple[int, str, str, int]] | None = None,
        settlement_cache: GammaSettlementCache | None = None,
        live_env_path: Path | str | None = None,
        control_bridge: DashboardControlBridgeClient | None = None,
        mtm_store: MtmHistoryStore | None = None,
    ) -> None:
        self.registry = registry
        self._ssh_runner = ssh_runner or get_default_command_runner()
        self._exec_mode = "local" if self._ssh_runner is _run_local_sync else "ssh"
        self._control_bridge = (
            control_bridge
            if control_bridge is not None
            else (DashboardControlBridgeClient.from_env() if self._exec_mode == "local" else None)
        )
        self._settlement_cache = settlement_cache or GammaSettlementCache()
        self._live_env_path = Path(live_env_path) if live_env_path is not None else DEFAULT_LIVE_ENV_PATH
        self._mtm_store: MtmHistoryStore | None = mtm_store
        self._lock = asyncio.Lock()
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._last_success_ts_by_env: dict[str, float] = {}
        self._last_success_at_by_env: dict[str, str | None] = {}
        self._last_attempt_at: str | None = None
        self._last_error: str | None = None
        self._last_latency_ms: int | None = None
        self._status: str = "connecting"
        self._bg_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def set_mtm_store(self, mtm_store: MtmHistoryStore | None) -> None:
        self._mtm_store = mtm_store

    def get_mtm_store(self) -> MtmHistoryStore | None:
        return self._mtm_store

    def get_cached_snapshot(self, env: str = "paper") -> dict[str, Any] | None:
        """Return the latest in-memory collector snapshot without triggering a new collector run."""
        env_key = normalize_env(env)
        snap = self._snapshots.get(env_key)
        return dict(snap) if snap is not None else None

    async def start(self) -> None:
        self._stop_event.clear()
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._background_loop(), name="poly_dashboard_refresher")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None

    async def _background_loop(self) -> None:
        while not self._stop_event.is_set():
            for env_name in ("paper", "live"):
                if self._stop_event.is_set():
                    break
                try:
                    await self.refresh(force=True, env=env_name)
                except Exception as exc:
                    logger.warning("Background telemetry refresh (%s) error: %s", env_name, exc)
            interval = self.registry.get_refresh_interval()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def get_ssh_meta(self, env: str = "paper") -> dict[str, Any]:
        env_key = normalize_env(env)
        interval = self.registry.get_refresh_interval()
        last_ts = self._last_success_ts_by_env.get(env_key, 0.0)
        age_sec = int(max(0.0, time.time() - last_ts)) if last_ts > 0 else None
        next_in = max(0, interval - age_sec) if age_sec is not None else 0
        return {
            "host": self.registry.get_ssh_host(),
            "mode": getattr(self, "_exec_mode", "ssh"),
            "status": self._status,
            "last_success_at": self._last_success_at_by_env.get(env_key),
            "last_attempt_at": self._last_attempt_at,
            "last_latency_ms": self._last_latency_ms,
            "last_error": self._last_error,
            "cache_age_seconds": age_sec,
            "refresh_interval_seconds": interval,
            "next_refresh_in_seconds": next_in,
        }

    @staticmethod
    def _is_micro_live_bot(bot: dict[str, Any]) -> bool:
        mode = str(bot.get("execution_mode") or "").strip().upper()
        return mode in ("MICRO_LIVE", "LIVE")

    @staticmethod
    def _compute_aggregates_for_bots(
        scoped_bots: list[dict[str, Any]],
        *,
        all_visible_bots: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Compute summary metrics & daily analytics strictly from `scoped_bots`."""
        def _f(val: Any) -> float:
            try:
                return float(val or 0.0)
            except (TypeError, ValueError):
                return 0.0

        def _i(val: Any) -> int:
            try:
                return int(val or 0)
            except (TypeError, ValueError):
                return 0

        total_initial = 0.0
        total_cash = 0.0
        total_open_cost = 0.0
        total_open_mtm = 0.0
        total_realized_pnl = 0.0
        total_unrealized_pnl = 0.0
        total_open_count = 0
        total_closed_count = 0
        total_win_payout = 0.0
        daily_agg: dict[str, dict[str, Any]] = {}

        for bot in scoped_bots:
            m = bot.get("metrics") if isinstance(bot.get("metrics"), dict) else {}
            b_init = _f(m.get("initial_balance_usd"))
            b_cash = _f(m.get("cash_usd"))
            b_open_cost = _f(m.get("open_cost_usd"))
            b_open_mtm = _f(m.get("open_mtm_value_usd"))
            b_realized = _f(m.get("realized_pnl_usd"))
            b_unreal = _f(m.get("unrealized_pnl_usd"))
            b_open_cnt = _i(m.get("open_positions_count"))

            total_initial += b_init
            total_cash += b_cash
            total_open_cost += b_open_cost
            total_open_mtm += b_open_mtm
            total_realized_pnl += b_realized
            total_unrealized_pnl += b_unreal
            total_open_count += b_open_cnt
            closed_list = bot.get("closed_positions")
            if isinstance(closed_list, list):
                total_closed_count += len(closed_list)

            wp = m.get("win_potential") if isinstance(m.get("win_potential"), dict) else None
            if wp is not None and wp.get("payout_usd") is not None:
                total_win_payout += _f(wp.get("payout_usd"))
            else:
                for pos in bot.get("open_positions") or []:
                    if not isinstance(pos, dict):
                        continue
                    p_wp = pos.get("win_potential") if isinstance(pos.get("win_potential"), dict) else {}
                    total_win_payout += _f(
                        p_wp.get("payout_usd") if p_wp.get("payout_usd") is not None else pos.get("shares")
                    )

            bot_daily = bot.get("daily_stats")
            if not isinstance(bot_daily, list) or not bot_daily:
                b_an = bot.get("analytics") if isinstance(bot.get("analytics"), dict) else {}
                bot_daily = b_an.get("daily_activity") if isinstance(b_an.get("daily_activity"), list) else []
            for ds in bot_daily:
                if not isinstance(ds, dict) or not ds.get("date"):
                    continue
                d_key = str(ds["date"])
                bucket = daily_agg.setdefault(
                    d_key,
                    {
                        "date": d_key,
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
                bucket["buys"] += _i(ds.get("buys"))
                bucket["closes"] += _i(ds.get("closes"))
                bucket["wins"] += _i(ds.get("wins"))
                bucket["losses"] += _i(ds.get("losses"))
                bucket["skips"] += _i(ds.get("skips"))
                bucket["realized_pnl_usd"] = round(bucket["realized_pnl_usd"] + _f(ds.get("realized_pnl_usd")), 2)
                bucket["buy_volume_usd"] = round(bucket["buy_volume_usd"] + _f(ds.get("buy_volume_usd")), 2)
                bucket["payout_usd"] = round(bucket["payout_usd"] + _f(ds.get("payout_usd")), 2)
                bucket["by_bot_buys"][str(bot.get("id") or "")] = _i(ds.get("buys"))

        total_realized_equity = total_cash + total_open_cost
        total_mtm_equity = total_cash + total_open_mtm
        total_realized_pnl_pct = (total_realized_pnl / total_initial * 100.0) if total_initial > 0 else 0.0
        total_unrealized_pnl_pct = (total_unrealized_pnl / total_open_cost * 100.0) if total_open_cost > 0 else 0.0
        utilization_pct = (total_open_cost / total_realized_equity * 100.0) if total_realized_equity > 0 else 0.0
        win_net = round(total_win_payout - total_open_cost, 2)
        win_roi = round((win_net / total_open_cost * 100.0), 1) if total_open_cost > 0 else 0.0

        allocation_segments: list[dict[str, Any]] = []
        for bot in scoped_bots:
            m = bot.get("metrics") if isinstance(bot.get("metrics"), dict) else {}
            deployed = _f(m.get("open_cost_usd"))
            allocation_segments.append(
                {
                    "id": str(bot.get("id") or ""),
                    "label": str(bot.get("name") or bot.get("id") or ""),
                    "color": str(bot.get("accent_color") or "#3b82f6"),
                    "amount_usd": round(deployed, 2),
                    "cash_usd": round(_f(m.get("cash_usd")), 2),
                    "equity_usd": round(_f(m.get("realized_equity_usd")), 2),
                    "pct_of_portfolio": round((deployed / total_realized_equity * 100.0), 1)
                    if total_realized_equity > 0
                    else 0.0,
                }
            )

        count_pool = all_visible_bots if all_visible_bots is not None else scoped_bots
        summary_update: dict[str, Any] = {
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
            "win_potential": {
                "payout_usd": round(total_win_payout, 2),
                "net_profit_usd": win_net,
                "roi_pct": win_roi,
            },
            "active_bots": sum(
                1 for b in count_pool if isinstance(b.get("state"), dict) and b["state"].get("is_active")
            ),
            "total_bots": len(count_pool),
            "allocation": allocation_segments,
        }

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
            cum_realized = round(cum_realized + float(day["realized_pnl_usd"]), 2)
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

        analytics_update = {
            "pnl_series": pnl_series,
            "daily_activity": sorted_days,
        }
        return summary_update, analytics_update

    @staticmethod
    def _normalize_feed_position(pos: dict[str, Any], *, is_open: bool) -> dict[str, Any]:
        """Guarantee `current_price`, `entry_price`, `cost_usd`, `potential_payout_usd`, `shares` on feed items."""
        def _opt_float(val: Any) -> float | None:
            if val is None or val == "":
                return None
            try:
                num = float(val)
                return num if (num == num and abs(num) != float("inf")) else None
            except (TypeError, ValueError):
                return None

        entry_p = _opt_float(pos.get("entry_price"))
        if entry_p is None or entry_p <= 0.0:
            vwap = _opt_float(pos.get("entry_vwap"))
            eff = _opt_float(pos.get("effective_price"))
            entry_p = vwap if (vwap is not None and vwap > 0.0) else (eff if (eff is not None and eff > 0.0) else None)
        pos["entry_price"] = round(entry_p, 4) if entry_p is not None else None

        shares = _opt_float(pos.get("shares")) or 0.0
        cost = _opt_float(pos.get("cost_usd"))
        if cost is None or cost <= 0.0:
            ec = _opt_float(pos.get("entry_cost_usd"))
            cost = ec if (ec is not None and ec > 0.0) else (cost or 0.0)
        pos["shares"] = round(shares, 4)
        pos["cost_usd"] = round(cost, 2)

        win_pot = pos.get("win_potential") if isinstance(pos.get("win_potential"), dict) else None
        pot_payout = _opt_float(pos.get("potential_payout_usd"))
        if pot_payout is None:
            if win_pot is not None and win_pot.get("payout_usd") is not None:
                pot_payout = _opt_float(win_pot.get("payout_usd")) or 0.0
            else:
                pot_payout = shares
        pos["potential_payout_usd"] = round(max(0.0, pot_payout), 2)

        if is_open:
            cur_p = _opt_float(pos.get("current_price"))
            if cur_p is None:
                mtm_src = str(pos.get("mtm_source") or "")
                mtm_p = _opt_float(pos.get("mtm_price"))
                if mtm_p is not None and (mtm_src == "clob_mid" or mtm_src != "entry_fallback"):
                    cur_p = mtm_p
            pos["current_price"] = round(cur_p, 4) if cur_p is not None else None
        else:
            cur_p = _opt_float(pos.get("current_price"))
            if cur_p is None:
                cur_p = _opt_float(pos.get("exit_price"))
            pos["current_price"] = round(cur_p, 4) if cur_p is not None else None
        return pos

    @classmethod
    def _ensure_feed_position_fields(cls, snapshot: dict[str, Any]) -> None:
        """Ensure open and closed feed items across snapshot and bots carry normalized price/payout fields."""
        for pos in snapshot.get("open_positions") or []:
            if isinstance(pos, dict):
                cls._normalize_feed_position(pos, is_open=True)
        for pos in snapshot.get("recent_closed") or []:
            if isinstance(pos, dict):
                cls._normalize_feed_position(pos, is_open=False)
        for bot in snapshot.get("bots") or []:
            if not isinstance(bot, dict):
                continue
            for pos in bot.get("open_positions") or []:
                if isinstance(pos, dict):
                    cls._normalize_feed_position(pos, is_open=True)
            for pos in bot.get("closed_positions") or []:
                if isinstance(pos, dict):
                    cls._normalize_feed_position(pos, is_open=False)

    @classmethod
    def _ensure_recent_closed(cls, snapshot: dict[str, Any], limit: int = RECENT_CLOSED_LIMIT) -> None:
        """Ensure snapshot carries `recent_closed` (newest-first, up to `limit`) across visible bots."""
        bots_list = snapshot.get("bots")
        if not isinstance(bots_list, list):
            snapshot["recent_closed"] = []
            return
        dict_bots = [b for b in bots_list if isinstance(b, dict)]
        visible_ids = {str(b.get("id") or "") for b in dict_bots}

        all_closed: list[dict[str, Any]] = []
        for bot in dict_bots:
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
                all_closed.append(item)

        if not all_closed and isinstance(snapshot.get("recent_closed"), list):
            all_closed = [
                dict(p)
                for p in snapshot["recent_closed"]
                if isinstance(p, dict) and str(p.get("bot_id") or "") in visible_ids
            ]

        def _sort_key(pos: dict[str, Any]) -> tuple[float, int]:
            dt = parse_utc_iso(pos.get("closed_at")) or parse_utc_iso(pos.get("opened_at"))
            ts = dt.timestamp() if dt is not None else 0.0
            try:
                pid = int(pos.get("id") or 0)
            except (TypeError, ValueError):
                pid = 0
            return (ts, pid)

        all_closed.sort(key=_sort_key, reverse=True)
        snapshot["recent_closed"] = all_closed[: max(0, int(limit))]
        summary = snapshot.get("summary")
        if isinstance(summary, dict):
            summary["closed_positions_count"] = len(all_closed)

    def _apply_hidden_bots_filter(self, snapshot: dict[str, Any]) -> None:
        """Defensively strip any bots matching DASHBOARD_HIDDEN_BOTS from snapshot and recompute KPIs."""
        hidden = self.registry.get_hidden_bots()
        if not hidden:
            return
        raw_bots = snapshot.get("bots")
        bots_list = [b for b in raw_bots if isinstance(b, dict)] if isinstance(raw_bots, list) else []
        visible_bots = [b for b in bots_list if not is_bot_hidden(b, hidden)]
        removed_any = len(visible_bots) != len(bots_list)

        visible_ids = {str(b.get("id") or "") for b in visible_bots}

        raw_open = snapshot.get("open_positions")
        if isinstance(raw_open, list):
            filtered_open = [
                p
                for p in raw_open
                if isinstance(p, dict)
                and not is_bot_hidden(str(p.get("bot_id") or ""), hidden)
                and (not visible_ids or str(p.get("bot_id") or "") in visible_ids)
            ]
            if len(filtered_open) != len(raw_open):
                removed_any = True
            snapshot["open_positions"] = filtered_open

        raw_events = snapshot.get("events")
        if isinstance(raw_events, list):
            filtered_events = [
                ev
                for ev in raw_events
                if isinstance(ev, dict)
                and not is_bot_hidden(str(ev.get("bot_id") or ""), hidden)
                and (not visible_ids or str(ev.get("bot_id") or "") in visible_ids)
            ]
            if len(filtered_events) != len(raw_events):
                removed_any = True
            snapshot["events"] = filtered_events

        raw_closed = snapshot.get("recent_closed")
        if isinstance(raw_closed, list):
            snapshot["recent_closed"] = [
                p
                for p in raw_closed
                if isinstance(p, dict)
                and not is_bot_hidden(str(p.get("bot_id") or ""), hidden)
                and (not visible_ids or str(p.get("bot_id") or "") in visible_ids)
            ]

        raw_archived = snapshot.get("archived_bots")
        if isinstance(raw_archived, list):
            snapshot["archived_bots"] = [
                b for b in raw_archived if isinstance(b, dict) and not is_bot_hidden(b, hidden)
            ]

        if removed_any:
            snapshot["bots"] = visible_bots
            summary = dict(snapshot.get("summary") or {})
            sum_upd, an_upd = self._compute_aggregates_for_bots(visible_bots, all_visible_bots=visible_bots)
            summary.update(sum_upd)
            snapshot["summary"] = summary
            existing_an = dict(snapshot.get("analytics") or {})
            existing_an.update(an_upd)
            snapshot["analytics"] = existing_an

    @classmethod
    def _recompute_hybrid_live_aggregates(cls, snapshot: dict[str, Any]) -> None:
        """In hybrid Live mode (MICRO_LIVE + LIVE_DRY_RUN), aggregate summary & analytics strictly over MICRO_LIVE bots."""
        bots_list = snapshot.get("bots")
        summary = snapshot.get("summary")
        if not isinstance(bots_list, list) or not isinstance(summary, dict):
            return

        dict_bots = [b for b in bots_list if isinstance(b, dict)]
        real_bots = [b for b in dict_bots if cls._is_micro_live_bot(b)]
        dry_bots = [b for b in dict_bots if not cls._is_micro_live_bot(b)]

        if not real_bots:
            summary["scope"] = "all"
            summary["micro_live_bots_count"] = 0
            summary["excluded_dry_run_count"] = 0
            return

        if not dry_bots:
            summary["scope"] = "micro_live_only"
            summary["micro_live_bots_count"] = len(real_bots)
            summary["excluded_dry_run_count"] = 0
            return

        sum_upd, an_upd = cls._compute_aggregates_for_bots(real_bots, all_visible_bots=dict_bots)
        summary.update(sum_upd)
        summary["scope"] = "micro_live_only"
        summary["micro_live_bots_count"] = len(real_bots)
        summary["excluded_dry_run_count"] = len(dry_bots)
        snapshot["analytics"] = an_upd

    def _apply_live_bot_modes(self, snapshot: dict[str, Any], env_key: str) -> None:
        if env_key != "live":
            return
        hidden = self.registry.get_hidden_bots()
        live_info = read_live_bot_modes(self._live_env_path, hidden_bots=hidden)
        if live_info.get("source") == "live_env":
            bot_modes = live_info.get("bots") or {}
            bots_list = snapshot.get("bots")
            if isinstance(bots_list, list):
                for bot in bots_list:
                    if not isinstance(bot, dict):
                        continue
                    bid = str(bot.get("id") or "")
                    if bid in bot_modes:
                        bot["execution_mode"] = bot_modes[bid]["execution_mode"]
            snapshot["live_execution_mode"] = live_info["live_execution_mode"]
            snapshot["live_bots"] = live_info
        self._recompute_hybrid_live_aggregates(snapshot)

    async def _attach_mtm_history(self, snapshot: dict[str, Any], env_key: str) -> None:
        """Attach real recorded MTM history to portfolio analytics and each bot's analytics."""
        bots_raw = snapshot.get("bots")
        bots_list = [dict(b) for b in bots_raw if isinstance(b, dict)] if isinstance(bots_raw, list) else []
        bot_ids = [str(b.get("id") or "") for b in bots_list if b.get("id")]

        summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), dict) else {}
        scope = str(summary.get("scope") or "all")
        now_dt = parse_utc_iso(snapshot.get("collected_at"))

        if self._mtm_store is not None:
            try:
                portfolio_hist, per_bot_hist = await asyncio.to_thread(
                    self._mtm_store.get_snapshot_histories,
                    env_key,
                    bot_ids=bot_ids,
                    scope=scope,
                    compact=True,
                    now_utc=now_dt,
                )
            except Exception as exc:
                logger.warning("Failed to read MTM history (%s): %s", env_key, exc)
                portfolio_hist, per_bot_hist = [], {}
        else:
            portfolio_hist, per_bot_hist = [], {}

        existing_analytics = snapshot.get("analytics")
        base_analytics = dict(existing_analytics) if isinstance(existing_analytics, dict) else {}
        base_analytics.setdefault("pnl_series", [])
        base_analytics.setdefault("daily_activity", [])
        base_analytics["mtm_history"] = portfolio_hist
        snapshot["analytics"] = base_analytics

        updated_bots: list[dict[str, Any]] = []
        for bot in bots_list:
            bid = str(bot.get("id") or "")
            existing_b_an = bot.get("analytics")
            b_an = dict(existing_b_an) if isinstance(existing_b_an, dict) else {}
            b_an.setdefault("pnl_series", [])
            b_an.setdefault("daily_activity", list(bot.get("daily_stats") or []))
            b_an["mtm_history"] = per_bot_hist.get(bid, [])
            bot["analytics"] = b_an
            updated_bots.append(bot)
        snapshot["bots"] = updated_bots

    async def get_snapshot(self, env: str = "paper") -> dict[str, Any]:
        env_key = normalize_env(env)
        if env_key not in self._snapshots:
            await self.refresh(force=True, env=env_key)
        snap = self._snapshots.get(env_key)
        if snap is None:
            fallback: dict[str, Any] = {
                "schema_version": "1.0",
                "env": env_key,
                "live_execution_mode": "LIVE_DRY_RUN" if env_key == "live" else "PAPER",
                "collected_at": utc_now_iso(),
                "errors": [{"bot_id": "ssh", "error": self._last_error or "No data collected yet"}],
                "summary": {
                    "initial_balance_usd": 0.0,
                    "realized_equity_usd": 0.0,
                    "mtm_equity_usd": 0.0,
                    "cash_usd": 0.0,
                    "open_cost_usd": 0.0,
                    "open_mtm_value_usd": 0.0,
                    "utilization_pct": 0.0,
                    "open_positions_count": 0,
                    "closed_positions_count": 0,
                    "realized_pnl_usd": 0.0,
                    "realized_pnl_pct": 0.0,
                    "unrealized_pnl_usd": 0.0,
                    "unrealized_pnl_pct": 0.0,
                    "win_potential": {"payout_usd": 0.0, "net_profit_usd": 0.0, "roi_pct": 0.0},
                    "active_bots": 0,
                    "total_bots": 0,
                    "allocation": [],
                    "vertex_ai": None,
                },
                "analytics": {"pnl_series": [], "daily_activity": [], "mtm_history": []},
                "bots": [],
                "archived_bots": [],
                "open_positions": [],
                "recent_closed": [],
                "events": [],
                "system": {"containers": [], "geoblock": {}, "cpu": {}, "ram": {}, "disk": {}, "swap": {}},
                "ssh": self.get_ssh_meta(env_key),
            }
            self._apply_live_bot_modes(fallback, env_key)
            await self._attach_mtm_history(fallback, env_key)
            return fallback

        result = dict(snap)
        self._apply_hidden_bots_filter(result)
        await self._settlement_cache.enrich_snapshot(result)
        self._apply_live_bot_modes(result, env_key)
        self._ensure_recent_closed(result)
        await self._attach_mtm_history(result, env_key)
        result["env"] = env_key
        result["ssh"] = self.get_ssh_meta(env_key)
        return result

    async def refresh(self, force: bool = False, env: str = "paper") -> dict[str, Any]:
        env_key = normalize_env(env)
        async with self._lock:
            now = time.time()
            interval = self.registry.get_refresh_interval()
            existing = self._snapshots.get(env_key)
            last_ts = self._last_success_ts_by_env.get(env_key, 0.0)
            if not force and existing is not None and (now - last_ts) < max(5, interval - 2):
                res = dict(existing)
                self._apply_hidden_bots_filter(res)
                self._ensure_recent_closed(res)
                self._ensure_feed_position_fields(res)
                await self._attach_mtm_history(res, env_key)
                res["env"] = env_key
                res["ssh"] = self.get_ssh_meta(env_key)
                return res

            self._last_attempt_at = utc_now_iso()
            reg_data = self.registry.get_registry_for_env(env_key)
            ssh_host = str(reg_data.get("ssh_host") or "equicore-server")
            collector_path = str(reg_data.get("collector_remote_path") or "~/sim_bots/hub_collector.py")
            remote_cmd = f"python3 {collector_path} --registry-stdin"
            stdin_payload = json.dumps(reg_data, ensure_ascii=False)

            try:
                rc, stdout, stderr, elapsed_ms = await asyncio.to_thread(
                    self._ssh_runner, ssh_host, remote_cmd, stdin_payload, 25.0
                )
                self._last_latency_ms = elapsed_ms
                if rc != 0:
                    err_msg = (stderr or stdout or f"SSH exit code {rc}").strip()[:400]
                    self._status = "error"
                    self._last_error = err_msg
                    logger.warning("Collector failed (%s, rc=%s): %s", env_key, rc, err_msg)
                else:
                    parsed = json.loads(stdout)
                    if not isinstance(parsed, dict) or parsed.get("ok") is False:
                        err_msg = str(parsed.get("error") if isinstance(parsed, dict) else "Invalid JSON payload")
                        self._status = "error"
                        self._last_error = err_msg
                    else:
                        parsed["env"] = env_key
                        self._apply_hidden_bots_filter(parsed)
                        await self._settlement_cache.enrich_snapshot(parsed)
                        self._apply_live_bot_modes(parsed, env_key)
                        self._ensure_recent_closed(parsed)
                        self._ensure_feed_position_fields(parsed)
                        self._snapshots[env_key] = parsed
                        self._last_success_ts_by_env[env_key] = time.time()
                        self._last_success_at_by_env[env_key] = utc_now_iso()
                        self._status = "connected"
                        self._last_error = None
            except subprocess.TimeoutExpired:
                self._status = "error"
                self._last_error = "Таймаут SSH-запроса к equicore-server (25с)"
            except Exception as exc:
                self._status = "error"
                self._last_error = str(exc)

            if env_key in self._snapshots:
                res = dict(self._snapshots[env_key])
                self._apply_hidden_bots_filter(res)
                self._ensure_recent_closed(res)
                self._ensure_feed_position_fields(res)
                await self._attach_mtm_history(res, env_key)
                res["env"] = env_key
                res["ssh"] = self.get_ssh_meta(env_key)
                return res
            return await self.get_snapshot(env=env_key)

    async def toggle_bot(self, bot_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            raise ValueError("Invalid action; expected pause or resume")
        if not BOT_ID_RE.match(bot_id):
            raise ValueError("Invalid bot_id format")
        bot_cfg = self.registry.get_bot(bot_id)
        if bot_cfg is None:
            raise LookupError(f"Bot '{bot_id}' not found in bots_registry.json")

        bot_env = normalize_env(bot_cfg.get("env"))

        if self._control_bridge is not None and self._control_bridge.is_configured():
            async with self._lock:
                parsed = await self._control_bridge.toggle_bot(bot_id, action)
            snapshot = await self.refresh(force=True, env=bot_env)
            return {
                "toggle": parsed,
                "snapshot": snapshot,
            }

        if self._exec_mode == "local" and bot_env == "live":
            raise RuntimeError("control_bridge_unavailable_for_live_bot")

        reg_data = self.registry.get_registry_for_env(bot_env)
        ssh_host = str(reg_data.get("ssh_host") or "equicore-server")
        collector_path = str(reg_data.get("collector_remote_path") or "~/sim_bots/hub_collector.py")
        remote_cmd = f"python3 {collector_path} --action {action} --bot {bot_id} --registry-stdin"
        stdin_payload = json.dumps(reg_data, ensure_ascii=False)

        async with self._lock:
            rc, stdout, stderr, elapsed_ms = await asyncio.to_thread(
                self._ssh_runner, ssh_host, remote_cmd, stdin_payload, 15.0
            )
            self._last_latency_ms = elapsed_ms
            if rc != 0:
                err_msg = (stderr or stdout or f"SSH exit code {rc}").strip()[:400]
                raise RuntimeError(f"Failed to {action} bot '{bot_id}': {err_msg}")
            parsed = json.loads(stdout)
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                raise RuntimeError(str(parsed.get("error") if isinstance(parsed, dict) else "Unexpected response"))

        # Refresh snapshot immediately for that exact env so UI gets fresh isolated state
        snapshot = await self.refresh(force=True, env=bot_env)
        return {
            "toggle": parsed,
            "snapshot": snapshot,
        }
