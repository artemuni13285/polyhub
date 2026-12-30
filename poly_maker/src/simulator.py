"""Pessimistic Paper Execution Adapter & Maker Simulation Engine (modular for future LiveClobAdapter swap)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from .config import MakerConfig
from .db import MakerDB
from .quoting import (
    EqualShareQuote,
    NormalizedOrderbook,
    calc_taker_fee_usd,
    compute_book_competition,
    compute_equal_share_quote,
    estimate_rewards_for_quote,
)
from .risk import (
    VolatilityCircuitBreaker,
    check_macro_calendar_stop,
    evaluate_portfolio_kill_switch,
    should_force_adverse_unload,
)
from .scanner import CandidateMarket, MarketScanner, PolymarketMakerAPIClient
from .ws_client import ClobMarketWebSocket, LiveBookTop

logger = logging.getLogger("poly_maker.simulator")


@dataclass(slots=True)
class VirtualRestingOrder:
    condition_id: str
    side: str  # "YES" | "NO"
    limit_price: float  # BUY YES @ limit_price OR BUY NO @ limit_price
    yes_equiv_price: float  # limit_price for YES; (1 - limit_price) for NO
    shares: int
    placed_at: datetime
    cancel_effective_at: datetime | None = None  # Non-None while cancel is in-flight (+500ms latency)


@dataclass(slots=True)
class SimulatedFill:
    condition_id: str
    side: str  # "YES" | "NO"
    fill_price: float
    shares: int
    trigger_reason: str


class ExecutionAdapter(Protocol):
    """Minimal adapter contract: swap PaperExecutionAdapter -> LiveClobAdapter for future Live Wallet."""

    def get_active_orders(self, condition_id: str) -> list[VirtualRestingOrder]: ...

    def place_or_replace_quotes(
        self,
        condition_id: str,
        quote: EqualShareQuote,
        *,
        now_utc: datetime,
    ) -> None: ...

    def cancel_market_quotes(self, condition_id: str, *, now_utc: datetime) -> None: ...

    def evaluate_market_tick(
        self,
        condition_id: str,
        *,
        best_bid: float,
        best_ask: float,
        now_utc: datetime,
    ) -> list[SimulatedFill]: ...


class PaperExecutionAdapter:
    """Strictly pessimistic Shadow/Paper execution adapter (ZERO real orders, ZERO wallet touch).

    Pessimistic fill rules (always play AGAINST us):
    1. Touch (`best_ask == yes_bid` or `best_bid == yes_ask`): 0% fill (HFT queue is ahead of us).
    2. Strict break (`best_ask < yes_bid` or `best_bid > yes_ask`): 100% toxic fill at our limit price!
    3. Artificial `+500ms` cancel latency: a cancelled/replaced quote stays exposed until
       `t_cancel + cancel_latency_ms`; if market breaks it during that window, we take a 100% toxic fill!
    """

    def __init__(self, *, cancel_latency_ms: int = 500) -> None:
        self.cancel_latency_ms = max(0, int(cancel_latency_ms))
        self._resting: dict[str, list[VirtualRestingOrder]] = {}
        self._pending_cancels: dict[str, list[VirtualRestingOrder]] = {}
        self._last_requote_at: dict[str, datetime] = {}
        self._quoted_midpoint: dict[str, float] = {}

    def get_active_orders(self, condition_id: str) -> list[VirtualRestingOrder]:
        return list(self._resting.get(condition_id, ()))

    def get_quoted_midpoint(self, condition_id: str) -> float:
        return self._quoted_midpoint.get(condition_id, 0.0)

    def can_requote(
        self,
        condition_id: str,
        new_midpoint: float,
        *,
        now_utc: datetime,
        min_mid_delta: float,
        min_interval_sec: float,
    ) -> bool:
        prev_mid = self._quoted_midpoint.get(condition_id, 0.0)
        if prev_mid <= 0.0:
            return True
        if abs(new_midpoint - prev_mid) < min_mid_delta - 1e-9:
            return False
        prev_ts = self._last_requote_at.get(condition_id)
        if prev_ts is not None and (now_utc - prev_ts).total_seconds() < min_interval_sec:
            return False
        return True

    def _queue_for_delayed_cancel(self, condition_id: str, now_utc: datetime) -> None:
        old_orders = self._resting.pop(condition_id, [])
        if not old_orders:
            return
        if self.cancel_latency_ms <= 0:
            return
        eff_at = now_utc + timedelta(milliseconds=self.cancel_latency_ms)
        pending = self._pending_cancels.setdefault(condition_id, [])
        for o in old_orders:
            o.cancel_effective_at = eff_at
            pending.append(o)

    def cancel_market_quotes(self, condition_id: str, *, now_utc: datetime) -> None:
        self._queue_for_delayed_cancel(condition_id, now_utc)
        self._quoted_midpoint.pop(condition_id, None)

    def place_or_replace_quotes(
        self,
        condition_id: str,
        quote: EqualShareQuote,
        *,
        now_utc: datetime,
    ) -> None:
        self._queue_for_delayed_cancel(condition_id, now_utc)
        new_orders: list[VirtualRestingOrder] = []
        if quote.yes_shares > 0 and quote.yes_bid > 0.0:
            new_orders.append(
                VirtualRestingOrder(
                    condition_id=condition_id,
                    side="YES",
                    limit_price=quote.yes_bid,
                    yes_equiv_price=quote.yes_bid,
                    shares=int(quote.yes_shares),
                    placed_at=now_utc,
                )
            )
        if quote.no_shares > 0 and quote.no_bid > 0.0:
            new_orders.append(
                VirtualRestingOrder(
                    condition_id=condition_id,
                    side="NO",
                    limit_price=quote.no_bid,
                    yes_equiv_price=quote.yes_ask,
                    shares=int(quote.no_shares),
                    placed_at=now_utc,
                )
            )
        self._resting[condition_id] = new_orders
        self._last_requote_at[condition_id] = now_utc
        self._quoted_midpoint[condition_id] = quote.midpoint

    def _is_order_broken(self, order: VirtualRestingOrder, best_bid: float, best_ask: float) -> tuple[bool, str]:
        """Strict break only (touch == 0% fill):
        - BUY YES @ p_yes_bid is broken ONLY when market best_ask < p_yes_bid.
        - BUY NO @ p_no_bid (= SELL YES @ 1 - p_no_bid = yes_ask) is broken ONLY when market best_bid > yes_ask.
        """
        if order.side == "YES":
            if best_ask > 0.0 and best_ask < order.limit_price - 1e-9:
                return True, f"best_ask={best_ask:.4f}<yes_bid={order.limit_price:.4f}"
        elif order.side == "NO":
            if best_bid > 0.0 and best_bid > order.yes_equiv_price + 1e-9:
                return True, f"best_bid={best_bid:.4f}>yes_ask={order.yes_equiv_price:.4f}"
        return False, ""

    def evaluate_market_tick(
        self,
        condition_id: str,
        *,
        best_bid: float,
        best_ask: float,
        now_utc: datetime,
    ) -> list[SimulatedFill]:
        """Check both in-flight (+500ms cancel-latency) and active resting quotes for strict toxic breaks."""
        fills: list[SimulatedFill] = []

        # 1. Check orders still exposed during +500ms cancel latency
        pending = self._pending_cancels.get(condition_id, [])
        still_pending: list[VirtualRestingOrder] = []
        for ord_p in pending:
            if ord_p.cancel_effective_at is not None and now_utc >= ord_p.cancel_effective_at:
                continue  # cancel landed cleanly before this update
            broken, why = self._is_order_broken(ord_p, best_bid, best_ask)
            if broken:
                fills.append(
                    SimulatedFill(
                        condition_id=condition_id,
                        side=ord_p.side,
                        fill_price=ord_p.limit_price,
                        shares=ord_p.shares,
                        trigger_reason=f"cancel_race_{self.cancel_latency_ms}ms:{why}",
                    )
                )
            else:
                still_pending.append(ord_p)
        if still_pending:
            self._pending_cancels[condition_id] = still_pending
        else:
            self._pending_cancels.pop(condition_id, None)

        # 2. Check active resting quotes
        active = self._resting.get(condition_id, [])
        survivors: list[VirtualRestingOrder] = []
        for ord_a in active:
            broken, why = self._is_order_broken(ord_a, best_bid, best_ask)
            if broken:
                fills.append(
                    SimulatedFill(
                        condition_id=condition_id,
                        side=ord_a.side,
                        fill_price=ord_a.limit_price,
                        shares=ord_a.shares,
                        trigger_reason=f"toxic_break:{why}",
                    )
                )
            else:
                survivors.append(ord_a)
        self._resting[condition_id] = survivors
        return fills


class MakerEngine:
    """Main orchestrator for sim_poly_maker: 6h scanner, WS L2 quotes, pessimistic fills & 60s reward ticks."""

    def __init__(
        self,
        *,
        cfg: MakerConfig,
        db: MakerDB,
        api: PolymarketMakerAPIClient,
        adapter: PaperExecutionAdapter | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        if cfg.execution_mode != "PAPER":
            raise ValueError(f"MakerEngine only supports PAPER mode (got {cfg.execution_mode!r})")
        self.cfg = cfg
        self.db = db
        self.api = api
        self.scanner = MarketScanner(cfg=cfg, api=api)
        self.adapter = adapter or PaperExecutionAdapter(cancel_latency_ms=cfg.quoting.cancel_latency_ms)
        self.circuit_breaker = VolatilityCircuitBreaker(
            window_seconds=cfg.risk.circuit_breaker_window_seconds,
            jump_threshold_usd=cfg.risk.circuit_breaker_jump_usd,
            cooldown_minutes=cfg.risk.circuit_breaker_cooldown_minutes,
        )
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()

        # Runtime lookup maps synced with DB maker_markets
        self._markets_by_cid: dict[str, dict[str, Any]] = {}
        self._cid_by_yes_token: dict[str, str] = {}
        self._latest_books: dict[str, NormalizedOrderbook] = {}
        # Pending settled-unload timers: (condition_id, side) -> (deadline_utc, trigger_reason)
        self._unload_wait: dict[tuple[str, str], tuple[datetime, str]] = {}
        self._ws_client: ClobMarketWebSocket | None = None
        self._consecutive_api_errors: int = 0
        self._ticks_completed: int = 0
        self._last_scan_stats: dict[str, Any] = {}

    def attach_ws(self, ws_client: ClobMarketWebSocket) -> None:
        self._ws_client = ws_client

    def _now_utc(self) -> datetime:
        return self._now_fn().astimezone(timezone.utc)

    def is_in_unload_wait(self, condition_id: str) -> bool:
        return any(cid == condition_id for cid, _ in self._unload_wait)

    def has_pending_unloads(self) -> bool:
        return bool(self._unload_wait)

    def has_expired_unload_wait(self, now_utc: datetime | None = None) -> bool:
        ref = now_utc or self._now_utc()
        return any(ref >= deadline for deadline, _ in self._unload_wait.values())

    def _unload_wait_reason(self, condition_id: str) -> str:
        parts = []
        for (cid, side), (deadline, reason) in self._unload_wait.items():
            if cid == condition_id:
                parts.append(f"{side}:{reason}@{deadline.strftime('%H:%M:%SZ')}")
        return "UNLOADING_WAIT(" + ";".join(parts) + ")" if parts else ""

    async def ensure_tier_a_clean_epoch_meta(self, *, now_iso: str | None = None) -> dict[str, str]:
        """Idempotently anchor `tier_a_clean_start_ts` & `tier_a_clean_start_equity` in `bot_meta` (no DB reset)."""
        if not self.cfg.scanner.tier_a_only:
            return {}
        existing_ts = await self.db.get_meta("tier_a_clean_start_ts")
        existing_eq = await self.db.get_meta("tier_a_clean_start_equity")
        if existing_ts and existing_eq:
            return {"tier_a_clean_start_ts": existing_ts, "tier_a_clean_start_equity": existing_eq}
        ts = now_iso or self._now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        acct = await self.db.check_accounting()
        eq_str = f"{float(acct.get('lhs_equity_usd') or 0.0):.2f}"
        if not existing_ts:
            await self.db.set_meta("tier_a_clean_start_ts", ts, now_iso=ts)
            existing_ts = ts
        if not existing_eq:
            await self.db.set_meta("tier_a_clean_start_equity", eq_str, now_iso=ts)
            existing_eq = eq_str
        logger.info(
            "TIER_A_CLEAN_EPOCH_MARKED | tier_a_clean_start_ts=%s | tier_a_clean_start_equity=$%s",
            existing_ts,
            existing_eq,
        )
        return {"tier_a_clean_start_ts": existing_ts, "tier_a_clean_start_equity": existing_eq}

    async def check_pending_unloads_once(self) -> int:
        """Process any markets whose UNLOADING_WAIT 45s timer has expired (fetching fresh L2 if available)."""
        now_utc = self._now_utc()
        expired_cids = sorted({cid for (cid, _), (dl, _) in self._unload_wait.items() if now_utc >= dl})
        if not expired_cids:
            return 0

        toks = [
            str(self._markets_by_cid[c]["yes_token_id"])
            for c in expired_cids
            if c in self._markets_by_cid and self._markets_by_cid[c].get("yes_token_id")
        ]
        fresh_books: dict[str, NormalizedOrderbook] = {}
        if toks:
            try:
                fresh_books = await self.api.fetch_orderbooks_batch(toks)
            except Exception as exc:
                logger.debug("Fresh L2 fetch for expired UNLOADING_WAIT failed (using cached book): %s", exc)

        processed = 0
        async with self._lock:
            for cid in expired_cids:
                mkt = self._markets_by_cid.get(cid)
                if not mkt:
                    continue
                yes_tok = str(mkt.get("yes_token_id") or "")
                book = fresh_books.get(yes_tok) or self._latest_books.get(cid)
                if book is not None and book.best_bid > 0.0 and book.best_ask > 0.0:
                    self._latest_books[cid] = book
                    bb, ba = book.best_bid, book.best_ask
                else:
                    bb = float(mkt.get("best_bid") or 0.0)
                    ba = float(mkt.get("best_ask") or 0.0)
                if bb > 0.0 and ba > 0.0 and bb < ba:
                    await self._process_price_update_locked(cid, best_bid=bb, best_ask=ba, now_utc=self._now_utc())
                    processed += 1
        return processed

    async def load_existing_markets(self) -> list[dict[str, Any]]:
        rows = await self.db.get_active_markets()
        self._markets_by_cid = {str(r["condition_id"]): r for r in rows}
        self._cid_by_yes_token = {str(r["yes_token_id"]): str(r["condition_id"]) for r in rows}
        for r in rows:
            if r.get("cooldown_until"):
                self.circuit_breaker.restore_cooldown(str(r["condition_id"]), str(r["cooldown_until"]))
        if self._ws_client is not None and rows:
            await self._ws_client.set_asset_ids([str(r["yes_token_id"]) for r in rows])
        return rows

    async def run_scan_once(self) -> dict[str, Any]:
        """Run 6h scanner to populate/maintain deep Tier-A markets with dynamic slot allocation."""
        now_utc = self._now_utc()
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        await self.ensure_tier_a_clean_epoch_meta(now_iso=now_iso)
        existing = await self.db.get_active_markets()
        state_pre = await self.db.get_bot_state()
        avail_cash = float(state_pre.get("cash_usd") or self.cfg.initial_balance_usd)

        try:
            selected, rotated_out, stats = await self.scanner.scan_and_select(
                existing_slots=existing,
                now_utc=now_utc,
                available_cash_usd=avail_cash,
            )
            self._consecutive_api_errors = 0
        except Exception as exc:
            self._consecutive_api_errors += 1
            logger.error("Market scan failed (%d consecutive): %s", self._consecutive_api_errors, exc)
            raise

        async with self._lock:
            existing_by_cid = {str(r["condition_id"]): r for r in existing}
            selected_cids = {c.condition_id for c in selected}

            # Cancel virtual quotes on rotated-out markets
            for rot in rotated_out:
                rcid = str(rot.get("condition_id") or "")
                if rcid and rcid not in selected_cids:
                    self.adapter.cancel_market_quotes(rcid, now_utc=now_utc)
                    self.circuit_breaker.forget_market(rcid)
                    self._unload_wait = {k: v for k, v in self._unload_wait.items() if k[0] != rcid}
                    await self.db.log_skip(
                        reason="ROTATE_OUT",
                        condition_id=rcid,
                        question=str(rot.get("question") or ""),
                        details=str(rot.get("reason") or ""),
                        now_iso=now_iso,
                    )

            # Remove obsolete maker_markets rows not in new selection (including when K == 0!)
            if selected_cids:
                placeholders = ",".join("?" for _ in selected_cids)
                await self.db.conn.execute(
                    f"DELETE FROM maker_markets WHERE condition_id NOT IN ({placeholders})",
                    tuple(selected_cids),
                )
            else:
                # Keep only rows that still hold open inventory; drop all flat non-qualifying slots
                await self.db.conn.execute(
                    "DELETE FROM maker_markets WHERE inv_yes_shares <= 1e-6 AND inv_no_shares <= 1e-6"
                )
            await self.db.conn.commit()

            # Upsert selected slots 1..K with their dynamically allocated slot_capital_usd
            state = await self.db.get_bot_state()
            bot_active = bool(int(state.get("is_active", 1)))
            cal_check = check_macro_calendar_stop(
                self.cfg.risk.macro_events,
                now_utc=now_utc,
                before_minutes=self.cfg.risk.calendar_stop_before_minutes,
                after_minutes=self.cfg.risk.calendar_stop_after_minutes,
            )

            for idx, cand in enumerate(selected, start=1):
                prev = existing_by_cid.get(cand.condition_id, {})
                inv_yes_sh = float(prev.get("inv_yes_shares") or 0.0)
                inv_yes_avg = float(prev.get("inv_yes_avg_price") or 0.0)
                inv_yes_cost = float(prev.get("inv_yes_cost_usd") or 0.0)
                inv_no_sh = float(prev.get("inv_no_shares") or 0.0)
                inv_no_avg = float(prev.get("inv_no_avg_price") or 0.0)
                inv_no_cost = float(prev.get("inv_no_cost_usd") or 0.0)
                slot_cap = float(cand.allocated_slot_capital_usd or self.cfg.slot_capital_usd)

                quote = compute_equal_share_quote(
                    midpoint=cand.book.midpoint,
                    max_spread_usd=cand.rewards_max_spread,
                    tick_size=cand.tick_size,
                    min_size=cand.rewards_min_size,
                    slot_capital_usd=slot_cap,
                    offset_ratio=self.cfg.quoting.spread_offset_ratio,
                    unload_offset_ratio=self.cfg.quoting.unload_offset_ratio,
                    best_bid=cand.book.best_bid,
                    best_ask=cand.book.best_ask,
                    inv_yes_cost_usd=inv_yes_cost,
                    inv_no_cost_usd=inv_no_cost,
                    inventory_skew_cap_pct=self.cfg.risk.inventory_skew_cap_pct,
                )

                cd_until = self.circuit_breaker.get_cooldown_until(cand.condition_id, now_utc)
                status = "QUOTING"
                status_reason = ""
                if not bot_active:
                    status = "PAUSED"
                    status_reason = str(state.get("pause_reason") or "paused")
                elif self.is_in_unload_wait(cand.condition_id):
                    status = "UNLOADING_WAIT"
                    status_reason = self._unload_wait_reason(cand.condition_id)
                elif cal_check.active:
                    status = "COOLDOWN"
                    status_reason = cal_check.reason
                elif cd_until is not None:
                    status = "COOLDOWN"
                    status_reason = "CIRCUIT_BREAKER_COOLDOWN"
                elif quote.mode in ("UNLOAD_YES", "UNLOAD_NO"):
                    status = "UNLOADING"
                    status_reason = quote.reason

                self._latest_books[cand.condition_id] = cand.book
                if status in ("QUOTING", "UNLOADING") and quote.is_quotable:
                    self.adapter.place_or_replace_quotes(cand.condition_id, quote, now_utc=now_utc)
                else:
                    self.adapter.cancel_market_quotes(cand.condition_id, now_utc=now_utc)

                if self._ws_client is not None:
                    self._ws_client.seed_top_from_rest(
                        cand.yes_token_id, cand.book.best_bid, cand.book.best_ask, now_utc=now_utc
                    )

                slot_row = {
                    "slot_index": idx,
                    "condition_id": cand.condition_id,
                    "event_slug": cand.event_slug,
                    "event_title": cand.event_title,
                    "question": cand.question,
                    "tier": cand.tier,
                    "yes_token_id": cand.yes_token_id,
                    "no_token_id": cand.no_token_id,
                    "end_date": cand.end_date,
                    "neg_risk": cand.neg_risk,
                    "tick_size": cand.tick_size,
                    "rewards_min_size": cand.rewards_min_size,
                    "rewards_max_spread": cand.rewards_max_spread,
                    "daily_pool_usd": cand.daily_pool_usd,
                    "fee_type": cand.fee_type,
                    "fee_rate": cand.fee_rate,
                    "fee_exponent": cand.fee_exponent,
                    "slot_capital_usd": slot_cap,
                    "midpoint": cand.book.midpoint,
                    "best_bid": cand.book.best_bid,
                    "best_ask": cand.book.best_ask,
                    "spread_usd": cand.book.spread,
                    "our_yes_bid": quote.yes_bid if status in ("QUOTING", "UNLOADING") else 0.0,
                    "our_no_bid": quote.no_bid if status in ("QUOTING", "UNLOADING") else 0.0,
                    "our_yes_shares": quote.yes_shares if status in ("QUOTING", "UNLOADING") else 0,
                    "our_no_shares": quote.no_shares if status in ("QUOTING", "UNLOADING") else 0,
                    "inv_yes_shares": inv_yes_sh,
                    "inv_yes_avg_price": inv_yes_avg,
                    "inv_yes_cost_usd": inv_yes_cost,
                    "inv_no_shares": inv_no_sh,
                    "inv_no_avg_price": inv_no_avg,
                    "inv_no_cost_usd": inv_no_cost,
                    "comp_usd_in_zone": cand.comp.comp_usd_in_zone,
                    "q_our": cand.reward.q_our if status in ("QUOTING", "UNLOADING") else 0.0,
                    "q_comp": cand.comp.q_comp,
                    "est_daily_reward_usd": cand.reward.est_daily_usd if status in ("QUOTING", "UNLOADING") else 0.0,
                    "max_1h_jump_72h": cand.max_1h_jump_72h,
                    "jumps_ge_2c_72h": cand.jumps_ge_2c_72h,
                    "status": status,
                    "status_reason": status_reason,
                    "cooldown_until": cd_until.strftime("%Y-%m-%dT%H:%M:%SZ") if cd_until else None,
                    "added_at": str(prev.get("added_at") or now_iso),
                }
                await self.db.upsert_market_slot(slot_row, now_iso=now_iso)

            await self.load_existing_markets()

            # Log aggregate skip reasons from scan
            for r_key, r_cnt in sorted((stats.get("skips") or {}).items()):
                await self.db.log_skip(
                    reason=r_key,
                    details=f"scan_batch_count={r_cnt}",
                    now_iso=now_iso,
                )

            self._last_scan_stats = stats
            await self.db.set_meta("last_scan_at", now_iso, now_iso=now_iso)
            await self.db.set_meta("last_scan_summary_json", json.dumps(stats), now_iso=now_iso)

        logger.info(
            "Scan done | mode=%s sampling=%d pre=%d gamma=%d l2=%d vol_aud=%d -> selected=%d (TierA=%d TierB=%d) alloc=$%.2f reserve=$%.2f est=$%.2f/day",
            "TIER_A_ONLY" if self.cfg.scanner.tier_a_only else "DUAL_TIER",
            stats["sampling_markets_total"],
            stats["pre_filtered"],
            stats["gamma_passed"],
            stats["l2_passed"],
            stats["vol_audited"],
            stats["selected_count"],
            stats["tier_a_count"],
            stats["tier_b_count"],
            stats.get("allocated_capital_usd", 0.0),
            stats.get("idle_cash_reserve_usd", 0.0),
            stats["est_total_daily_usd"],
        )
        return stats

    async def on_market_top_update(self, top: LiveBookTop) -> None:
        """Real-time handler invoked by WebSocket (or REST fallback) on every L2 top-of-book update."""
        cid = self._cid_by_yes_token.get(top.token_id)
        if not cid:
            return
        async with self._lock:
            await self._process_price_update_locked(
                cid,
                best_bid=top.best_bid,
                best_ask=top.best_ask,
                now_utc=top.ts_utc,
            )

    async def _process_price_update_locked(
        self,
        condition_id: str,
        *,
        best_bid: float,
        best_ask: float,
        now_utc: datetime,
    ) -> dict[str, Any]:
        """Evaluate Circuit Breaker, pessimistic fills (+500ms cancel latency), CTF merge, adverse unload & requote."""
        mkt = self._markets_by_cid.get(condition_id)
        if not mkt or best_bid <= 0.0 or best_ask <= 0.0 or best_bid >= best_ask:
            return {"processed": False}

        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        utc_date = now_iso[:10]
        midpoint = round((best_bid + best_ask) / 2.0, 6)
        spread = round(best_ask - best_bid, 6)

        state = await self.db.get_bot_state()
        bot_active = bool(int(state.get("is_active", 1)))

        # 1. Check pessimistic toxic fills FIRST (before any requote/cancel lands!)
        fills = self.adapter.evaluate_market_tick(
            condition_id, best_bid=best_bid, best_ask=best_ask, now_utc=now_utc
        )
        fills_recorded = 0
        merged_shares = 0.0
        for fl in fills:
            ok, _ = await self.db.record_toxic_fill(
                market=mkt,
                side=fl.side,
                price=fl.fill_price,
                shares=float(fl.shares),
                note=fl.trigger_reason,
                now_iso=now_iso,
            )
            if ok:
                fills_recorded += 1
                logger.warning(
                    "TOXIC FILL [%s] %s %d sh @ $%.4f (%s)",
                    mkt.get("tier"),
                    fl.side,
                    fl.shares,
                    fl.fill_price,
                    fl.trigger_reason,
                )

        # Refresh market row after fills
        if fills_recorded > 0:
            rows = await self.db.get_active_markets()
            self._markets_by_cid = {str(r["condition_id"]): r for r in rows}
            mkt = self._markets_by_cid.get(condition_id, mkt)

            # 2. Immediate CTF / NegRisk Merge whenever BOTH YES and NO inventory > 0
            if float(mkt.get("inv_yes_shares") or 0.0) > 1e-6 and float(mkt.get("inv_no_shares") or 0.0) > 1e-6:
                m_sh, m_pnl, _ = await self.db.execute_ctf_merge(
                    condition_id=condition_id, now_iso=now_iso
                )
                if m_sh > 0.0:
                    merged_shares = m_sh
                    logger.info(
                        "CTF MERGE [%s] %s: %.2f pairs -> $%.2f (pnl=$%+.4f)",
                        mkt.get("tier"),
                        str(mkt.get("question", ""))[:45],
                        m_sh,
                        m_sh,
                        m_pnl,
                    )
                    rows = await self.db.get_active_markets()
                    self._markets_by_cid = {str(r["condition_id"]): r for r in rows}
                    mkt = self._markets_by_cid.get(condition_id, mkt)
                    if float(mkt.get("inv_yes_shares") or 0.0) <= 1e-6:
                        self._unload_wait.pop((condition_id, "YES"), None)
                    if float(mkt.get("inv_no_shares") or 0.0) <= 1e-6:
                        self._unload_wait.pop((condition_id, "NO"), None)

        # 3. Volatility Circuit Breaker (|Δmid| >= 2.0¢ in 60s -> 30-min COOLDOWN; suppressed while in COOLDOWN)
        cb = self.circuit_breaker.observe_midpoint(condition_id, midpoint, now_utc)
        if cb.triggered:
            self.adapter.cancel_market_quotes(condition_id, now_utc=now_utc)
            await self.db.record_circuit_breaker_hit(
                utc_date=utc_date,
                condition_id=condition_id,
                event_slug=str(mkt.get("event_slug") or ""),
                question=str(mkt.get("question") or ""),
                tier=str(mkt.get("tier") or ""),
                midpoint=midpoint,
                reason=cb.reason,
                now_iso=now_iso,
            )
            logger.warning(
                "CIRCUIT BREAKER [%s] %s -> COOLDOWN 30m (%s)",
                mkt.get("tier"),
                str(mkt.get("question", ""))[:45],
                cb.reason,
            )

        # 4. Forced ADVERSE_UNLOAD with 45s UNLOADING_WAIT settle delay (no instant 6ms dump into swept vacuum!)
        unloaded_pnl = 0.0
        in_cb_cooldown = self.circuit_breaker.is_in_cooldown(condition_id, now_utc)
        settle_sec = max(0, int(self.cfg.risk.unload_settle_delay_sec))
        for side_u, sh_key, avg_key, cost_key, exit_bid in (
            ("YES", "inv_yes_shares", "inv_yes_avg_price", "inv_yes_cost_usd", best_bid),
            ("NO", "inv_no_shares", "inv_no_avg_price", "inv_no_cost_usd", round(max(0.001, 1.0 - best_ask), 6)),
        ):
            sh = float(mkt.get(sh_key) or 0.0)
            if sh <= 1e-6:
                self._unload_wait.pop((condition_id, side_u), None)
                continue

            avg_px = float(mkt.get(avg_key) or 0.0)
            cost_usd = float(mkt.get(cost_key) or round(sh * avg_px, 6))
            fee_usd = calc_taker_fee_usd(
                sh,
                exit_bid,
                fee_rate=float(mkt.get("fee_rate") or 0.0),
                fee_exponent=float(mkt.get("fee_exponent") or 1.0),
            )
            net_if_exit = round(sh * max(0.001, exit_bid) - fee_usd, 6)
            at_breakeven = net_if_exit >= cost_usd - 1e-6

            wait_key = (condition_id, side_u)
            pending_wait = self._unload_wait.get(wait_key)

            execute_reason = ""
            if pending_wait is not None:
                deadline_utc, orig_reason = pending_wait
                if at_breakeven:
                    execute_reason = f"ADVERSE_UNLOAD_SETTLED:breakeven_recovery({orig_reason})"
                elif now_utc >= deadline_utc:
                    execute_reason = f"ADVERSE_UNLOAD_SETTLED:settled_{settle_sec}s({orig_reason})"
                else:
                    # Still waiting for L2 orderbook depth to recover -> keep quotes cancelled
                    self.adapter.cancel_market_quotes(condition_id, now_utc=now_utc)
            else:
                must_unload, u_reason = should_force_adverse_unload(
                    shares=sh,
                    avg_entry_price=avg_px,
                    current_best_bid=exit_bid,
                    loss_per_share_threshold=self.cfg.risk.adverse_unload_loss_per_share,
                    circuit_breaker_triggered=(cb.triggered or in_cb_cooldown),
                )
                if must_unload:
                    if settle_sec <= 0 or at_breakeven:
                        execute_reason = f"ADVERSE_UNLOAD_SETTLED:{u_reason}"
                    else:
                        deadline_utc = now_utc + timedelta(seconds=settle_sec)
                        self._unload_wait[wait_key] = (deadline_utc, u_reason)
                        self.adapter.cancel_market_quotes(condition_id, now_utc=now_utc)
                        wait_str = self._unload_wait_reason(condition_id)
                        await self.db.conn.execute(
                            "UPDATE maker_markets SET status = 'UNLOADING_WAIT', status_reason = ?, updated_at = ? WHERE condition_id = ?",
                            (wait_str, now_iso, condition_id),
                        )
                        await self.db.conn.commit()
                        logger.warning(
                            "UNLOADING_WAIT [%s] %s %s %.2fsh entry=$%.4f cur_bid=$%.4f -> holding %ds until %s (%s)",
                            mkt.get("tier"),
                            str(mkt.get("question", ""))[:40],
                            side_u,
                            sh,
                            avg_px,
                            exit_bid,
                            settle_sec,
                            deadline_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            u_reason,
                        )

            if execute_reason:
                self._unload_wait.pop(wait_key, None)
                net_proc, u_pnl, _ = await self.db.execute_adverse_unload(
                    condition_id=condition_id,
                    side=side_u,
                    exit_bid_price=exit_bid,
                    fee_usd=fee_usd,
                    reason=execute_reason,
                    now_iso=now_iso,
                )
                unloaded_pnl += u_pnl
                logger.warning(
                    "ADVERSE_UNLOAD_SETTLED [%s] %s %s %.2fsh @ bid $%.4f (fee=$%.4f) -> net=$%.2f pnl=$%+.2f (%s)",
                    mkt.get("tier"),
                    str(mkt.get("question", ""))[:40],
                    side_u,
                    sh,
                    exit_bid,
                    fee_usd,
                    net_proc,
                    u_pnl,
                    execute_reason,
                )
                rows = await self.db.get_active_markets()
                self._markets_by_cid = {str(r["condition_id"]): r for r in rows}
                mkt = self._markets_by_cid.get(condition_id, mkt)

        # 5. Determine quoting status & requote if |Δmid| >= 0.5¢ (min 2s interval) or fills changed inventory
        cal = check_macro_calendar_stop(
            self.cfg.risk.macro_events,
            now_utc=now_utc,
            before_minutes=self.cfg.risk.calendar_stop_before_minutes,
            after_minutes=self.cfg.risk.calendar_stop_after_minutes,
        )
        cd_until = self.circuit_breaker.get_cooldown_until(condition_id, now_utc)
        if not bot_active or cal.active or cd_until is not None or self.is_in_unload_wait(condition_id):
            self.adapter.cancel_market_quotes(condition_id, now_utc=now_utc)
        else:
            need_requote = (
                fills_recorded > 0
                or not self.adapter.get_active_orders(condition_id)
                or self.adapter.can_requote(
                    condition_id,
                    midpoint,
                    now_utc=now_utc,
                    min_mid_delta=self.cfg.quoting.requote_mid_delta_usd,
                    min_interval_sec=self.cfg.quoting.requote_min_interval_seconds,
                )
            )
            if need_requote:
                quote = compute_equal_share_quote(
                    midpoint=midpoint,
                    max_spread_usd=float(mkt["rewards_max_spread"]),
                    tick_size=float(mkt["tick_size"]),
                    min_size=float(mkt["rewards_min_size"]),
                    slot_capital_usd=float(mkt["slot_capital_usd"]),
                    offset_ratio=self.cfg.quoting.spread_offset_ratio,
                    unload_offset_ratio=self.cfg.quoting.unload_offset_ratio,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    inv_yes_cost_usd=float(mkt.get("inv_yes_cost_usd") or 0.0),
                    inv_no_cost_usd=float(mkt.get("inv_no_cost_usd") or 0.0),
                    inventory_skew_cap_pct=self.cfg.risk.inventory_skew_cap_pct,
                )
                if quote.is_quotable:
                    self.adapter.place_or_replace_quotes(condition_id, quote, now_utc=now_utc)
                else:
                    self.adapter.cancel_market_quotes(condition_id, now_utc=now_utc)

        mkt["midpoint"] = midpoint
        mkt["best_bid"] = best_bid
        mkt["best_ask"] = best_ask
        mkt["spread_usd"] = spread
        return {
            "processed": True,
            "fills": fills_recorded,
            "merged_shares": merged_shares,
            "circuit_breaker": cb.triggered,
            "unloaded_pnl": round(unloaded_pnl, 4),
        }

    async def run_reward_tick_once(
        self,
        *,
        books_override: dict[str, NormalizedOrderbook] | None = None,
    ) -> dict[str, Any]:
        """60-second honest L2 Liquidity Rewards snapshot + UTC midnight payout/burn settlement + Kill-Switch."""
        now_utc = self._now_utc()
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        utc_date = now_iso[:10]

        # 1. Settle any past UTC days (>= $1.00 PAID vs < $1.00 BURNED)
        settled_days = await self.db.settle_unsettled_past_days(
            utc_date,
            min_payout_usd=self.cfg.quoting.daily_min_payout_usd,
            now_iso=now_iso,
        )
        for s in settled_days:
            logger.info("UTC 00:00 DAILY REWARD SETTLEMENT: %s", s)

        markets = await self.db.get_active_markets()
        if not markets:
            acct = await self.db.check_accounting()
            await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0", now_iso=now_iso)
            return {"ts": now_iso, "markets": 0, "tick_reward_usd": 0.0, "accounting_ok": acct["accounting_ok"]}

        # 2. Fetch fresh L2 orderbooks via POST /books
        if books_override is not None:
            books_by_tok = books_override
        else:
            try:
                books_by_tok = await self.api.fetch_orderbooks_batch([str(m["yes_token_id"]) for m in markets])
                self._consecutive_api_errors = 0
            except Exception as exc:
                self._consecutive_api_errors += 1
                logger.warning("POST /books reward tick failed (%d): %s", self._consecutive_api_errors, exc)
                books_by_tok = {}

        cal = check_macro_calendar_stop(
            self.cfg.risk.macro_events,
            now_utc=now_utc,
            before_minutes=self.cfg.risk.calendar_stop_before_minutes,
            after_minutes=self.cfg.risk.calendar_stop_after_minutes,
        )

        tick_total_reward_usd = 0.0
        est_total_daily_usd = 0.0
        quoting_count = 0
        mtm_inventory_value_usd = 0.0

        async with self._lock:
            self._markets_by_cid = {str(m["condition_id"]): m for m in markets}
            self._cid_by_yes_token = {str(m["yes_token_id"]): str(m["condition_id"]) for m in markets}

            state = await self.db.get_bot_state()
            bot_active = bool(int(state.get("is_active", 1)))

            for mkt in markets:
                cid = str(mkt["condition_id"])
                yes_tok = str(mkt["yes_token_id"])
                book = books_by_tok.get(yes_tok) or self._latest_books.get(cid)
                if book is None:
                    await self.db.record_reward_tick(
                        utc_date=utc_date,
                        condition_id=cid,
                        tier=str(mkt["tier"]),
                        status="COOLDOWN",
                        midpoint=float(mkt.get("midpoint") or 0.0),
                        q_our=0.0,
                        q_comp=0.0,
                        daily_pool_usd=float(mkt.get("daily_pool_usd") or 0.0),
                        reward_usd=0.0,
                        zero_reason="missing_l2_book",
                        now_iso=now_iso,
                    )
                    continue

                self._latest_books[cid] = book
                if self._ws_client is not None:
                    self._ws_client.seed_top_from_rest(yes_tok, book.best_bid, book.best_ask, now_utc=now_utc)

                # Run price update handler (checks toxic fills, circuit breaker, merge, adverse unload, requote)
                await self._process_price_update_locked(
                    cid, best_bid=book.best_bid, best_ask=book.best_ask, now_utc=now_utc
                )
                mkt = self._markets_by_cid.get(cid, mkt)

                inv_yes_sh = float(mkt.get("inv_yes_shares") or 0.0)
                inv_no_sh = float(mkt.get("inv_no_shares") or 0.0)
                inv_yes_cost = float(mkt.get("inv_yes_cost_usd") or 0.0)
                inv_no_cost = float(mkt.get("inv_no_cost_usd") or 0.0)
                mtm_inventory_value_usd += inv_yes_sh * book.best_bid + inv_no_sh * book.no_best_bid

                comp = compute_book_competition(
                    book,
                    max_spread_usd=float(mkt["rewards_max_spread"]),
                    min_size=float(mkt["rewards_min_size"]),
                    c_penalty=self.cfg.quoting.single_sided_penalty_c,
                    min_single_sided_mid=self.cfg.quoting.single_sided_min_mid,
                    max_single_sided_mid=self.cfg.quoting.single_sided_max_mid,
                )

                cd_until = self.circuit_breaker.get_cooldown_until(cid, now_utc)
                paused_reason = ""
                status = "QUOTING"
                if not bot_active:
                    status = "PAUSED"
                    paused_reason = str(state.get("pause_reason") or "bot_paused")
                elif self.is_in_unload_wait(cid):
                    status = "UNLOADING_WAIT"
                    paused_reason = self._unload_wait_reason(cid) or "UNLOADING_WAIT"
                elif cal.active:
                    status = "COOLDOWN"
                    paused_reason = cal.reason
                elif cd_until is not None:
                    status = "COOLDOWN"
                    paused_reason = "CIRCUIT_BREAKER_COOLDOWN"

                quote = compute_equal_share_quote(
                    midpoint=book.midpoint,
                    max_spread_usd=float(mkt["rewards_max_spread"]),
                    tick_size=float(mkt["tick_size"]),
                    min_size=float(mkt["rewards_min_size"]),
                    slot_capital_usd=float(mkt["slot_capital_usd"]),
                    offset_ratio=self.cfg.quoting.spread_offset_ratio,
                    unload_offset_ratio=self.cfg.quoting.unload_offset_ratio,
                    best_bid=book.best_bid,
                    best_ask=book.best_ask,
                    inv_yes_cost_usd=inv_yes_cost,
                    inv_no_cost_usd=inv_no_cost,
                    inventory_skew_cap_pct=self.cfg.risk.inventory_skew_cap_pct,
                )

                if not paused_reason and quote.mode in ("UNLOAD_YES", "UNLOAD_NO"):
                    status = "UNLOADING"
                elif not paused_reason and not quote.is_quotable:
                    status = "COOLDOWN"
                    paused_reason = quote.reason or "not_quotable"

                # Use currently resting orders (if any) to compute exact score earned during this minute
                if not paused_reason and quote.is_quotable:
                    active_ords = self.adapter.get_active_orders(cid)
                    if not active_ords:
                        self.adapter.place_or_replace_quotes(cid, quote, now_utc=now_utc)
                        active_ords = self.adapter.get_active_orders(cid)
                    y_ord = next((o for o in active_ords if o.side == "YES"), None)
                    n_ord = next((o for o in active_ords if o.side == "NO"), None)
                    eval_quote = EqualShareQuote(
                        midpoint=book.midpoint,
                        yes_bid=y_ord.limit_price if y_ord else quote.yes_bid,
                        yes_ask=n_ord.yes_equiv_price if n_ord else quote.yes_ask,
                        no_bid=n_ord.limit_price if n_ord else quote.no_bid,
                        yes_shares=y_ord.shares if y_ord else 0,
                        no_shares=n_ord.shares if n_ord else 0,
                        yes_notional_usd=round((y_ord.shares * y_ord.limit_price) if y_ord else 0.0, 2),
                        no_notional_usd=round((n_ord.shares * n_ord.limit_price) if n_ord else 0.0, 2),
                        total_notional_usd=0.0,
                        tick_size=quote.tick_size,
                        offset_usd=quote.offset_usd,
                        yes_eligible=bool(y_ord and y_ord.shares >= float(mkt["rewards_min_size"])),
                        no_eligible=bool(n_ord and n_ord.shares >= float(mkt["rewards_min_size"])),
                        mode=quote.mode,
                        reason=quote.reason,
                    )
                else:
                    eval_quote = quote

                rew = estimate_rewards_for_quote(
                    eval_quote,
                    book_comp=comp,
                    daily_pool_usd=float(mkt["daily_pool_usd"]),
                    max_spread_usd=float(mkt["rewards_max_spread"]),
                    min_size=float(mkt["rewards_min_size"]),
                    c_penalty=self.cfg.quoting.single_sided_penalty_c,
                    min_single_sided_mid=self.cfg.quoting.single_sided_min_mid,
                    max_single_sided_mid=self.cfg.quoting.single_sided_max_mid,
                    paused_reason=paused_reason,
                )

                if rew.est_minute_usd > 0.0:
                    quoting_count += 1
                    tick_total_reward_usd += rew.est_minute_usd
                    est_total_daily_usd += rew.est_daily_usd

                await self.db.update_market_runtime(
                    cid,
                    midpoint=book.midpoint,
                    best_bid=book.best_bid,
                    best_ask=book.best_ask,
                    spread_usd=book.spread,
                    our_yes_bid=eval_quote.yes_bid if not paused_reason and eval_quote.yes_shares > 0 else 0.0,
                    our_no_bid=eval_quote.no_bid if not paused_reason and eval_quote.no_shares > 0 else 0.0,
                    our_yes_shares=eval_quote.yes_shares if not paused_reason else 0,
                    our_no_shares=eval_quote.no_shares if not paused_reason else 0,
                    comp_usd_in_zone=comp.comp_usd_in_zone,
                    q_our=rew.q_our,
                    q_comp=comp.q_comp,
                    est_daily_reward_usd=rew.est_daily_usd,
                    status=status,
                    status_reason=paused_reason or (quote.reason if status == "UNLOADING" else ""),
                    cooldown_until=cd_until.strftime("%Y-%m-%dT%H:%M:%SZ") if cd_until else None,
                    now_iso=now_iso,
                )

                await self.db.record_reward_tick(
                    utc_date=utc_date,
                    condition_id=cid,
                    tier=str(mkt["tier"]),
                    status=status,
                    midpoint=book.midpoint,
                    q_our=rew.q_our,
                    q_comp=comp.q_comp,
                    daily_pool_usd=float(mkt["daily_pool_usd"]),
                    reward_usd=rew.est_minute_usd,
                    zero_reason=rew.zero_reason,
                    now_iso=now_iso,
                )

            # 3. Portfolio Bid-MTM Kill-Switch & Watermarks + Strict Accounting Check
            state = await self.db.get_bot_state()
            cash_usd = float(state.get("cash_usd") or 0.0)
            mtm_equity = round(cash_usd + mtm_inventory_value_usd, 4)

            peak = max(float(state.get("peak_equity_usd") or mtm_equity), mtm_equity)
            daily_reset_date = str(state.get("daily_reset_date") or "")
            daily_start = float(state.get("daily_start_equity_usd") or mtm_equity)
            if daily_reset_date != utc_date:
                daily_start = mtm_equity
                daily_reset_date = utc_date
            await self.db.update_watermarks(
                peak_equity_usd=peak,
                daily_start_equity_usd=daily_start,
                daily_reset_date=daily_reset_date,
                now_iso=now_iso,
            )

            ks_tripped = False
            if bool(int(state.get("is_active", 1))):
                ks = evaluate_portfolio_kill_switch(
                    mtm_equity_usd=mtm_equity,
                    daily_start_equity_usd=daily_start,
                    peak_equity_usd=peak,
                    consecutive_api_errors=self._consecutive_api_errors,
                    cfg=self.cfg.risk,
                )
                if ks.tripped:
                    ks_tripped = True
                    await self.db.set_bot_active(False, ks.reason, now_iso=now_iso)
                    for mkt in markets:
                        self.adapter.cancel_market_quotes(str(mkt["condition_id"]), now_utc=now_utc)
                    logger.critical("PORTFOLIO KILL-SWITCH TRIGGERED: %s", ks.reason)

            acct = await self.db.check_accounting()
            self._ticks_completed += 1

            cur_day = await self.db.conn.execute(
                "SELECT accrued_usd FROM maker_daily_rewards WHERE utc_date = ?", (utc_date,)
            )
            day_row = await cur_day.fetchone()
            accrued_today = round(float(day_row["accrued_usd"] or 0.0), 4) if day_row else 0.0

            tick_summary = {
                "ts": now_iso,
                "tick_num": self._ticks_completed,
                "utc_date": utc_date,
                "markets": len(markets),
                "quoting_markets": quoting_count,
                "tick_reward_usd": round(tick_total_reward_usd, 6),
                "accrued_today_usd": accrued_today,
                "est_daily_usd": round(est_total_daily_usd, 2),
                "est_monthly_pct": round((est_total_daily_usd * 30.0 / max(1.0, self.cfg.initial_balance_usd)) * 100.0, 2),
                "mtm_equity_usd": round(mtm_equity, 2),
                "cash_usd": round(cash_usd, 2),
                "accounting_ok": acct["accounting_ok"],
                "accounting_diff_usd": acct["diff_usd"],
                "ws_connected": bool(self._ws_client.connected) if self._ws_client else False,
                "ws_messages_total": int(self._ws_client.messages_total) if self._ws_client else 0,
                "ws_reconnects": int(self._ws_client.reconnects) if self._ws_client else 0,
                "http_429_count": self.api.http_429_count,
                "http_5xx_count": self.api.http_5xx_count,
                "kill_switch_tripped": ks_tripped,
                "calendar_stop": cal.event_name if cal.active else "",
            }
            await self.db.set_meta("last_tick_at", now_iso, now_iso=now_iso)
            await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0", now_iso=now_iso)
            await self.db.set_meta("ws_connected", "1" if tick_summary["ws_connected"] else "0", now_iso=now_iso)
            await self.db.set_meta("ws_messages_total", str(tick_summary["ws_messages_total"]), now_iso=now_iso)
            await self.db.set_meta("last_tick_summary_json", json.dumps(tick_summary), now_iso=now_iso)

        return tick_summary
