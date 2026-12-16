"""Background 10-second event watcher across all 4 read-only strategy SQLite DBs."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import BotTarget, HubConfig
from .formatter import (
    format_buy_alert,
    format_close_alert,
    format_critical_event_alert,
    format_daily_summary,
    format_kill_switch_alert,
)
from .reader import (
    PortfolioSnapshot,
    TelemetryReader,
    get_table_names,
    open_sqlite_ro,
    safe_float,
    safe_int,
)
from .state_db import HubStateDB

logger = logging.getLogger("poly_tg_hub.watcher")

SendFn = Callable[[str, dict[str, Any] | None], Awaitable[None]]
AiBriefFn = Callable[[PortfolioSnapshot], Awaitable[str | None]]


@dataclass(slots=True)
class WatchEvent:
    kind: str  # "buy" | "close" | "kill_switch" | "critical"
    bot_id: str
    text: str
    reply_markup: dict[str, Any] | None = None
    critical: bool = False


def _is_kill_switch_reason(reason: str | None) -> bool:
    r = (reason or "").strip().lower()
    if not r:
        return False
    return any(
        k in r
        for k in (
            "kill_switch",
            "daily_loss",
            "drawdown",
            "api_error",
            "consecutive",
            "reconcile_drift",
            "commit_failed",
            "clob_insufficient_balance",
            "insufficient_balance",
            "accounting_mismatch",
        )
    )


def _read_new_rows_sync(
    target: BotTarget,
    last_id: int | None,
    last_commit_failed_id: int | None = None,
) -> dict[str, Any]:
    """Read strictly :ro from strategy DB: max_id, state, trades, and critical events (CLOB_INSUFFICIENT_BALANCE / COMMIT_FAILED)."""
    if not os.path.exists(target.db_path):
        return {"exists": False}

    conn = open_sqlite_ro(target.db_path)
    try:
        tbls = get_table_names(conn)
        st_row = conn.execute("SELECT * FROM bots_state WHERE bot_id = ? LIMIT 1", (target.id,)).fetchone()
        if st_row is None:
            st_row = conn.execute("SELECT * FROM bots_state LIMIT 1").fetchone()
        st = dict(st_row) if st_row else {}
        is_active = bool(st.get("is_active", 0))
        pause_reason = st.get("pause_reason")
        cash_usd = safe_float(st.get("cash_usd"))
        open_cost_row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS c FROM positions WHERE bot_id = ? AND status = 'OPEN'",
            (target.id,),
        ).fetchone()
        open_cost = safe_float(open_cost_row["c"]) if open_cost_row else 0.0
        realized_eq = cash_usd + open_cost

        max_id = 0
        if "trades_log" in tbls:
            mr = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM trades_log WHERE bot_id = ?", (target.id,)).fetchone()
            max_id = safe_int(mr["m"]) if mr else 0

        max_cf_id = 0
        commit_failed_rows: list[dict[str, Any]] = []
        if "pending_orders" in tbls:
            cfr = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM pending_orders WHERE bot_id = ? AND status = 'COMMIT_FAILED'",
                (target.id,),
            ).fetchone()
            max_cf_id = safe_int(cfr["m"]) if cfr else 0
            if last_commit_failed_id is not None and max_cf_id > last_commit_failed_id:
                cf_rows = conn.execute(
                    """
                    SELECT * FROM pending_orders
                     WHERE bot_id = ? AND status = 'COMMIT_FAILED' AND id > ?
                     ORDER BY id ASC
                    """,
                    (target.id, last_commit_failed_id),
                ).fetchall()
                commit_failed_rows = [dict(r) for r in cf_rows]

        if last_id is None:
            return {
                "exists": True,
                "seeded": True,
                "max_id": max_id,
                "max_commit_failed_id": max_cf_id,
                "is_active": is_active,
                "pause_reason": pause_reason,
                "cash_usd": cash_usd,
                "realized_equity_usd": realized_eq,
                "rows": [],
                "commit_failed_rows": [],
            }

        wallet_labels: dict[str, str] = {}
        if target.module_type == "poly_copy" and "tracked_wallets" in tbls:
            for wr in conn.execute("SELECT address, label FROM tracked_wallets").fetchall():
                wallet_labels[str(wr["address"]).lower()] = str(wr["label"] or wr["address"][:10])

        new_rows: list[dict[str, Any]] = []
        if "trades_log" in tbls and max_id > last_id:
            rows = conn.execute(
                """
                SELECT * FROM trades_log
                 WHERE bot_id = ? AND id > ?
                   AND action IN ('BUY', 'SELL', 'RESOLVE', 'TAKE_PROFIT', 'CLOB_INSUFFICIENT_BALANCE')
                 ORDER BY id ASC
                """,
                (target.id, last_id),
            ).fetchall()
            for r in rows:
                d = dict(r)
                wa = str(d.get("source_wallet") or "").lower()
                if wa:
                    d["_whale_label"] = wallet_labels.get(wa, wa[:10])
                new_rows.append(d)

        return {
            "exists": True,
            "seeded": False,
            "max_id": max(max_id, last_id),
            "max_commit_failed_id": max(max_cf_id, last_commit_failed_id or 0),
            "is_active": is_active,
            "pause_reason": pause_reason,
            "cash_usd": cash_usd,
            "realized_equity_usd": realized_eq,
            "rows": new_rows,
            "commit_failed_rows": commit_failed_rows,
        }
    finally:
        conn.close()


def _format_market_from_log_row(target: BotTarget, row: dict[str, Any]) -> tuple[str, str, float]:
    if target.module_type == "poly_weather":
        city = str(row.get("city") or "")
        bucket = str(row.get("bucket_label") or "")
        tdate = str(row.get("target_date") or "")
        h = safe_int(row.get("horizon_days"))
        market = f"{city} · {bucket} ({tdate}, +{h}d)".strip(" ·")
        outcome = str(row.get("side") or "")
        price = safe_float(row.get("market_vwap"))
    elif target.module_type == "poly_crypto":
        asset = str(row.get("asset") or "").upper()
        strike = str(row.get("strike_label") or "")
        market = f"{asset} · {strike}" if (asset and strike) else str(row.get("question") or "-")
        outcome = str(row.get("side") or "")
        price = safe_float(row.get("market_vwap"))
    elif target.module_type == "poly_sport":
        sport = str(row.get("sport") or "").upper()
        title = str(row.get("match_title") or row.get("question") or "-")
        market = f"[{sport}] {title}" if sport else title
        outcome = str(row.get("outcome") or "")
        price = safe_float(row.get("market_vwap"))
    else:
        market = str(row.get("market_question") or row.get("question") or "-")
        outcome = str(row.get("outcome") or row.get("side") or "")
        price = safe_float(row.get("sim_price"), safe_float(row.get("wallet_price")))
    return market, outcome, price


class EventWatcher:
    def __init__(
        self,
        cfg: HubConfig,
        state_db: HubStateDB,
        reader: TelemetryReader,
        send_alert: SendFn,
        ai_brief_generator: AiBriefFn | None = None,
    ) -> None:
        self.cfg = cfg
        self.state_db = state_db
        self.reader = reader
        self.send_alert = send_alert
        self._ai_brief_generator = ai_brief_generator
        self._tz = ZoneInfo(cfg.timezone)
        try:
            sig = inspect.signature(send_alert)
            self._send_supports_critical = "critical" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            self._send_supports_critical = False

    async def _emit_alert(
        self,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        critical: bool = False,
    ) -> None:
        if self._send_supports_critical:
            await self.send_alert(text, reply_markup, critical=critical)  # type: ignore[call-arg]
        else:
            await self.send_alert(text, reply_markup)

    async def poll_once(self) -> list[WatchEvent]:
        """Inspect all enabled read-only strategy DBs once.

        First startup seeds cursors at MAX(id) with ZERO historical backfill spam.
        Subsequent polls emit alerts only for newly inserted BUY/SELL/RESOLVE/TAKE_PROFIT,
        critical live errors (CLOB_INSUFFICIENT_BALANCE, COMMIT_FAILED), and Kill-Switch transitions.
        """
        emitted: list[WatchEvent] = []

        for target in self.cfg.bots:
            cursor = self.state_db.get_cursor(target.id)
            last_id = cursor.last_trade_id if cursor is not None else None
            cf_meta_key = f"last_commit_failed_id_{target.id}"
            cf_raw = self.state_db.get_meta(cf_meta_key, "")
            last_cf_id = int(cf_raw) if cf_raw.isdigit() else (0 if last_id is not None else None)
            try:
                info = await asyncio.to_thread(_read_new_rows_sync, target, last_id, last_cf_id)
            except Exception as exc:
                logger.warning("Watcher read failed for %s: %s", target.id, exc)
                continue

            if not info.get("exists"):
                continue

            max_id = int(info["max_id"])
            max_cf_id = int(info.get("max_commit_failed_id") or 0)
            is_active = bool(info["is_active"])
            pause_reason = info.get("pause_reason")

            # First startup -> seed cursor at current MAX(id), send ZERO old trades!
            if info.get("seeded"):
                self.state_db.upsert_cursor(target.id, max_id, is_active, pause_reason)
                self.state_db.set_meta(cf_meta_key, str(max_cf_id))
                logger.info(
                    "Seeded watcher cursor for %s at last_trade_id=%d (active=%s) — zero backfill spam",
                    target.id, max_id, is_active,
                )
                continue

            # 1. Detect Kill-Switch transition (including reconcile_drift, commit_failed, daily_loss, drawdown, api_error)
            prev_active = cursor.last_is_active if cursor is not None else True
            prev_reason = cursor.last_pause_reason if cursor is not None else None
            if (
                not is_active
                and _is_kill_switch_reason(pause_reason)
                and (prev_active or pause_reason != prev_reason)
            ):
                portfolio = await self.reader.collect_portfolio()
                bsnap = next((b for b in portfolio.bots if b.target.id == target.id), None)
                if bsnap is not None:
                    text, kb = format_kill_switch_alert(bsnap, str(pause_reason))
                    ev = WatchEvent(kind="kill_switch", bot_id=target.id, text=text, reply_markup=kb, critical=True)
                    emitted.append(ev)
                    await self._emit_alert(ev.text, ev.reply_markup, critical=True)

            # 1b. Detect newly recorded COMMIT_FAILED rows in pending_orders (always critical, never muted)
            for cf_row in list(info.get("commit_failed_rows") or []):
                cf_text = format_critical_event_alert(
                    bot=target,
                    event_kind="COMMIT_FAILED",
                    detail=str(cf_row.get("note") or "db_commit_failed"),
                    market=str(cf_row.get("market_question") or cf_row.get("question") or ""),
                    outcome=str(cf_row.get("outcome") or ""),
                    size_usd=safe_float(cf_row.get("filled_usd"), safe_float(cf_row.get("requested_usd"))),
                    order_id=str(cf_row.get("order_id") or ""),
                )
                ev = WatchEvent(kind="critical", bot_id=target.id, text=cf_text, critical=True)
                emitted.append(ev)
                await self._emit_alert(ev.text, None, critical=True)
            if max_cf_id > (last_cf_id or 0) or not cf_raw:
                self.state_db.set_meta(cf_meta_key, str(max_cf_id))

            # 2. Process new BUY / SELL / RESOLVE / TAKE_PROFIT / CLOB_INSUFFICIENT_BALANCE rows
            final_cash_usd = float(info["cash_usd"])
            realized_eq = float(info["realized_equity_usd"])
            rows = list(info.get("rows") or [])
            # Reconstruct sequential cash_after per row when multiple fills commit in one poll batch
            net_cash_delta_remaining = 0.0
            for r_item in rows:
                r_act = str(r_item.get("action") or "").upper()
                r_sz = safe_float(r_item.get("size_usd"))
                r_fee = safe_float(r_item.get("fee_usd"))
                if r_act == "BUY":
                    net_cash_delta_remaining -= r_sz
                elif r_act in ("RESOLVE", "SELL", "TAKE_PROFIT"):
                    net_cash_delta_remaining += max(0.0, r_sz - r_fee)
            running_cash = final_cash_usd - net_cash_delta_remaining

            for row in rows:
                action = str(row.get("action") or "").upper()
                size_usd = safe_float(row.get("size_usd"))
                shares = safe_float(row.get("shares"))
                fee_usd = safe_float(row.get("fee_usd"))
                pnl_usd = safe_float(row.get("pnl_usd"))

                if action == "CLOB_INSUFFICIENT_BALANCE":
                    market, outcome, _ = _format_market_from_log_row(target, row)
                    crit_text = format_critical_event_alert(
                        bot=target,
                        event_kind="CLOB_INSUFFICIENT_BALANCE",
                        detail=str(row.get("note") or "insufficient_balance"),
                        market=market,
                        outcome=outcome,
                        size_usd=size_usd,
                    )
                    ev = WatchEvent(kind="critical", bot_id=target.id, text=crit_text, critical=True)
                    emitted.append(ev)
                    await self._emit_alert(ev.text, None, critical=True)
                    continue

                if action == "BUY":
                    running_cash -= size_usd
                elif action in ("RESOLVE", "SELL", "TAKE_PROFIT"):
                    running_cash += max(0.0, size_usd - fee_usd)

                if not self.state_db.should_notify_trade(target.id, action):
                    continue

                market, outcome, price = _format_market_from_log_row(target, row)
                row_cash = max(0.0, running_cash) if len(rows) > 1 else final_cash_usd

                if action == "BUY":
                    edge_raw = row.get("net_edge")
                    edge = safe_float(edge_raw) if edge_raw is not None else None
                    text = format_buy_alert(
                        bot=target,
                        market=market,
                        outcome=outcome,
                        size_usd=size_usd,
                        price=price,
                        shares=shares,
                        cash_usd=row_cash,
                        edge=edge,
                        whale_label=str(row.get("_whale_label") or ""),
                    )
                    ev = WatchEvent(kind="buy", bot_id=target.id, text=text)
                    emitted.append(ev)
                    await self._emit_alert(ev.text, None, critical=False)
                elif action in ("RESOLVE", "SELL", "TAKE_PROFIT"):
                    payout_usd = max(0.0, size_usd - fee_usd)
                    entry_cost_usd = max(0.0, payout_usd - pnl_usd)
                    text = format_close_alert(
                        bot=target,
                        action=action,
                        market=market,
                        outcome=outcome,
                        entry_cost_usd=entry_cost_usd,
                        payout_usd=payout_usd,
                        pnl_usd=pnl_usd,
                        updated_equity_usd=realized_eq,
                    )
                    ev = WatchEvent(kind="close", bot_id=target.id, text=text)
                    emitted.append(ev)
                    await self._emit_alert(ev.text, None, critical=False)

            # Persist updated cursor
            self.state_db.upsert_cursor(target.id, max_id, is_active, pause_reason)

        return emitted

    async def check_daily_summary(self, now_utc: datetime | None = None) -> bool:
        prefs = self.state_db.get_prefs()
        if not prefs.get("daily_summary", True):
            return False
        now = (now_utc or datetime.now(timezone.utc)).astimezone(self._tz)
        today_key = now.strftime("%Y-%m-%d")
        if self.state_db.get_meta("last_daily_summary_date") == today_key:
            return False
        if (now.hour, now.minute) < (self.cfg.daily_summary_hour, self.cfg.daily_summary_minute):
            return False

        portfolio = await self.reader.collect_portfolio(now_utc=now_utc)
        text = format_daily_summary(portfolio)
        await self._emit_alert(text, None, critical=False)
        if prefs.get("ai_daily_brief", True) and self._ai_brief_generator is not None:
            try:
                ai_text = await self._ai_brief_generator(portfolio)
                if ai_text:
                    await self._emit_alert(ai_text, None, critical=False)
            except Exception as exc:
                logger.warning("Daily AI brief generation failed: %s", exc)
        self.state_db.set_meta("last_daily_summary_date", today_key)
        logger.info("Sent daily summary for %s", today_key)
        return True
